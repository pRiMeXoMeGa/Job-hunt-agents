"""Channel abstraction: how messages reach the user."""
from __future__ import annotations

from typing import Protocol

from app.db.store import User
from app.models.messages import OutboundMessage


class Sender(Protocol):
    async def send(self, user: User, msg: OutboundMessage) -> None: ...


class RecordingSender:
    """Test double that records everything sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, OutboundMessage]] = []

    async def send(self, user: User, msg: OutboundMessage) -> None:
        self.sent.append((user.id, msg))

    def texts(self) -> list[str]:
        return [m.text for _, m in self.sent]

    def clear(self) -> None:
        self.sent.clear()
