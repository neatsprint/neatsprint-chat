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


def _presence_key(tenant_id: UUID) -> str:
    return f"chat:presence:{tenant_id}"


def _presence_channel(tenant_id: UUID) -> str:
    return f"chat:presence:{tenant_id}"


async def _presence_users(redis: Any, tenant_id: UUID) -> list[str]:
    values = await redis.hvals(_presence_key(tenant_id))
    return sorted({str(value) for value in values})


async def _publish_presence(redis: Any, tenant_id: UUID) -> None:
    users = await _presence_users(redis, tenant_id)
    await redis.publish(
        _presence_channel(tenant_id),
        json.dumps({"type": "presence", "user_ids": users}, separators=(",", ":")),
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

    await websocket.accept()
    connection_id = secrets.token_hex(8)
    presence_key = _presence_key(principal.tenant_id)
    subscriptions: set[str] = set()
    lock = asyncio.Lock()
    try:
        await redis.hset(presence_key, connection_id, str(principal.user_id))
        await redis.expire(presence_key, settings.chat_presence_ttl_seconds)
        pubsub = redis.pubsub()
        await pubsub.subscribe(_presence_channel(principal.tenant_id))
        listener = asyncio.create_task(_listen(websocket, pubsub, lock))
        async with lock:
            await websocket.send_json(
                {
                    "type": "ready",
                    "user_id": str(principal.user_id),
                    "user_ids": await _presence_users(redis, principal.tenant_id),
                }
            )
        await _publish_presence(redis, principal.tenant_id)

        try:
            while True:
                message = await websocket.receive_json()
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
            with contextlib.suppress(Exception):
                await listener
            with contextlib.suppress(Exception):
                await pubsub.close()
    finally:
        with contextlib.suppress(Exception):
            await redis.hdel(presence_key, connection_id)
        with contextlib.suppress(Exception):
            await _publish_presence(redis, principal.tenant_id)
