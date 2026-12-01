"""Parse "company + careers URL" lists from chat messages."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from app.agents.discovery.ats import detect

_URL = re.compile(r"(https?://[^\s,;<>\"']+|(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[^\s,;<>\"']*)?)", re.I)
_SEPARATORS = " \t-–—:|,;•*·>"
_NOT_DOMAINS = re.compile(r"^\d+(\.\d+)+$")  # version numbers, prices


@dataclass
class CompanyLine:
    name: str
    url: str


def _derive_name(url: str) -> str:
    ats = detect(url)
    if ats.board_token and ats.vendor not in ("unknown", "workday"):
        token = ats.board_token
    else:
        host = (urlparse(url).hostname or "").removeprefix("www.")
        labels = [l for l in host.split(".") if l not in ("careers", "jobs", "apply", "boards", "join", "work")]
        token = labels[0] if labels else host
    return re.sub(r"[-_]+", " ", token).strip().title()


_PERSONAL_HOSTS = ("linkedin.com", "github.com", "gitlab.com", "medium.com", "behance.net", "dribbble.com", "gmail.com")
_CAREERS_HINT = re.compile(r"career|jobs?\b|/jobs|join|work-with-us|positions|openings|vacanc|opportunit|hiring", re.I)


def looks_like_careers_url(url: str) -> bool:
    host = (urlparse(url if "://" in url else "https://" + url).hostname or "").lower()
    if any(host.endswith(h) for h in _PERSONAL_HOSTS):
        return False
    return detect(url).vendor != "unknown" or bool(_CAREERS_HINT.search(url))


def parse_company_lines(text: str) -> list[CompanyLine]:
    out: list[CompanyLine] = []
    seen: set[str] = set()
    for line in text.splitlines():
        m = _URL.search(line)
        if not m:
            continue
        raw = m.group(1).rstrip(").,")
        if _NOT_DOMAINS.match(raw) or "@" in line[max(0, m.start() - 1): m.start() + 1]:
            continue
        url = raw if raw.lower().startswith("http") else "https://" + raw
        if url.lower() in seen:
            continue
        seen.add(url.lower())
        name = (line[: m.start()] + " " + line[m.end():]).strip(_SEPARATORS + " ").strip()
        name = re.sub(r"\s+", " ", name)
        if not name or len(name) > 60:
            name = _derive_name(url)
        out.append(CompanyLine(name=name, url=url))
    return out
