from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class ChannelCreate(BaseModel):
    team_id: UUID
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    type: Literal["TEAM", "PROJECT"] = "TEAM"
    project_id: UUID | None = None


class ChannelUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    archived: bool | None = None


class MessageCreate(BaseModel):
    body: str = Field(min_length=1, max_length=8000)
    client_id: UUID | None = None
    mentions: list[UUID] = Field(default_factory=list, max_length=20)


class MessageUpdate(BaseModel):
    body: str = Field(min_length=1, max_length=8000)


class ReadRequest(BaseModel):
    message_id: UUID


class TicketOut(BaseModel):
    ticket: str
    expires_in: int
    ws_path: str = "/api/v1/chat/ws"
