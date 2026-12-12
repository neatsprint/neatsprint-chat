"""Chat HTTP API: channels, messages, read state and WebSocket tickets.

Access is team-based: a channel belongs to a team and only its members read or write it.
Holders of ``chat:channel:manage`` may also read tenant channels for moderation.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import JSONResponse, Response
from neatsprint_lib.auth import Principal, get_principal, require_permission
from neatsprint_lib.db import get_tenant_session
from neatsprint_lib.errors import ApiError
from neatsprint_lib.ids import new_id
from redis.asyncio import Redis
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from neatsprint_chat.api.schemas import (
    ChannelCreate,
    ChannelUpdate,
    MessageCreate,
    MessageUpdate,
    ReadRequest,
    ReportCreate,
    ReportResolve,
    StandupConfig,
    StandupPost,
    TicketCreate,
    TicketOut,
)
from neatsprint_chat.db.models import ChatChannel, ChatMessage, ChatMessageReport, ChatRead
from neatsprint_chat.services.chat import (
    channel_payload,
    enforce_rate_limit,
    message_payload,
    now,
    parse_mentions,
    publish,
)
from neatsprint_chat.services.membership import require_membership, team_members, user_teams
from neatsprint_chat.services.standup import has_standup_content, parse_hhmm, render_standup

router = APIRouter(tags=["chat"])

SessionDep = Annotated[AsyncSession, Depends(get_tenant_session)]
ChannelView = Annotated[Principal, Depends(require_permission("chat:channel:view"))]
ChannelManage = Annotated[Principal, Depends(require_permission("chat:channel:manage"))]
MessageSend = Annotated[Principal, Depends(require_permission("chat:message:send"))]
ModeratePrincipal = Annotated[Principal, Depends(require_permission("chat:message:moderate"))]
AnyPrincipal = Annotated[Principal, Depends(get_principal)]

MANAGE_PERMISSION = "chat:channel:manage"
MODERATE_PERMISSION = "chat:message:moderate"


@router.get("/ping", tags=["platform"], summary="Service liveness echo")
async def ping() -> dict[str, object]:
    return {"ping": "pong", "service": "chat"}


def envelope(request: Request, data: object, **meta: object) -> dict[str, object]:
    return {
        "data": data,
        "meta": {"request_id": getattr(request.state, "request_id", None), **meta},
    }


async def accessible_channel(
    session: AsyncSession,
    request: Request,
    principal: Principal,
    channel_id: UUID,
    *,
    require_send: bool = False,
) -> ChatChannel:
    channel = await session.get(ChatChannel, channel_id)
    if (
        channel is None
        or channel.tenant_id != principal.tenant_id
        or channel.deleted_at is not None
    ):
        raise ApiError(404, "not_found", "Channel not found.")
    members = await team_members(request.app, principal.tenant_id, channel.team_id)
    if members is None:
        raise ApiError(
            503, "dependency_unavailable", "Team membership could not be checked."
        )
    is_member = principal.user_id in members
    if require_send and not is_member:
        raise ApiError(403, "permission_denied", "You are not a member of this channel.")
    if not is_member and not principal.can(MANAGE_PERMISSION):
        raise ApiError(404, "not_found", "Channel not found.")
    return channel


async def _unread(session: AsyncSession, channel_id: UUID, user_id: UUID) -> int:
    last = await session.get(ChatRead, {"channel_id": channel_id, "user_id": user_id})
    query = select(func.count()).select_from(ChatMessage).where(
        ChatMessage.channel_id == channel_id,
        ChatMessage.deleted_at.is_(None),
        or_(ChatMessage.author_id.is_(None), ChatMessage.author_id != user_id),
    )
    if last is not None:
        anchor = await session.get(ChatMessage, last.last_read_message_id)
        if anchor is not None:
            query = query.where(ChatMessage.created_at > anchor.created_at)
    return int((await session.execute(query)).scalar_one())


@router.get("/channels", summary="Channels visible to me")
async def list_channels(
    principal: ChannelView, request: Request, session: SessionDep
) -> JSONResponse:
    manage = principal.can(MANAGE_PERMISSION)
    query = select(ChatChannel).where(
        ChatChannel.tenant_id == principal.tenant_id,
        ChatChannel.deleted_at.is_(None),
    )
    if not manage:
        teams = await user_teams(request.app, principal.tenant_id, principal.user_id)
        if teams is None:
            raise ApiError(
                503, "dependency_unavailable", "Team membership could not be checked."
            )
        if not teams:
            return JSONResponse(envelope(request, []))
        query = query.where(ChatChannel.team_id.in_(teams))
    channels = list(
        (await session.execute(query.order_by(ChatChannel.name))).scalars()
    )[:200]
    payload = []
    for channel in channels:
        last = (
            await session.execute(
                select(ChatMessage.created_at)
                .where(
                    ChatMessage.channel_id == channel.id,
                    ChatMessage.deleted_at.is_(None),
                )
                .order_by(ChatMessage.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        payload.append(
            channel_payload(
                channel,
                unread_count=await _unread(session, channel.id, principal.user_id),
                last_message_at=last,
            )
        )
    return JSONResponse(envelope(request, payload))


@router.post("/channels", status_code=status.HTTP_201_CREATED, summary="Create a channel")
async def create_channel(
    payload: ChannelCreate,
    principal: ChannelManage,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    await require_membership(
        request.app, principal.tenant_id, payload.team_id, principal.user_id
    )
    channel = ChatChannel(
        id=new_id(),
        tenant_id=principal.tenant_id,
        team_id=payload.team_id,
        project_id=payload.project_id,
        name=payload.name.strip(),
        description=payload.description,
        type=payload.type,
        created_by=principal.user_id,
    )
    session.add(channel)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ApiError(
            409, "channel_exists", "A channel with that name already exists on the team."
        ) from exc
    return JSONResponse(
        envelope(request, channel_payload(channel)), status_code=status.HTTP_201_CREATED
    )


@router.patch("/channels/{channel_id}", summary="Update a channel")
async def update_channel(
    channel_id: UUID,
    payload: ChannelUpdate,
    principal: ChannelManage,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    channel = await accessible_channel(session, request, principal, channel_id)
    fields = payload.model_dump(exclude_unset=True)
    if "name" in fields and fields["name"] is not None:
        fields["name"] = str(fields["name"]).strip()
    if "archived" in fields and fields["archived"] is not None:
        channel.archived_at = now() if fields.pop("archived") else None
    for key, value in fields.items():
        setattr(channel, key, value)
    channel.updated_by = principal.user_id
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ApiError(
            409, "channel_exists", "A channel with that name already exists on the team."
        ) from exc
    return JSONResponse(envelope(request, channel_payload(channel)))


@router.delete(
    "/channels/{channel_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a channel",
)
async def delete_channel(
    channel_id: UUID,
    principal: ChannelManage,
    request: Request,
    session: SessionDep,
) -> Response:
    """Remove a channel for everyone (soft delete; history is kept for audit).

    Archive is the reversible option and lives on the update payload (`archived`).
    """
    channel = await accessible_channel(session, request, principal, channel_id)
    channel.deleted_at = now()
    channel.updated_by = principal.user_id
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/channels/{channel_id}/standup", summary="Configure the daily scrum reminder")
async def configure_standup(
    channel_id: UUID,
    payload: StandupConfig,
    principal: ChannelManage,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    channel = await accessible_channel(session, request, principal, channel_id)
    if channel.archived_at is not None:
        raise ApiError(409, "channel_archived", "This channel is archived.")
    try:
        standup_time = parse_hhmm(payload.time) if payload.time else channel.standup_time
    except ValueError as exc:
        raise ApiError(422, "validation_failed", "Use a UTC time in HH:MM format.") from exc
    if payload.enabled and standup_time is None:
        raise ApiError(
            422, "validation_failed", "Set a UTC time before enabling the daily scrum."
        )
    channel.standup_enabled = payload.enabled
    channel.standup_time = standup_time
    if payload.prompt is not None:
        channel.standup_prompt = payload.prompt.strip() or None
    channel.updated_by = principal.user_id
    await session.commit()
    return JSONResponse(envelope(request, channel_payload(channel)))


@router.post(
    "/channels/{channel_id}/standup",
    status_code=status.HTTP_201_CREATED,
    summary="Post a daily scrum update",
)
async def post_standup(
    channel_id: UUID,
    payload: StandupPost,
    principal: MessageSend,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    channel = await accessible_channel(
        session, request, principal, channel_id, require_send=True
    )
    if channel.archived_at is not None:
        raise ApiError(409, "channel_archived", "This channel is archived.")
    answers = (payload.yesterday, payload.today, payload.blockers)
    if not has_standup_content(*answers):
        raise ApiError(422, "validation_failed", "Answer at least one scrum question.")
    body = render_standup(payload.yesterday, payload.today, payload.blockers)
    mentions = parse_mentions(body, [])
    await enforce_rate_limit(request, principal.user_id, principal.tenant_id)

    if payload.client_id is not None:
        existing = (
            await session.execute(
                select(ChatMessage).where(
                    ChatMessage.channel_id == channel_id,
                    ChatMessage.client_id == payload.client_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return JSONResponse(envelope(request, message_payload(existing)))

    message = ChatMessage(
        id=new_id(),
        tenant_id=principal.tenant_id,
        channel_id=channel_id,
        author_id=principal.user_id,
        body=body,
        mentions=mentions,
        client_id=payload.client_id,
        created_by=principal.user_id,
    )
    session.add(message)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = (
            await session.execute(
                select(ChatMessage).where(
                    ChatMessage.channel_id == channel_id,
                    ChatMessage.client_id == payload.client_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return JSONResponse(envelope(request, message_payload(existing)))
        raise ApiError(409, "duplicate_message", "The message was already sent.") from None

    rendered = message_payload(message)
    await publish(
        request,
        f"chat:channel:{channel_id}",
        {"type": "message", "channel_id": str(channel_id), "message": rendered},
    )
    return JSONResponse(
        envelope(request, rendered), status_code=status.HTTP_201_CREATED
    )


@router.get("/channels/{channel_id}/messages", summary="Message history (cursor)")
async def list_messages(
    channel_id: UUID,
    principal: ChannelView,
    request: Request,
    session: SessionDep,
    before: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
) -> JSONResponse:
    await accessible_channel(session, request, principal, channel_id)
    query = select(ChatMessage).where(ChatMessage.channel_id == channel_id)
    if before is not None:
        anchor = await session.get(ChatMessage, before)
        if anchor is None or anchor.channel_id != channel_id:
            raise ApiError(404, "not_found", "Message not found.")
        query = query.where(ChatMessage.created_at < anchor.created_at)
    rows = list(
        (
            await session.execute(
                query.order_by(ChatMessage.created_at.desc()).limit(limit + 1)
            )
        ).scalars()
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    page.reverse()
    next_cursor = str(page[0].id) if has_more and page else None
    return JSONResponse(
        envelope(
            request,
            [message_payload(message) for message in page],
            next_cursor=next_cursor,
        )
    )


@router.post(
    "/channels/{channel_id}/messages",
    status_code=status.HTTP_201_CREATED,
    summary="Send a message",
)
async def send_message(
    channel_id: UUID,
    payload: MessageCreate,
    principal: MessageSend,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    channel = await accessible_channel(
        session, request, principal, channel_id, require_send=True
    )
    if channel.archived_at is not None:
        raise ApiError(409, "channel_archived", "This channel is archived.")
    body = payload.body.strip()
    if not body:
        raise ApiError(422, "validation_failed", "Write a message first.")
    mentions = parse_mentions(body, payload.mentions)
    await enforce_rate_limit(request, principal.user_id, principal.tenant_id)

    if payload.client_id is not None:
        existing = (
            await session.execute(
                select(ChatMessage).where(
                    ChatMessage.channel_id == channel_id,
                    ChatMessage.client_id == payload.client_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return JSONResponse(envelope(request, message_payload(existing)))

    message = ChatMessage(
        id=new_id(),
        tenant_id=principal.tenant_id,
        channel_id=channel_id,
        author_id=principal.user_id,
        body=body,
        mentions=mentions,
        client_id=payload.client_id,
        created_by=principal.user_id,
    )
    session.add(message)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = (
            await session.execute(
                select(ChatMessage).where(
                    ChatMessage.channel_id == channel_id,
                    ChatMessage.client_id == payload.client_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return JSONResponse(envelope(request, message_payload(existing)))
        raise ApiError(409, "duplicate_message", "The message was already sent.") from None

    rendered = message_payload(message)
    await publish(
        request,
        f"chat:channel:{channel_id}",
        {"type": "message", "channel_id": str(channel_id), "message": rendered},
    )
    return JSONResponse(
        envelope(request, rendered), status_code=status.HTTP_201_CREATED
    )


@router.patch("/messages/{message_id}", summary="Edit my message")
async def edit_message(
    message_id: UUID,
    payload: MessageUpdate,
    principal: MessageSend,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    message = await session.get(ChatMessage, message_id)
    if message is None or message.tenant_id != principal.tenant_id:
        raise ApiError(404, "not_found", "Message not found.")
    await accessible_channel(session, request, principal, message.channel_id)
    if message.system:
        raise ApiError(403, "system_message", "System messages cannot be edited.")
    if message.author_id != principal.user_id:
        raise ApiError(403, "permission_denied", "You can only edit your own messages.")
    if message.deleted_at is not None:
        raise ApiError(404, "not_found", "Message not found.")
    settings = request.app.state.settings
    if message.created_at < now() - timedelta(minutes=settings.chat_edit_window_minutes):
        raise ApiError(409, "edit_window_closed", "This message is too old to edit.")
    body = payload.body.strip()
    if not body:
        raise ApiError(422, "validation_failed", "Write a message first.")
    message.body = body
    message.mentions = parse_mentions(body, [])
    message.edited_at = now()
    message.updated_by = principal.user_id
    await session.commit()
    rendered = message_payload(message)
    await publish(
        request,
        f"chat:channel:{message.channel_id}",
        {"type": "message_updated", "channel_id": str(message.channel_id), "message": rendered},
    )
    return JSONResponse(envelope(request, rendered))


@router.delete(
    "/messages/{message_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete my message (or any, with moderate)",
)
async def delete_message(
    message_id: UUID,
    principal: MessageSend,
    request: Request,
    session: SessionDep,
) -> Response:
    message = await session.get(ChatMessage, message_id)
    if message is None or message.tenant_id != principal.tenant_id:
        raise ApiError(404, "not_found", "Message not found.")
    await accessible_channel(session, request, principal, message.channel_id)
    if (
        message.author_id != principal.user_id
        and not principal.can(MODERATE_PERMISSION)
    ):
        raise ApiError(403, "permission_denied", "You cannot delete that message.")
    if message.deleted_at is None:
        message.deleted_at = now()
        message.updated_by = principal.user_id
        await session.commit()
    await publish(
        request,
        f"chat:channel:{message.channel_id}",
        {"type": "message_deleted", "channel_id": str(message.channel_id), "id": str(message.id)},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def report_payload(
    report: ChatMessageReport,
    message: ChatMessage | None,
    channel: ChatChannel | None,
) -> dict[str, object]:
    return {
        "id": str(report.id),
        "channel_id": str(report.channel_id),
        "channel_name": channel.name if channel else None,
        "message_id": str(report.message_id),
        "message": message_payload(message) if message else None,
        "reporter_id": str(report.reporter_id),
        "reason": report.reason,
        "detail": report.detail,
        "status": report.status,
        "resolved_by": str(report.resolved_by) if report.resolved_by else None,
        "resolved_at": report.resolved_at.isoformat() if report.resolved_at else None,
        "resolution_note": report.resolution_note,
        "created_at": report.created_at.isoformat(),
    }


async def _report_payload(
    session: AsyncSession, report: ChatMessageReport
) -> dict[str, object]:
    message = await session.get(ChatMessage, report.message_id)
    channel = await session.get(ChatChannel, report.channel_id)
    return report_payload(report, message, channel)


@router.post(
    "/messages/{message_id}/report",
    status_code=status.HTTP_201_CREATED,
    summary="Report a message to moderators",
)
async def report_message(
    message_id: UUID,
    payload: ReportCreate,
    principal: ChannelView,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    message = await session.get(ChatMessage, message_id)
    if message is None or message.tenant_id != principal.tenant_id:
        raise ApiError(404, "not_found", "Message not found.")
    await accessible_channel(
        session, request, principal, message.channel_id, require_send=True
    )
    if message.author_id == principal.user_id:
        raise ApiError(403, "self_report_forbidden", "You cannot report your own message.")
    if message.system:
        raise ApiError(403, "system_message", "System messages cannot be reported.")
    if message.deleted_at is not None:
        raise ApiError(404, "not_found", "Message not found.")
    existing = (
        await session.execute(
            select(ChatMessageReport).where(
                ChatMessageReport.message_id == message_id,
                ChatMessageReport.reporter_id == principal.user_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return JSONResponse(envelope(request, await _report_payload(session, existing)))
    report = ChatMessageReport(
        id=new_id(),
        tenant_id=principal.tenant_id,
        channel_id=message.channel_id,
        message_id=message_id,
        reporter_id=principal.user_id,
        reason=payload.reason,
        detail=(payload.detail or "").strip() or None,
        status="OPEN",
        created_by=principal.user_id,
    )
    session.add(report)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = (
            await session.execute(
                select(ChatMessageReport).where(
                    ChatMessageReport.message_id == message_id,
                    ChatMessageReport.reporter_id == principal.user_id,
                )
            )
        ).scalar_one()
        return JSONResponse(envelope(request, await _report_payload(session, existing)))
    return JSONResponse(
        envelope(request, await _report_payload(session, report)),
        status_code=status.HTTP_201_CREATED,
    )


@router.get("/reports/count", summary="Open report count for moderators")
async def report_count(
    principal: ModeratePrincipal, request: Request, session: SessionDep
) -> JSONResponse:
    count = (
        await session.execute(
            select(func.count())
            .select_from(ChatMessageReport)
            .where(
                ChatMessageReport.tenant_id == principal.tenant_id,
                ChatMessageReport.status == "OPEN",
            )
        )
    ).scalar_one()
    return JSONResponse(envelope(request, {"open": int(count)}))


@router.get("/reports", summary="Moderator report queue")
async def list_reports(
    principal: ModeratePrincipal,
    request: Request,
    session: SessionDep,
    status_filter: str = Query(
        default="OPEN", alias="status", pattern="^(OPEN|RESOLVED|DISMISSED|ALL)$"
    ),
    limit: int = Query(default=100, ge=1, le=200),
) -> JSONResponse:
    query = select(ChatMessageReport).where(
        ChatMessageReport.tenant_id == principal.tenant_id
    )
    if status_filter != "ALL":
        query = query.where(ChatMessageReport.status == status_filter)
    reports = list(
        (
            await session.execute(
                query.order_by(ChatMessageReport.created_at.asc()).limit(limit)
            )
        ).scalars()
    )
    payload = [await _report_payload(session, report) for report in reports]
    return JSONResponse(envelope(request, payload))


@router.post("/reports/{report_id}/resolve", summary="Resolve a report")
async def resolve_report(
    report_id: UUID,
    payload: ReportResolve,
    principal: ModeratePrincipal,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    report = await session.get(ChatMessageReport, report_id)
    if report is None or report.tenant_id != principal.tenant_id:
        raise ApiError(404, "not_found", "Report not found.")
    if report.status != "OPEN":
        raise ApiError(409, "report_resolved", "That report is already resolved.")
    message = await session.get(ChatMessage, report.message_id)
    if message is None:
        raise ApiError(404, "not_found", "Message not found.")
    if payload.action == "DELETE_MESSAGE":
        if message.deleted_at is None:
            message.deleted_at = now()
            message.updated_by = principal.user_id
        others = (
            await session.execute(
                select(ChatMessageReport).where(
                    ChatMessageReport.message_id == report.message_id,
                    ChatMessageReport.status == "OPEN",
                )
            )
        ).scalars()
        for other in others:
            other.status = "RESOLVED"
            other.resolved_by = principal.user_id
            other.resolved_at = now()
            other.resolution_note = payload.note or "Message deleted"
        report.status = "RESOLVED"
    else:
        report.status = "DISMISSED"
    report.resolved_by = principal.user_id
    report.resolved_at = now()
    report.resolution_note = (payload.note or "").strip() or None
    report.updated_by = principal.user_id
    await session.commit()
    if payload.action == "DELETE_MESSAGE":
        await publish(
            request,
            f"chat:channel:{report.channel_id}",
            {
                "type": "message_deleted",
                "channel_id": str(report.channel_id),
                "id": str(report.message_id),
            },
        )
    return JSONResponse(envelope(request, await _report_payload(session, report)))


@router.post("/channels/{channel_id}/read", summary="Mark a channel read")
async def mark_read(
    channel_id: UUID,
    payload: ReadRequest,
    principal: ChannelView,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    await accessible_channel(session, request, principal, channel_id)
    message = await session.get(ChatMessage, payload.message_id)
    if message is None or message.channel_id != channel_id:
        raise ApiError(404, "not_found", "Message not found.")
    read = await session.get(ChatRead, {"channel_id": channel_id, "user_id": principal.user_id})
    if read is None:
        session.add(
            ChatRead(
                tenant_id=principal.tenant_id,
                channel_id=channel_id,
                user_id=principal.user_id,
                last_read_message_id=payload.message_id,
            )
        )
    else:
        await session.execute(
            update(ChatRead)
            .where(
                ChatRead.channel_id == channel_id,
                ChatRead.user_id == principal.user_id,
            )
            .values(last_read_message_id=payload.message_id, updated_at=now())
        )
    await session.commit()
    return JSONResponse(
        envelope(
            request,
            {
                "channel_id": str(channel_id),
                "last_read_message_id": str(payload.message_id),
                "unread_count": 0,
            },
        )
    )


@router.post("/tickets", summary="Mint a single-use WebSocket ticket")
async def create_ticket(
    principal: AnyPrincipal,
    request: Request,
    payload: TicketCreate | None = None,
) -> JSONResponse:
    redis: Redis | None = getattr(request.app.state, "redis", None)
    if redis is None:
        raise ApiError(503, "dependency_unavailable", "Live chat is unavailable.")
    settings = request.app.state.settings
    ticket = secrets.token_urlsafe(32)
    key = f"chat:ticket:{hashlib.sha256(ticket.encode()).hexdigest()}"
    value = json.dumps(
        {
            "user_id": str(principal.user_id),
            "tenant_id": str(principal.tenant_id),
            "roles": list(principal.roles),
            "permissions": sorted(principal.permissions),
            "client": payload.client if payload is not None else "WEB",
        }
    )
    try:
        await redis.set(key, value, ex=settings.chat_ticket_ttl_seconds)
    except Exception as exc:  # noqa: BLE001 - Redis is required for live chat
        raise ApiError(503, "dependency_unavailable", "Live chat is unavailable.") from exc
    return JSONResponse(
        envelope(
            request,
            TicketOut(
                ticket=ticket, expires_in=settings.chat_ticket_ttl_seconds
            ).model_dump(mode="json"),
        ),
        headers={"Cache-Control": "no-store"},
    )
