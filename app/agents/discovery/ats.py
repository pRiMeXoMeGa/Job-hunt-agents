"""Detect which applicant-tracking system (ATS) hosts a company's jobs."""
from __future__ import annotations

import re
from urllib.parse import urlparse

from app.models.jobs import AtsInfo

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("greenhouse", re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?(?:[^\"'\s]*&)?for=([A-Za-z0-9_-]+)", re.I)),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?!embed\b)([A-Za-z0-9_-]+)", re.I)),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)", re.I)),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_.-]+)", re.I)),
    ("lever", re.compile(r"api\.(?:eu\.)?lever\.co/v0/postings/([A-Za-z0-9_.-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)", re.I)),
    ("ashby", re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([A-Za-z0-9_.%-]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/api/v\d+/(?:widget/)?accounts/([A-Za-z0-9_-]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/(?!api\b|j/)([A-Za-z0-9_-]+)", re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)", re.I)),
    ("smartrecruiters", re.compile(r"api\.smartrecruiters\.com/v1/companies/([A-Za-z0-9_-]+)", re.I)),
    ("workday", re.compile(r"([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com", re.I)),
    ("recruitee", re.compile(r"([a-z0-9-]+)\.recruitee\.com", re.I)),
    ("personio", re.compile(r"([a-z0-9-]+)\.jobs\.personio\.(?:de|com)", re.I)),
]

SUPPORTED = {"greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee", "personio"}


def detect(text: str) -> AtsInfo:
    """Find an ATS reference in a URL or an HTML page."""
    for vendor, pattern in _PATTERNS:
        m = pattern.search(text)
        if m:
            token = m.group(1).strip("/").split("?")[0].split("#")[0]
            return AtsInfo(vendor=vendor, board_token=token)
    return AtsInfo()


def domain_of(url: str) -> str:
    """Stable dedup key for a company: host without www (+ ATS board path for shared ATS hosts)."""
    parsed = urlparse(url if "://" in url else "https://" + url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    ats = detect(url)
    if ats.vendor != "unknown" and ats.board_token and ats.vendor != "workday":
        return f"{ats.vendor}:{ats.board_token.lower()}"
    return host
