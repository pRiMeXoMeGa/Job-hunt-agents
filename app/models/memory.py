"""Memory models. See docs/04-memory-manager.md."""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

from .common import new_id, utcnow


class MemoryType(str, Enum):
    PROFILE_FACT = "PROFILE_FACT"
    PREFERENCE = "PREFERENCE"
    ANSWER = "ANSWER"
    EPISODE = "EPISODE"
    PROCEDURE = "PROCEDURE"


class Sensitivity(str, Enum):
    S0 = "S0"  # public
    S1 = "S1"  # personal
    S2 = "S2"  # sensitive (salary, visa, notice period)
    S3 = "S3"  # special category (EEO, health, religion)
    S4 = "S4"  # secret: never stored as memory

    @property
    def rank(self) -> int:
        return int(self.value[1])

    @classmethod
    def max(cls, *levels: "Sensitivity") -> "Sensitivity":
        return max(levels, key=lambda s: s.rank)


class Durability(str, Enum):
    permanent = "permanent"
    stable = "stable"
    temporary = "temporary"
    one_off = "one_off"


class Explicitness(str, Enum):
    remember = "remember"  # "remember that ..."
    explicit = "explicit"  # stated directly
    inferred = "inferred"


class SourceKind(str, Enum):
    user_chat = "user_chat"
    user_upload = "user_upload"
    agent_event = "agent_event"
    untrusted_web = "untrusted_web"  # job pages, careers sites, emails


class MemoryStatus(str, Enum):
    active = "active"
    tentative = "tentative"
    pending_confirmation = "pending_confirmation"
    superseded = "superseded"


class ListOp(str, Enum):
    replace = "replace"
    add = "add"
    remove = "remove"


class Scope(BaseModel):
    level: Literal["global", "country", "company", "job"] = "global"
    ref: str | None = None  # ISO country code, company id or job id

    def key(self) -> str:
        return self.level if self.ref is None else f"{self.level}:{self.ref}"


class Source(BaseModel):
    kind: SourceKind
    message_id: str | None = None
    document_id: str | None = None
    channel: str | None = None


class CandidateMemory(BaseModel):
    """What the extractor proposes. Nothing here is trusted yet."""

    statement: str
    proposed_type: MemoryType = MemoryType.PROFILE_FACT
    proposed_key: str | None = None
    value: Any = None
    list_op: ListOp = ListOp.replace
    scope: Scope = Field(default_factory=Scope)
    durability: Durability | None = None
    explicitness: Explicitness = Explicitness.explicit
    sensitivity_hint: Sensitivity | None = None
    answers_question_id: str | None = None
    valid_to: datetime | None = None
    confidence: float = 0.8


class Memory(BaseModel):
    id: str = Field(default_factory=lambda: new_id("mem"))
    user_id: str
    type: MemoryType
    key: str | None = None
    value: Any = None
    text: str
    scope: Scope = Field(default_factory=Scope)
    sensitivity: Sensitivity = Sensitivity.S1
    durability: Durability = Durability.stable
    status: MemoryStatus = MemoryStatus.active
    confidence: float = 0.8
    importance: float = 1.0
    source: Source
    valid_from: datetime = Field(default_factory=utcnow)
    valid_to: datetime | None = None
    recorded_at: datetime = Field(default_factory=utcnow)
    last_confirmed_at: datetime | None = None
    supersedes: str | None = None
    superseded_by: str | None = None
    version: int = 1

    def is_current(self, now: datetime | None = None) -> bool:
        now = now or utcnow()
        if self.status not in (MemoryStatus.active, MemoryStatus.tentative):
            return False
        return self.valid_to is None or self.valid_to > now


class OpKind(str, Enum):
    ADD = "ADD"
    SUPERSEDE = "SUPERSEDE"
    NOOP = "NOOP"
    CONFLICT = "CONFLICT"
    DROPPED = "DROPPED"
    REJECTED = "REJECTED"  # blocked by the source gate or validation
    FORGET = "FORGET"
    UNDO = "UNDO"
    CONFIRM = "CONFIRM"


class MemoryOp(BaseModel):
    id: str = Field(default_factory=lambda: new_id("op"))
    user_id: str
    kind: OpKind
    memory_id: str | None = None
    previous_id: str | None = None
    key: str | None = None
    reason: str = ""
    acknowledge: bool = False  # should the user get a receipt?
    at: datetime = Field(default_factory=utcnow)


class PendingQuestion(BaseModel):
    id: str = Field(default_factory=lambda: new_id("pq"))
    user_id: str
    canonical_key: str | None = None
    question_text: str
    status: Literal["open", "answered", "expired"] = "open"
    application_ids: list[str] = Field(default_factory=list)
    asked_at: datetime = Field(default_factory=utcnow)
