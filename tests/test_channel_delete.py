"""Deleting a chat channel (`P3-T21` follow-up).

`DELETE /chat/channels/{id}` removes a channel for everyone. It is a soft delete: messages stay in
the database for audit, but the channel is gone from listings and any lookup answers 404. Archive
remains the reversible option, on the update payload (`archived`).
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from neatsprint_lib.auth import Principal
from neatsprint_lib.errors import ApiError

from neatsprint_chat.api import router as chat_router
from neatsprint_chat.api.router import accessible_channel
from neatsprint_chat.db.models import ChatChannel

TENANT = uuid4()
USER = uuid4()


def _channel(**overrides: object) -> ChatChannel:
    values: dict[str, object] = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "team_id": uuid4(),
        "name": "general",
        "description": None,
        "type": "TEAM",
        "archived_at": None,
        "deleted_at": None,
        "created_at": datetime.now(tz=UTC),
    }
    values.update(overrides)
    return ChatChannel(**values)


def _principal(*permissions: str) -> Principal:
    return Principal(
        user_id=USER,
        tenant_id=TENANT,
        session_id=None,
        roles=("MANAGER",),
        permissions=frozenset(permissions),
        jti="test",
    )


def _session(channel: ChatChannel | None) -> AsyncMock:
    session = AsyncMock()
    session.get = AsyncMock(return_value=channel)
    return session


def _request() -> object:
    return type("Request", (), {"app": object()})()


@pytest.mark.asyncio
async def test_a_deleted_channel_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = _channel(deleted_at=datetime.now(tz=UTC))
    monkeypatch.setattr(
        chat_router, "team_members", AsyncMock(return_value={USER})
    )

    with pytest.raises(ApiError) as caught:
        await accessible_channel(_session(channel), _request(), _principal(), channel.id)  # type: ignore[arg-type]

    assert caught.value.status == 404


@pytest.mark.asyncio
async def test_an_archived_channel_is_still_reachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _channel(archived_at=datetime.now(tz=UTC))
    monkeypatch.setattr(
        chat_router, "team_members", AsyncMock(return_value={USER})
    )

    found = await accessible_channel(  # type: ignore[arg-type]
        _session(channel), _request(), _principal(), channel.id
    )

    assert found is channel


@pytest.mark.asyncio
async def test_another_tenant_gets_nothing() -> None:
    channel = _channel(tenant_id=uuid4())

    with pytest.raises(ApiError):
        await accessible_channel(  # type: ignore[arg-type]
            _session(channel), _request(), _principal(), channel.id
        )


def test_channel_payload_reports_archive_state() -> None:
    payload = chat_router.channel_payload(_channel(archived_at=datetime.now(tz=UTC)))
    assert payload["archived"] is True
    assert "deleted" not in payload


