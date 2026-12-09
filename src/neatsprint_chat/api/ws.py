"""WebSocket gateway: JWT/ticket handshake, subscriptions, typing and presence (P2-T04).

Browsers cannot set an Authorization header on a WebSocket, so `POST /chat/tickets`
mints a single-use opaque ticket bound to the caller. Fan-out and presence use Redis
Pub/Sub and a tenant-scoped presence hash, so every chat instance sees the same stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import secrets
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from neatsprint_lib.auth import Principal

from neatsprint_chat.db.models import ChatChannel
from neatsprint_chat.services.membership import team_members

logger = logging.getLogger(__name__)

router = APIRouter()

MANAGE_PERMISSION = "chat:channel:manage"
CLIENT_TYPES = ("WEB", "DESKTOP", "MOBILE")
DEFAULT_CLIENT = "WEB"


def _presence_key(tenant_id: UUID) -> str:
    return f"chat:presence:{tenant_id}"


def _presence_channel(tenant_id: UUID) -> str:
    return f"chat:presence:{tenant_id}"


def _connection_state(raw: str) -> tuple[str, str]:
    """Decode one presence hash value into `(user_id, client)`.

    Values written before `P2-T05` are a bare user id; they are read as the web client so a
    rolling deploy does not hide anyone until their socket reconnects.
    """
    try:
        decoded = json.loads(raw)
        user_id = str(decoded["user_id"])
        client = str(decoded.get("client") or DEFAULT_CLIENT)
    except (KeyError, TypeError, ValueError):
        return str(raw), DEFAULT_CLIENT
    return user_id, client if client in CLIENT_TYPES else DEFAULT_CLIENT


def presence_payload(values: list[str]) -> dict[str, list[Any]]:
    """Aggregate per-connection values into user ids plus the clients each user is on."""
    clients: dict[str, set[str]] = {}
    for value in values:
        user_id, client = _connection_state(str(value))
        clients.setdefault(user_id, set()).add(client)
    users = [
        {"user_id": user_id, "clients": sorted(found)}
        for user_id, found in sorted(clients.items())
    ]
    return {"user_ids": [row["user_id"] for row in users], "users": users}


def user_connection_count(values: list[str], user_id: UUID | str) -> int:
    """Count live sockets for one user, used to enforce the per-user connection cap."""
    target = str(user_id)
    return sum(1 for value in values if _connection_state(str(value))[0] == target)


async def _presence_users(redis: Any, tenant_id: UUID) -> dict[str, list[Any]]:
    values = await redis.hvals(_presence_key(tenant_id))
    return presence_payload([str(value) for value in values])


async def _publish_presence(redis: Any, tenant_id: UUID) -> None:
    state = await _presence_users(redis, tenant_id)
    await redis.publish(
        _presence_channel(tenant_id),
        json.dumps({"type": "presence", **state}, separators=(",", ":")),
    )


async def _listen(websocket: WebSocket, pubsub: Any, lock: asyncio.Lock) -> None:
    try:
        async for message in pubsub.listen():
            if message.get("type") != "message":
                continue
            async with lock:
                await websocket.send_text(str(message.get("data") or "{}"))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the receive loop owns teardown
        return


async def _heartbeat(
    websocket: WebSocket,
    redis: Any,
    presence_key: str,
    *,
    ttl_seconds: int,
    max_seconds: int,
    interval_seconds: int,
    lock: asyncio.Lock,
) -> None:
    """Keep presence alive and force a re-auth reconnect before revocation lags forever.

    Presence values expire with the tenant hash, so an idle socket that never sends an
    application message would disappear from "online" after the TTL. The same loop caps
    how long a socket can outlive a token/role change: it closes with ``4401`` and the
    client mints a fresh ticket (which re-checks the session).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    interval = max(5, min(interval_seconds, ttl_seconds // 2))
    while True:
        await asyncio.sleep(interval)
        if loop.time() >= deadline:
            async with lock:
                with contextlib.suppress(Exception):
                    await websocket.send_json({"type": "reconnect"})
                with contextlib.suppress(Exception):
                    await websocket.close(code=4401)
            return
        with contextlib.suppress(Exception):
            await redis.expire(presence_key, ttl_seconds)


async def _channel_allowed(
    websocket: WebSocket, principal: Principal, channel_id: UUID
) -> bool:
    app = websocket.app
    async with app.state.session_factory() as session:
        session.info["tenant_id"] = str(principal.tenant_id)
        channel = await session.get(ChatChannel, channel_id)
        if channel is None or channel.tenant_id != principal.tenant_id:
            return False
        members = await team_members(app, principal.tenant_id, channel.team_id)
        if members is None:
            return False
        return principal.user_id in members or principal.can(MANAGE_PERMISSION)


@router.websocket("/ws")
async def chat_ws(
    websocket: WebSocket, ticket: str | None = Query(default=None)
) -> None:
    app = websocket.app
    settings = app.state.settings
    redis = getattr(app.state, "redis", None)
    if redis is None or not ticket:
        await websocket.close(code=4401)
        return
    key = f"chat:ticket:{hashlib.sha256(ticket.encode()).hexdigest()}"
    try:
        raw = await redis.getdel(key)
    except Exception:  # noqa: BLE001 - no live chat without Redis
        await websocket.close(code=1013)
        return
    if not raw:
        await websocket.close(code=4401)
        return
    try:
        state = json.loads(raw)
        principal = Principal(
            user_id=UUID(str(state["user_id"])),
            tenant_id=UUID(str(state["tenant_id"])),
            session_id=None,
            roles=tuple(state.get("roles") or []),
            permissions=frozenset(state.get("permissions") or []),
            jti="ws",
        )
    except (KeyError, TypeError, ValueError):
        await websocket.close(code=4401)
        return

    client = str(state.get("client") or DEFAULT_CLIENT)
    if client not in CLIENT_TYPES:
        client = DEFAULT_CLIENT

    await websocket.accept()
    connection_id = secrets.token_hex(8)
    presence_key = _presence_key(principal.tenant_id)
    subscriptions: set[str] = set()
    lock = asyncio.Lock()
    try:
        present = [str(value) for value in await redis.hvals(presence_key)]
    except Exception:  # noqa: BLE001 - presence is stored in Redis
        await websocket.close(code=1013)
        return
    if (
        user_connection_count(present, principal.user_id)
        >= settings.chat_max_connections_per_user
    ):
        await websocket.close(code=4429)
        return
    try:
        await redis.hset(
            presence_key,
            connection_id,
            json.dumps(
                {"user_id": str(principal.user_id), "client": client},
                separators=(",", ":"),
            ),
        )
        await redis.expire(presence_key, settings.chat_presence_ttl_seconds)
        pubsub = redis.pubsub()
        await pubsub.subscribe(_presence_channel(principal.tenant_id))
        listener = asyncio.create_task(_listen(websocket, pubsub, lock))
        heartbeat = asyncio.create_task(
            _heartbeat(
                websocket,
                redis,
                presence_key,
                ttl_seconds=settings.chat_presence_ttl_seconds,
                max_seconds=settings.chat_ws_max_minutes * 60,
                interval_seconds=settings.chat_ws_ping_seconds,
                lock=lock,
            )
        )
        async with lock:
            await websocket.send_json(
                {
                    "type": "ready",
                    "user_id": str(principal.user_id),
                    "client": client,
                    **(await _presence_users(redis, principal.tenant_id)),
                }
            )
        await _publish_presence(redis, principal.tenant_id)

        try:
            while True:
                try:
                    message = await websocket.receive_json()
                except json.JSONDecodeError:
                    async with lock:
                        await websocket.send_json(
                            {"type": "error", "code": "invalid_message"}
                        )
                    continue
                if not isinstance(message, dict):
                    async with lock:
                        await websocket.send_json(
                            {"type": "error", "code": "invalid_message"}
                        )
                    continue
                kind = str(message.get("type") or "")
                await redis.expire(presence_key, settings.chat_presence_ttl_seconds)
                if kind == "ping":
                    async with lock:
                        await websocket.send_json({"type": "pong"})
                    continue
                channel_id = message.get("channel_id")
                if not channel_id or not isinstance(channel_id, str):
                    async with lock:
                        await websocket.send_json(
                            {"type": "error", "code": "channel_required"}
                        )
                    continue
                try:
                    parsed = UUID(channel_id)
                except ValueError:
                    async with lock:
                        await websocket.send_json(
                            {"type": "error", "code": "channel_invalid"}
                        )
                    continue
                if kind == "subscribe":
                    if not await _channel_allowed(websocket, principal, parsed):
                        async with lock:
                            await websocket.send_json(
                                {"type": "error", "code": "channel_forbidden"}
                            )
                        continue
                    await pubsub.subscribe(
                        f"chat:channel:{parsed}", f"chat:typing:{parsed}"
                    )
                    subscriptions.add(str(parsed))
                    async with lock:
                        await websocket.send_json(
                            {"type": "subscribed", "channel_id": str(parsed)}
                        )
                elif kind == "unsubscribe":
                    with contextlib.suppress(Exception):
                        await pubsub.unsubscribe(
                            f"chat:channel:{parsed}", f"chat:typing:{parsed}"
                        )
                    subscriptions.discard(str(parsed))
                    async with lock:
                        await websocket.send_json(
                            {"type": "unsubscribed", "channel_id": str(parsed)}
                        )
                elif kind == "typing":
                    if str(parsed) in subscriptions:
                        await redis.publish(
                            f"chat:typing:{parsed}",
                            json.dumps(
                                {
                                    "type": "typing",
                                    "channel_id": str(parsed),
                                    "user_id": str(principal.user_id),
                                },
                                separators=(",", ":"),
                            ),
                        )
                else:
                    async with lock:
                        await websocket.send_json(
                            {"type": "error", "code": "unknown_type"}
                        )
        except WebSocketDisconnect:
            pass
        finally:
            listener.cancel()
            heartbeat.cancel()
            with contextlib.suppress(Exception):
                await listener
            with contextlib.suppress(Exception):
                await heartbeat
            with contextlib.suppress(Exception):
                await pubsub.close()
    finally:
        with contextlib.suppress(Exception):
            await redis.hdel(presence_key, connection_id)
        with contextlib.suppress(Exception):
            await _publish_presence(redis, principal.tenant_id)
