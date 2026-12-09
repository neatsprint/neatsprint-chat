"""Daily scrum posts and the reminder scheduler (P2-T06, ADR-033).

A channel can enable a daily standup reminder. At the configured UTC minute the service
posts one prompt message into the channel and never again that day: the claim is a
conditional ``UPDATE`` on ``standup_last_posted_on``, so two replicas cannot both post.
Members answer with the three-section template, rendered server-side so web, desktop and
mobile get the same shape.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, date, datetime, time
from typing import Any
from uuid import UUID

from neatsprint_lib.ids import new_id
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from neatsprint_chat.db.models import ChatChannel, ChatMessage
from neatsprint_chat.services.chat import message_payload, publish_event

logger = logging.getLogger(__name__)

DEFAULT_STANDUP_PROMPT = "Daily scrum: post your **Yesterday**, **Today** and **Blockers**."
HHMM_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
SECTIONS = ("Yesterday", "Today", "Blockers")


def parse_hhmm(value: str) -> time:
    """Parse a ``HH:MM`` UTC wall-clock time or raise ``ValueError``."""
    match = HHMM_PATTERN.match(value.strip())
    if match is None:
        raise ValueError("expected HH:MM")
    return time(int(match.group(1)), int(match.group(2)))


def format_hhmm(value: time) -> str:
    return f"{value.hour:02d}:{value.minute:02d}"


def has_standup_content(
    yesterday: str | None, today: str | None, blockers: str | None
) -> bool:
    """True when at least one section has non-whitespace text."""
    return any((value or "").strip() for value in (yesterday, today, blockers))


def render_standup(yesterday: str | None, today: str | None, blockers: str | None) -> str:
    """Render the fixed three-section template, using an em dash for empty parts."""
    values = (yesterday, today, blockers)
    lines: list[str] = []
    for index, (label, value) in enumerate(zip(SECTIONS, values, strict=True)):
        lines.append(f"**{label}**")
        lines.append((value or "").strip() or "—")
        if index < len(SECTIONS) - 1:
            lines.append("")
    return "\n".join(lines)


def is_standup_due(channel: ChatChannel, at: datetime) -> bool:
    """True when the channel's prompt has not been posted yet on ``at``'s UTC day."""
    if not channel.standup_enabled or channel.archived_at is not None:
        return False
    if channel.standup_time is None:
        return False
    if channel.standup_time > at.time():
        return False
    return channel.standup_last_posted_on is None or channel.standup_last_posted_on < at.date()


async def post_due_standups(
    session: AsyncSession,
    redis: Any | None,
    *,
    at: datetime | None = None,
) -> list[UUID]:
    """Post one prompt per due channel; returns the ids that were published."""
    moment = at or datetime.now(tz=UTC)
    today: date = moment.date()
    channels = list(
        (
            await session.execute(
                select(ChatChannel).where(
                    ChatChannel.standup_enabled.is_(True),
                    ChatChannel.archived_at.is_(None),
                    ChatChannel.standup_time.is_not(None),
                )
            )
        ).scalars()
    )
    posted: list[UUID] = []
    for channel in channels:
        if not is_standup_due(channel, moment):
            continue
        claim = await session.execute(
            update(ChatChannel)
            .where(
                ChatChannel.id == channel.id,
                ChatChannel.standup_enabled.is_(True),
                or_(
                    ChatChannel.standup_last_posted_on.is_(None),
                    ChatChannel.standup_last_posted_on < today,
                ),
            )
            .values(standup_last_posted_on=today)
        )
        if getattr(claim, "rowcount", 0) != 1:
            # Another replica claimed today's prompt first; nothing to write here.
            continue
        prompt = (channel.standup_prompt or DEFAULT_STANDUP_PROMPT).strip()
        message = ChatMessage(
            id=new_id(),
            tenant_id=channel.tenant_id,
            channel_id=channel.id,
            author_id=None,
            system=True,
            body=prompt or DEFAULT_STANDUP_PROMPT,
            mentions=[],
        )
        session.add(message)
        await session.commit()
        posted.append(message.id)
        await publish_event(
            redis,
            f"chat:channel:{channel.id}",
            {
                "type": "message",
                "channel_id": str(channel.id),
                "message": message_payload(message),
            },
        )
    return posted


async def run_standup_scheduler(
    session_factory: async_sessionmaker[AsyncSession],
    redis: Any | None,
    stop: asyncio.Event,
    interval_seconds: int,
) -> None:
    """Poll for due channels until ``stop`` is set; failures never kill the loop."""
    interval = max(5, interval_seconds)
    while not stop.is_set():
        try:
            async with session_factory() as session:
                posted = await post_due_standups(session, redis)
                if posted:
                    logger.info("standup_prompts_posted", extra={"count": len(posted)})
        except Exception:  # noqa: BLE001 - the loop must survive failures
            logger.exception("standup_scheduler_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            continue
