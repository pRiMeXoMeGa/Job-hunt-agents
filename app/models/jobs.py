"""Companies, job postings and matches."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from .common import new_id, utcnow

AtsVendor = Literal[
    "greenhouse", "lever", "ashby", "workable", "smartrecruiters", "workday", "recruitee", "personio",
    "custom", "unknown"
]


class AtsInfo(BaseModel):
    vendor: AtsVendor = "unknown"
    board_token: str | None = None


class Company(BaseModel):
    id: str = Field(default_factory=lambda: new_id("cmp"))
    user_id: str
    name: str
    careers_url: str
    domain: str
    ats: AtsInfo = Field(default_factory=AtsInfo)
    last_scan_at: datetime | None = None
    scan_status: Literal["never", "ok", "unsupported", "failed"] = "never"
    scan_note: str = ""
    # Custom careers sites: last listing seen, so an unchanged page needs no AI call.
    page_hash: str = ""
    page_jobs: list[dict] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


class JobLocation(BaseModel):
    raw: str = ""
    city: str | None = None
    country: str | None = None  # ISO 3166-1 alpha-2 when known


class SalaryRange(BaseModel):
    min: float | None = None
    max: float | None = None
    currency: str | None = None  # ISO code when known
    period: str | None = None  # year | month | week | day | hour
    text: str | None = None  # the employer's own wording, when no structured numbers exist

    def display(self) -> str:
        def fmt(v: float) -> str:
            return f"{v:,.0f}" if v >= 100 else f"{v:,.2f}".rstrip("0").rstrip(".")
        if self.min is None and self.max is None:
            return (self.text or "").strip()
        lo, hi = self.min, self.max
        if lo is not None and hi is not None and lo != hi:
            amount = f"{fmt(lo)}–{fmt(hi)}"
        else:
            amount = fmt(lo if lo is not None else hi)
        cur = f"{self.currency} " if self.currency else ""
        per = f" / {self.period}" if self.period else ""
        return f"{cur}{amount}{per}"


class JobPosting(BaseModel):
    id: str = Field(default_factory=lambda: new_id("job"))
    user_id: str
    company_id: str
    company_name: str
    vendor: AtsVendor
    ats_job_id: str
    hash: str
    content_hash: str
    title: str
    department: str | None = None
    location: JobLocation = Field(default_factory=JobLocation)
    work_mode: Literal["onsite", "hybrid", "remote", "unknown"] = "unknown"
    employment_type: str | None = None
    description: str = ""
    apply_url: str
    posted_at: datetime | None = None
    salary: SalaryRange | None = None
    first_seen_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)
    status: Literal["open", "closed"] = "open"
    slim: bool = False  # older than the user's window: details dropped to save space


MatchLabel = Literal["strong", "good", "stretch", "hidden", "filtered"]


class Match(BaseModel):
    id: str = Field(default_factory=lambda: new_id("mat"))
    user_id: str
    job_id: str
    score: int
    label: MatchLabel
    reasons: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    filter_reasons: list[str] = Field(default_factory=list)
    subscores: dict[str, float] = Field(default_factory=dict)
    status: Literal["new", "notified", "skipped", "shortlisted"] = "new"
    created_at: datetime = Field(default_factory=utcnow)
