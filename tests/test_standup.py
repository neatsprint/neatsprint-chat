from __future__ import annotations

from datetime import UTC, date, datetime, time
from uuid import uuid4

import pytest

from neatsprint_chat.db.models import ChatChannel, ChatMessage
from neatsprint_chat.services.chat import channel_payload, message_payload
from neatsprint_chat.services.standup import (
    DEFAULT_STANDUP_PROMPT,
    format_hhmm,
    has_standup_content,
    is_standup_due,
    parse_hhmm,
    render_standup,
)


def _channel(**overrides: object) -> ChatChannel:
    values: dict[str, object] = {
        "id": uuid4(),
        "tenant_id": uuid4(),
        "team_id": uuid4(),
        "name": "Engineering",
        "type": "TEAM",
        "created_at": datetime.now(tz=UTC),
        "standup_enabled": True,
        "standup_time": time(9, 30),
    }
    values.update(overrides)
    return ChatChannel(**values)


def test_render_standup_uses_the_three_sections() -> None:
    body = render_standup("  Fixed the gateway bug ", "Ship the reminder job", "None")

    assert body == (
        "**Yesterday**\n"
        "Fixed the gateway bug\n"
        "\n"
        "**Today**\n"
        "Ship the reminder job\n"
        "\n"
        "**Blockers**\n"
        "None"
    )


def test_render_standup_marks_empty_sections_with_a_dash() -> None:
    body = render_standup("Reviewed PRs", None, "   ")

    assert "**Yesterday**\nReviewed PRs" in body
    assert "**Today**\n—" in body
    assert body.endswith("**Blockers**\n—")


def test_standup_content_requires_something_to_say() -> None:
    assert has_standup_content("Fixed CI", None, None) is True
    assert has_standup_content("  ", "", None) is False
    assert has_standup_content("  ", "Ship it", "") is True


def test_parse_hhmm_accepts_a_utc_time() -> None:
    assert parse_hhmm("09:30") == time(9, 30)
    assert parse_hhmm("00:00") == time(0, 0)
    assert parse_hhmm("23:59") == time(23, 59)
    assert format_hhmm(time(7, 5)) == "07:05"


@pytest.mark.parametrize("value", ["24:00", "9:30", "09:60", "noon", ""])
def test_parse_hhmm_rejects_bad_times(value: str) -> None:
    with pytest.raises(ValueError):
        parse_hhmm(value)


def test_standup_is_due_at_or_after_the_configured_minute() -> None:
    channel = _channel()

    assert is_standup_due(channel, datetime(2026, 12, 9, 9, 29, tzinfo=UTC)) is False
    assert is_standup_due(channel, datetime(2026, 12, 9, 9, 30, tzinfo=UTC)) is True
    assert is_standup_due(channel, datetime(2026, 12, 9, 17, 0, tzinfo=UTC)) is True


def test_standup_is_not_due_twice_on_the_same_day() -> None:
    channel = _channel(standup_last_posted_on=date(2026, 12, 9))

    assert is_standup_due(channel, datetime(2026, 12, 9, 17, 0, tzinfo=UTC)) is False
    assert is_standup_due(channel, datetime(2026, 12, 10, 9, 30, tzinfo=UTC)) is True


def test_standup_is_not_due_when_disabled_or_archived() -> None:
    at = datetime(2026, 12, 9, 9, 30, tzinfo=UTC)

    assert is_standup_due(_channel(standup_enabled=False), at) is False
    assert is_standup_due(_channel(archived_at=at), at) is False
    assert is_standup_due(_channel(standup_time=None), at) is False


def test_standup_message_shows_a_system_author() -> None:
    message = ChatMessage(
        id=uuid4(),
        tenant_id=uuid4(),
        channel_id=uuid4(),
        author_id=None,
        body=DEFAULT_STANDUP_PROMPT,
        mentions=[],
        system=True,
        created_at=datetime.now(tz=UTC),
    )

    payload = message_payload(message)

    assert payload["author_id"] is None
    assert payload["system"] is True


def test_channel_payload_carries_the_standup_schedule() -> None:
    channel = _channel(standup_prompt="Scrum time", standup_last_posted_on=date(2026, 12, 8))

    payload = channel_payload(channel)

    assert payload["standup_enabled"] is True
    assert payload["standup_time"] == "09:30"
    assert payload["standup_prompt"] == "Scrum time"
    assert payload["standup_last_posted_on"] == "2026-12-08"
