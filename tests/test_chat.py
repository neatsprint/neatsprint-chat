from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from neatsprint_lib.errors import ApiError

from neatsprint_chat.db.models import ChatChannel, ChatMessage
from neatsprint_chat.services.chat import (
    MAX_MENTIONS,
    channel_payload,
    enforce_rate_limit,
    message_payload,
    parse_mentions,
)


def test_parse_mentions_accepts_tokens_and_explicit_ids() -> None:
    explicit = uuid4()
    first = uuid4()
    second = uuid4()
    body = f"Hi @[Mia]({first}) and @[Noah]({second}); also @[Mia]({first})."

    mentions = parse_mentions(body, [explicit, first])

    assert mentions == [explicit, first, second]


def test_parse_mentions_ignores_malformed_tokens() -> None:
    assert parse_mentions("Hi @[Mia](not-a-uuid) and @[Noah]()") == []
    assert parse_mentions("plain text", []) == []


def test_parse_mentions_rejects_too_many() -> None:
    ids = " ".join(f"@[U]({uuid4()})" for _ in range(MAX_MENTIONS + 1))
    with pytest.raises(ApiError) as exc:
        parse_mentions(ids)
    assert exc.value.status == 422


def test_message_payload_hides_deleted_body() -> None:
    message_id = uuid4()
    author = uuid4()
    message = ChatMessage(
        id=message_id,
        tenant_id=uuid4(),
        channel_id=uuid4(),
        author_id=author,
        body="secret",
        mentions=[],
        created_at=datetime.now(tz=UTC),
        deleted_at=datetime.now(tz=UTC),
    )

    payload = message_payload(message)

    assert payload["id"] == str(message_id)
    assert payload["author_id"] == str(author)
    assert payload["body"] is None
    assert payload["deleted"] is True


def test_channel_payload_reports_archived_and_unread() -> None:
    channel = ChatChannel(
        id=uuid4(),
        tenant_id=uuid4(),
        team_id=uuid4(),
        project_id=None,
        name="Engineering",
        description="Team room",
        type="TEAM",
        archived_at=datetime.now(tz=UTC),
        created_at=datetime.now(tz=UTC),
    )

    payload = channel_payload(channel, unread_count=3)

    assert payload["name"] == "Engineering"
    assert payload["archived"] is True
    assert payload["unread_count"] == 3
    assert payload["project_id"] is None


class _FakeRedis:
    def __init__(self, count: int) -> None:
        self.count = count
        self.expires: list[tuple[str, int]] = []

    async def incr(self, key: str) -> int:
        return self.count

    async def expire(self, key: str, seconds: int) -> None:
        self.expires.append((key, seconds))

    async def ttl(self, key: str) -> int:
        return 17


def _request(redis: object, limit: int) -> SimpleNamespace:
    settings = SimpleNamespace(chat_rate_limit_per_minute=limit)
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(redis=redis, settings=settings))
    )


async def test_rate_limit_allows_under_the_limit() -> None:
    redis = _FakeRedis(count=1)
    await enforce_rate_limit(_request(redis, 3), uuid4(), uuid4())
    assert len(redis.expires) == 1
    assert redis.expires[0][1] == 60


async def test_rate_limit_rejects_over_the_limit_with_retry_after() -> None:
    redis = _FakeRedis(count=4)
    with pytest.raises(ApiError) as exc:
        await enforce_rate_limit(_request(redis, 3), uuid4(), uuid4())
    assert exc.value.status == 429
    assert exc.value.headers == {"Retry-After": "17"}


def test_report_payload_carries_the_message_snapshot() -> None:
    from neatsprint_chat.api.router import report_payload
    from neatsprint_chat.db.models import ChatMessageReport

    reporter = uuid4()
    message = ChatMessage(
        id=uuid4(),
        tenant_id=uuid4(),
        channel_id=uuid4(),
        author_id=uuid4(),
        body="reported text",
        mentions=[],
        created_at=datetime.now(tz=UTC),
    )
    channel = ChatChannel(
        id=message.channel_id,
        tenant_id=message.tenant_id,
        team_id=uuid4(),
        name="Engineering",
        type="TEAM",
        created_at=datetime.now(tz=UTC),
    )
    report = ChatMessageReport(
        id=uuid4(),
        tenant_id=message.tenant_id,
        channel_id=message.channel_id,
        message_id=message.id,
        reporter_id=reporter,
        reason="ABUSE",
        detail="please review",
        status="OPEN",
        created_at=datetime.now(tz=UTC),
    )

    payload = report_payload(report, message, channel)

    assert payload["reason"] == "ABUSE"
    assert payload["status"] == "OPEN"
    assert payload["channel_name"] == "Engineering"
    assert payload["message"]["body"] == "reported text"
    assert payload["reporter_id"] == str(reporter)
