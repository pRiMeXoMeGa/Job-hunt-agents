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
from app.models.jobs import SalaryRange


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
    salary: SalaryRange | None = None
    keep: bool = False       # custom sites: already stored and unchanged; just mark it as still open
    slim_only: bool = False  # custom sites: title unrelated to your targets, so details weren't fetched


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
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)  # plain dates count as UTC
    except (ValueError, OSError):
        return None


# --- salary helpers ------------------------------------------------------------
_PERIODS = [
    ("year", r"per\s+(?:year|annum)|a\s+year|annual(?:ly)?|yearly|/\s*(?:yr|year)|p\.?a\.?"),
    ("month", r"per\s+month|a\s+month|monthly|/\s*(?:mo|month)|p\.?m\.?"),
    ("week", r"per\s+week|weekly|/\s*(?:wk|week)"),
    ("day", r"per\s+day|daily|/\s*day"),
    ("hour", r"per\s+hour|an\s+hour|hourly|/\s*(?:hr|hour)"),
]
_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR"}
_CODES = "AED|USD|EUR|GBP|SAR|QAR|KWD|BHD|OMR|INR|CAD|AUD|CHF|SGD|PKR|EGP|SEK|NOK|DKK|PLN"
_CUR = rf"(?:{_CODES}|[$€£₹])"
_NUM = r"\d{1,3}(?:[,.\s]\d{3})*(?:\.\d+)?\s*[kKmM]?"
_RANGE = re.compile(
    rf"(?P<c1>{_CUR})\s?(?P<a>{_NUM})\s*(?:-|–|—|to)\s*(?P<c2>{_CUR})?\s?(?P<b>{_NUM})(?:\s*(?P<c3>{_CODES}))?"
    rf"|(?P<a2>{_NUM})\s*(?:-|–|—|to)\s*(?P<b2>{_NUM})\s*(?P<c4>{_CODES})",
    re.I,
)


def _amount(s: str) -> float:
    s = s.strip().replace(" ", "")
    mult = 1.0
    if s[-1:] in "kK":
        mult, s = 1_000.0, s[:-1]
    elif s[-1:] in "mM":
        mult, s = 1_000_000.0, s[:-1]
    if re.fullmatch(r"\d{1,3}(\.\d{3})+", s):  # 85.000 (European thousands)
        s = s.replace(".", "")
    return float(s.replace(",", "")) * mult


def _currency(token: str | None) -> str | None:
    if not token:
        return None
    return _SYMBOLS.get(token, token.upper())


def period_from(text: str | None) -> str | None:
    if not text:
        return None
    low = text.lower()
    for name, pattern in _PERIODS:
        if re.search(pattern, low):
            return name
    if "1 year" in low or "year" in low:
        return "year"
    if "month" in low:
        return "month"
    if "hour" in low:
        return "hour"
    return None


def salary_from_text(text: str) -> SalaryRange | None:
    """Find an explicit pay range like 'AED 25,000 - 30,000 per month' or '$120k–$150k'. Ranges only."""
    for m in _RANGE.finditer(text or ""):
        try:
            if m.group("a") is not None:
                lo, hi = _amount(m.group("a")), _amount(m.group("b"))
                cur = _currency(m.group("c1") or m.group("c2") or m.group("c3"))
            else:
                lo, hi = _amount(m.group("a2")), _amount(m.group("b2"))
                cur = _currency(m.group("c4"))
        except ValueError:
            continue
        if lo <= 0 or hi < lo or hi > 50 * lo:
            continue
        period = period_from(text[m.end(): m.end() + 40])
        if lo < 100 and period not in ("hour", "day"):
            continue  # "$5 - 10" is not a salary
        return SalaryRange(min=lo, max=hi, currency=cur, period=period)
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
        out[-1].salary = salary_from_text(out[-1].description)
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
        out[-1].salary = _lever_salary(j) or salary_from_text(out[-1].description)
    return out


def _lever_salary(j: dict[str, Any]) -> SalaryRange | None:
    r = j.get("salaryRange") or {}
    lo, hi = r.get("min"), r.get("max")
    if isinstance(lo, (int, float)) or isinstance(hi, (int, float)):
        return SalaryRange(min=lo, max=hi, currency=(r.get("currency") or None), period=period_from(r.get("interval")))
    note = (j.get("salaryDescriptionPlain") or "").strip()
    if note:
        return salary_from_text(note) or SalaryRange(text=note[:120])
    return None


# --- Ashby --------------------------------------------------------------------
def ashby_url(token: str) -> str:
    return f"https://api.ashbyhq.com/posting-api/job-board/{quote(token)}?includeCompensation=true"


def _ashby_salary(j: dict[str, Any]) -> SalaryRange | None:
    comp = j.get("compensation") or {}
    for c in comp.get("summaryComponents") or []:
        if (c.get("compensationType") or "").lower() == "salary" and (c.get("minValue") is not None or c.get("maxValue") is not None):
            return SalaryRange(min=c.get("minValue"), max=c.get("maxValue"),
                               currency=c.get("currencyCode"), period=period_from(c.get("interval")))
    summary = comp.get("scrapeableCompensationSalarySummary") or comp.get("compensationTierSummary")
    if summary:
        return salary_from_text(summary) or SalaryRange(text=str(summary)[:120])
    return None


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
        out[-1].salary = _ashby_salary(j) or salary_from_text(out[-1].description)
    return out


# --- Workable -----------------------------------------------------------------
def workable_url(token: str) -> str:
    return f"https://apply.workable.com/api/v1/widget/accounts/{quote(token)}?details=true"


def parse_workable(data: dict[str, Any]) -> list[RawPosting]:
    out = []
    for j in data.get("jobs", []):
        locs = [l for l in j.get("locations") or [] if not l.get("hidden")]
        first = locs[0] if locs else {"city": j.get("city"), "region": j.get("state"), "country": j.get("country")}
        loc = ", ".join(x for x in (first.get("city"), first.get("region"), first.get("country")) if x)
        mode = _mode(j.get("workplace"), loc)
        if mode == "unknown" and j.get("telecommuting"):
            mode = "remote"
        out.append(RawPosting(
            ats_job_id=str(j.get("shortcode") or j.get("code") or j.get("url")), title=(j.get("title") or "").strip(),
            location_raw=loc, department=j.get("department") or None, work_mode=mode,
            employment_type=j.get("employment_type") or None,
            description=html_to_text(j.get("full_description") or j.get("description") or ""),
            apply_url=j.get("url") or j.get("shortlink") or j.get("application_url") or "",
            posted_at=_ts(j.get("published_on") or j.get("created_at")),
            country_hint=first.get("countryCode") or first.get("country"),
        ))
        out[-1].salary = salary_from_text(out[-1].description)
    return out


# --- SmartRecruiters -----------------------------------------------------------
def smartrecruiters_list_url(token: str, offset: int = 0) -> str:
    return f"https://api.smartrecruiters.com/v1/companies/{quote(token)}/postings?limit=100&offset={offset}"


def smartrecruiters_detail_url(token: str, posting_id: str) -> str:
    return f"https://api.smartrecruiters.com/v1/companies/{quote(token)}/postings/{quote(posting_id)}"


def parse_smartrecruiters(token: str, items: list[dict[str, Any]], details: dict[str, dict[str, Any]]) -> list[RawPosting]:
    """``items`` from the list endpoint, ``details`` (posting id → detail JSON) for the ones we opened."""
    out = []
    for j in items:
        pid = str(j.get("id") or "")
        if not pid:
            continue
        loc = j.get("location") or {}
        raw_loc = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()) if x)
        mode = "remote" if loc.get("remote") else ("hybrid" if loc.get("hybrid") else _mode(raw_loc))
        d = details.get(pid) or {}
        sections = ((d.get("jobAd") or {}).get("sections") or {})
        parts = []
        for key in ("jobDescription", "qualifications", "additionalInformation", "companyDescription"):
            sec = sections.get(key) or {}
            if sec.get("text"):
                parts.append(f"{sec.get('title') or ''}\n{html_to_text(sec['text'])}".strip())
        out.append(RawPosting(
            ats_job_id=pid, title=(j.get("name") or "").strip(), location_raw=raw_loc,
            department=(j.get("department") or {}).get("label"), work_mode=mode,
            employment_type=(j.get("typeOfEmployment") or {}).get("label"),
            description="\n\n".join(parts),
            apply_url=d.get("postingUrl") or d.get("applyUrl") or f"https://jobs.smartrecruiters.com/{token}/{pid}",
            posted_at=_ts(j.get("releasedDate")), country_hint=loc.get("country"),
        ))
        out[-1].salary = salary_from_text(out[-1].description)
    return out


# --- Recruitee -----------------------------------------------------------------
def recruitee_url(token: str) -> str:
    return f"https://{quote(token)}.recruitee.com/api/offers/"


def _recruitee_ts(value: Any) -> datetime | None:
    if isinstance(value, str) and value.endswith(" UTC"):
        value = value[:-4].replace(" ", "T") + "+00:00"
    return _ts(value)


def parse_recruitee(data: dict[str, Any]) -> list[RawPosting]:
    out = []
    for j in data.get("offers", []):
        loc = j.get("location") or ", ".join(x for x in (j.get("city"), j.get("country")) if x)
        mode = "remote" if j.get("remote") else ("hybrid" if j.get("hybrid") else _mode(loc))
        desc = "\n\n".join(x for x in (html_to_text(j.get("description") or ""), html_to_text(j.get("requirements") or "")) if x)
        sal = j.get("salary") or {}
        salary = None
        if isinstance(sal, dict) and (sal.get("min") or sal.get("max")):
            try:
                salary = SalaryRange(min=float(sal["min"]) if sal.get("min") else None,
                                     max=float(sal["max"]) if sal.get("max") else None,
                                     currency=sal.get("currency"), period=period_from(sal.get("period")))
            except (TypeError, ValueError):
                salary = None
        out.append(RawPosting(
            ats_job_id=str(j.get("id") or j.get("slug")), title=(j.get("title") or "").strip(), location_raw=loc or "",
            department=j.get("department"), work_mode=mode, employment_type=j.get("employment_type_code"),
            description=desc, apply_url=j.get("careers_url") or j.get("careers_apply_url") or "",
            posted_at=_recruitee_ts(j.get("published_at") or j.get("created_at")),
            country_hint=j.get("country_code"), salary=salary,
        ))
        if out[-1].salary is None:
            out[-1].salary = salary_from_text(desc)
    return out


# --- Personio (XML feed) -------------------------------------------------------
def personio_url(token: str) -> str:
    return f"https://{quote(token)}.jobs.personio.de/xml?language=en"


def parse_personio(token: str, xml_text: str) -> list[RawPosting]:
    import xml.etree.ElementTree as ET  # expat: no external entities, guarded against entity expansion

    root = ET.fromstring(xml_text.encode("utf-8"))
    out = []
    for pos in root.iter("position"):
        def t(tag: str) -> str:
            el = pos.find(tag)
            return (el.text or "").strip() if el is not None and el.text else ""
        pid = t("id")
        if not pid:
            continue
        offices = [t("office")] + [(o.text or "").strip() for o in pos.findall("additionalOffices/office") if o.text]
        loc = " / ".join(o for o in offices if o)
        parts = []
        for jd in pos.findall("jobDescriptions/jobDescription"):
            name = (jd.findtext("name") or "").strip()
            value = html_to_text(jd.findtext("value") or "")
            if value:
                parts.append(f"{name}\n{value}".strip())
        out.append(RawPosting(
            ats_job_id=pid, title=t("name"), location_raw=loc, department=t("department") or None,
            work_mode=_mode(loc, t("name")), employment_type=t("employmentType") or t("schedule") or None,
            description="\n\n".join(parts), apply_url=f"https://{token}.jobs.personio.de/job/{pid}",
            posted_at=_ts(t("createdAt")),
        ))
        out[-1].salary = salary_from_text(out[-1].description)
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
