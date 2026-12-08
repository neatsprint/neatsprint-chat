"""Team membership lookups for chat access (P2-T02).

Membership lives in the Team service; chat calls its internal API and caches the answer
briefly. A lookup failure fails closed: chat denies access rather than guessing.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from uuid import UUID

import httpx
from neatsprint_lib.errors import ApiError

logger = logging.getLogger(__name__)

CACHE_SECONDS = 30
_member_cache: dict[tuple[str, str], tuple[float, frozenset[UUID]]] = {}
_team_cache: dict[tuple[str, str], tuple[float, frozenset[UUID]]] = {}


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=3)


def _service_token(app: Any) -> str:
    settings = app.state.settings
    token = settings.service_token or settings.bootstrap_token
    if not token:
        raise ApiError(503, "dependency_unavailable", "Team membership is not configured.")
    return str(token)

def clear_cache() -> None:
    _member_cache.clear()
    _team_cache.clear()


async def fetch_team_members(
    app: Any, tenant_id: UUID, team_id: UUID
) -> frozenset[UUID] | None:
    settings = app.state.settings
    try:
        async with _client() as client:
            response = await client.get(
                f"{settings.team_internal_url}/internal/teams/{team_id}/members",
                params={"tenant_id": str(tenant_id)},
                headers={"X-Service-Token": _service_token(app)},
            )
    except (httpx.HTTPError, ApiError):
        logger.warning("chat_team_members_unavailable", extra={"team_id": str(team_id)})
        return None
    if response.status_code != 200:
        return None
    payload = response.json().get("data")
    user_ids = payload.get("user_ids") if isinstance(payload, dict) else None
    if not isinstance(user_ids, list):
        return None
    try:
        return frozenset(UUID(str(item)) for item in user_ids)
    except (TypeError, ValueError):
        return None


async def team_members(
    app: Any, tenant_id: UUID, team_id: UUID
) -> frozenset[UUID] | None:
    key = (str(tenant_id), str(team_id))
    cached = _member_cache.get(key)
    now = time.monotonic()
    if cached is not None and cached[0] > now:
        return cached[1]
    members = await fetch_team_members(app, tenant_id, team_id)
    if members is not None:
        _member_cache[key] = (now + CACHE_SECONDS, members)
    return members


async def fetch_user_teams(
    app: Any, tenant_id: UUID, user_id: UUID
) -> frozenset[UUID] | None:
    settings = app.state.settings
    try:
        async with _client() as client:
            response = await client.get(
                f"{settings.team_internal_url}/internal/users/{user_id}/scope",
                params={"tenant_id": str(tenant_id)},
                headers={"X-Service-Token": _service_token(app)},
            )
    except (httpx.HTTPError, ApiError):
        logger.warning("chat_user_scope_unavailable", extra={"user_id": str(user_id)})
        return None
    if response.status_code != 200:
        return None
    payload = response.json().get("data")
    team_ids = payload.get("team_ids") if isinstance(payload, dict) else None
    if not isinstance(team_ids, list):
        return None
    try:
        return frozenset(UUID(str(item)) for item in team_ids)
    except (TypeError, ValueError):
        return None


async def user_teams(
    app: Any, tenant_id: UUID, user_id: UUID
) -> frozenset[UUID] | None:
    key = (str(tenant_id), str(user_id))
    cached = _team_cache.get(key)
    now = time.monotonic()
    if cached is not None and cached[0] > now:
        return cached[1]
    teams = await fetch_user_teams(app, tenant_id, user_id)
    if teams is not None:
        _team_cache[key] = (now + CACHE_SECONDS, teams)
    return teams


async def require_membership(
    app: Any, tenant_id: UUID, team_id: UUID, user_id: UUID
) -> None:
    members = await team_members(app, tenant_id, team_id)
    if members is None:
        raise ApiError(
            503, "dependency_unavailable", "Team membership could not be checked."
        )
    if user_id not in members:
        raise ApiError(403, "permission_denied", "You are not a member of this team.")
