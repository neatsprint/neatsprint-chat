"""Chat message helpers: mentions, payloads and rate limiting (P2-T03)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from uuid import UUID

from fastapi import Request
from neatsprint_lib.errors import ApiError
from redis.asyncio import Redis

from neatsprint_chat.db.models import ChatChannel, ChatMessage

MENTION_PATTERN = re.compile(r"@\[[^\]]{1,80}\]\(([0-9a-fA-F-]{36})\)")
MAX_MENTIONS = 20
RATE_WINDOW_SECONDS = 60


def parse_mentions(body: str, explicit: list[UUID] | None = None) -> list[UUID]:
    """Union explicit mention ids with `@[Name](uuid)` tokens, keeping order."""
    seen: dict[UUID, None] = {}
    for value in explicit or []:
        seen.setdefault(value, None)
    for match in MENTION_PATTERN.finditer(body):
        try:
            seen.setdefault(UUID(match.group(1)), None)
        except ValueError:
            continue
    if len(seen) > MAX_MENTIONS:
        raise ApiError(422, "validation_failed", "Too many mentions in one message.")
    return list(seen)


def message_payload(message: ChatMessage, *, include_body: bool = True) -> dict[str, object]:
    return {
        "id": str(message.id),
        "channel_id": str(message.channel_id),
        "author_id": str(message.author_id) if message.author_id else None,
        "body": message.body if include_body and message.deleted_at is None else None,
        "mentions": [str(item) for item in message.mentions],
        "edited_at": message.edited_at.isoformat() if message.edited_at else None,
        "deleted": message.deleted_at is not None,
        "system": bool(message.system),
        "client_id": str(message.client_id) if message.client_id else None,
        "created_at": message.created_at.isoformat(),
    }


def channel_payload(
    channel: ChatChannel, *, unread_count: int = 0, last_message_at: datetime | None = None
) -> dict[str, object]:
    return {
        "id": str(channel.id),
        "team_id": str(channel.team_id),
        "project_id": str(channel.project_id) if channel.project_id else None,
        "name": channel.name,
        "description": channel.description,
        "type": channel.type,
        "archived": channel.archived_at is not None,
        "standup_enabled": bool(channel.standup_enabled),
        "standup_time": (
            f"{channel.standup_time.hour:02d}:{channel.standup_time.minute:02d}"
            if channel.standup_time
            else None
        ),
        "standup_prompt": channel.standup_prompt,
        "standup_last_posted_on": (
            channel.standup_last_posted_on.isoformat()
            if channel.standup_last_posted_on
            else None
        ),
        "created_at": channel.created_at.isoformat(),
        "unread_count": unread_count,
        "last_message_at": last_message_at.isoformat() if last_message_at else None,
    }


async def enforce_rate_limit(request: Request, principal_user: UUID, tenant_id: UUID) -> None:
    redis: Redis | None = getattr(request.app.state, "redis", None)
    if redis is None:
        return
    settings = request.app.state.settings
    key = f"chat:rate:{tenant_id}:{principal_user}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, RATE_WINDOW_SECONDS)
        if count > settings.chat_rate_limit_per_minute:
            ttl = await redis.ttl(key)
            raise ApiError(
                429,
                "rate_limited",
                "You are sending messages too quickly.",
                headers={"Retry-After": str(max(ttl, 1))},
            )
    except ApiError:
        raise
    except Exception:  # noqa: BLE001 - Redis failure must not block messaging
        return


async def publish_event(
    redis: Redis | None, channel: str, payload: dict[str, object]
) -> None:
    """Best-effort Redis Pub/Sub fan-out that also serves the background scheduler."""
    if redis is None:
        return
    try:
        await redis.publish(channel, json.dumps(payload, separators=(",", ":")))
    except Exception:  # noqa: BLE001 - live fan-out is best effort
        return


async def publish(request: Request, channel: str, payload: dict[str, object]) -> None:
    redis: Redis | None = getattr(request.app.state, "redis", None)
    await publish_event(redis, channel, payload)


def now() -> datetime:
    return datetime.now(tz=UTC)
