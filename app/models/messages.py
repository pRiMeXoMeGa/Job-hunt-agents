"""Channel-agnostic message models.

Every channel adapter (Telegram now, WhatsApp/Slack later) converts its
platform payloads into these, so nothing else in the system knows which
app the user is chatting from.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from .common import new_id, utcnow

ChannelType = Literal["telegram", "whatsapp", "slack", "test"]


class Attachment(BaseModel):
    file_name: str
    mime_type: str | None = None
    data: bytes = b""


class InboundMessage(BaseModel):
    message_id: str = Field(default_factory=lambda: new_id("msg"))
    channel: ChannelType
    external_user_id: str
    text: str = ""
    attachments: list[Attachment] = Field(default_factory=list)
    callback_data: str | None = None  # set when the user taps a button
    received_at: datetime = Field(default_factory=utcnow)


class Button(BaseModel):
    label: str
    data: str  # compact payload, e.g. "skip:job_ab12" (Telegram limit: 64 bytes)


class OutboundMessage(BaseModel):
    text: str
    buttons: list[list[Button]] = Field(default_factory=list)  # rows of buttons
    urgent: bool = False  # bypasses quiet hours
