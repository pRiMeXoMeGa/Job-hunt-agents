"""Public job-board APIs → normalized postings.

Each provider has a URL builder and a pure ``parse`` function (easy to test with fixtures).
"""
from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from bs4 import BeautifulSoup

from app.memory.normalize import COUNTRIES


@dataclass
class RawPosting:
    ats_job_id: str
    title: str
    location_raw: str
    department: str | None
    work_mode: str  # onsite | hybrid | remote | unknown
    employment_type: str | None
    description: str
    apply_url: str
    posted_at: datetime | None
    country_hint: str | None = None


def html_to_text(fragment: str) -> str:
    if not fragment:
        return ""
    soup = BeautifulSoup(html.unescape(fragment), "html.parser")
    for li in soup.find_all("li"):
        li.string = "• " + li.get_text(" ", strip=True)
    text = soup.get_text("\n")
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _mode(*hints: str | None) -> str:
    joined = " ".join(h.lower() for h in hints if h)
    if "hybrid" in joined:
        return "hybrid"
    if "remote" in joined:
        return "remote"
    if "onsite" in joined or "on-site" in joined or "in office" in joined or "in-office" in joined:
        return "onsite"
    return "unknown"


def _ts(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=timezone.utc)
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, OSError):
        return None


# --- Greenhouse ---------------------------------------------------------------
def greenhouse_url(token: str, eu: bool = False) -> str:
    host = "boards-api.eu.greenhouse.io" if eu else "boards-api.greenhouse.io"
    return f"https://{host}/v1/boards/{quote(token)}/jobs?content=true"


def parse_greenhouse(data: dict[str, Any]) -> list[RawPosting]:
    out = []
    for j in data.get("jobs", []):
        loc = (j.get("location") or {}).get("name") or ""
        depts = [d.get("name") for d in j.get("departments") or [] if d.get("name")]
        out.append(RawPosting(
            ats_job_id=str(j["id"]), title=j.get("title", "").strip(), location_raw=loc,
            department=depts[0] if depts else None, work_mode=_mode(loc, j.get("title")),
            employment_type=None, description=html_to_text(j.get("content", "")),
            apply_url=j.get("absolute_url", ""), posted_at=_ts(j.get("first_published") or j.get("updated_at")),
        ))
    return out


# --- Lever --------------------------------------------------------------------
def lever_url(token: str, eu: bool = False) -> str:
    host = "api.eu.lever.co" if eu else "api.lever.co"
    return f"https://{host}/v0/postings/{quote(token)}?mode=json"


def parse_lever(data: list[dict[str, Any]]) -> list[RawPosting]:
    out = []
    for j in data:
        cats = j.get("categories") or {}
        parts = [j.get("descriptionPlain") or html_to_text(j.get("description", ""))]
        for lst in j.get("lists") or []:
            parts.append(f"{lst.get('text', '')}\n{html_to_text(lst.get('content', ''))}")
        parts.append(j.get("additionalPlain") or "")
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        out.append(RawPosting(
            ats_job_id=str(j["id"]), title=(j.get("text") or "").strip(), location_raw=loc or "",
            department=cats.get("team") or cats.get("department"),
            work_mode=_mode(j.get("workplaceType"), loc), employment_type=cats.get("commitment"),
            description="\n\n".join(p for p in parts if p).strip(),
            apply_url=j.get("hostedUrl") or j.get("applyUrl") or "", posted_at=_ts(j.get("createdAt")),
            country_hint=j.get("country"),
        ))
    return out


# --- Ashby --------------------------------------------------------------------
def ashby_url(token: str) -> str:
    return f"https://api.ashbyhq.com/posting-api/job-board/{quote(token)}"


def parse_ashby(data: dict[str, Any]) -> list[RawPosting]:
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        addr = ((j.get("address") or {}).get("postalAddress") or {})
        loc = j.get("location") or addr.get("addressLocality") or ""
        url = j.get("jobUrl") or j.get("applyUrl") or ""
        job_id = j.get("id") or hashlib.sha1(url.encode()).hexdigest()[:12]
        mode = _mode(j.get("workplaceType"), loc)
        if mode == "unknown" and j.get("isRemote"):
            mode = "remote"
        out.append(RawPosting(
            ats_job_id=str(job_id), title=(j.get("title") or "").strip(), location_raw=loc,
            department=j.get("department") or j.get("team"), work_mode=mode,
            employment_type=j.get("employmentType"),
            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml", "")),
            apply_url=j.get("applyUrl") or url, posted_at=_ts(j.get("publishedAt")),
            country_hint=addr.get("addressCountry"),
        ))
    return out


# --- location helper ------------------------------------------------------------
_CITY_COUNTRY = {
    "dubai": "AE", "abu dhabi": "AE", "sharjah": "AE", "ajman": "AE", "riyadh": "SA", "jeddah": "SA",
    "dammam": "SA", "doha": "QA", "muscat": "OM", "manama": "BH", "kuwait city": "KW", "cairo": "EG",
    "amman": "JO", "london": "GB", "berlin": "DE", "amsterdam": "NL", "dublin": "IE", "paris": "FR",
    "singapore": "SG", "bangalore": "IN", "bengaluru": "IN", "mumbai": "IN", "new york": "US",
    "san francisco": "US", "toronto": "CA", "karachi": "PK", "lahore": "PK",
}


def split_location(raw: str, country_hint: str | None = None) -> tuple[str | None, str | None]:
    """'Dubai, United Arab Emirates' → ('Dubai', 'AE'). Best effort, never raises."""
    country = None
    if country_hint:
        country = COUNTRIES.get(country_hint.strip().lower()) or (country_hint.upper() if len(country_hint.strip()) == 2 else None)
    parts = [p.strip() for p in re.split(r"[,/|\-–]", raw or "") if p.strip()]
    city = None
    for p in parts:
        low = p.lower()
        if low in _CITY_COUNTRY:
            city = city or p
            country = country or _CITY_COUNTRY[low]
        elif low in COUNTRIES and len(low) > 2:
            country = country or COUNTRIES[low]
    if city is None and parts and parts[0].lower() not in COUNTRIES and "remote" not in parts[0].lower():
        city = parts[0]
    return city, country
