"""Stage 1 and 2 of matching: deterministic hard filters and a cheap overlap pre-check."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.memory.manager import Preferences
from app.memory.normalize import COUNTRIES
from app.models.jobs import JobPosting

_LEVELS = [
    ("intern", r"\bintern(ship)?\b|\btrainee\b"),
    ("junior", r"\bjunior\b|\bjr\.?\b|\bgraduate\b|\bentry[- ]level\b|\bassociate\b"),
    ("executive", r"\bchief\b|\bc[etfo]o\b|\bpresident\b"),
    ("director", r"\bdirector\b|\bvp\b|\bvice president\b"),
    ("manager", r"\bmanager\b|\bhead of\b"),
    ("principal", r"\bprincipal\b|\bdistinguished\b"),
    ("lead", r"\blead\b|\bstaff\b"),
    ("senior", r"\bsenior\b|\bsr\.?\b"),
]

_NO_SPONSOR = re.compile(
    r"(no|not able to|unable to|cannot|can't|do not|don't|will not)\s+(provide\s+|offer\s+)?(visa\s+)?sponsor"
    r"|must\s+(already\s+)?(have|hold)\s+(the\s+)?(right|authori[sz]ation)\s+to\s+work"
    r"|must\s+be\s+(a\s+)?(citizen|national)",
    re.I,
)


def seniority_of(title: str) -> str:
    t = title.lower()
    for level, pattern in _LEVELS:
        if re.search(pattern, t):
            return level
    return "mid"


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9+#.]+", text.lower()))


def _contains_word(text: str, phrase: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase.lower())}(?![a-z0-9])", text.lower()) is not None


def _target_matches(target: str, job: JobPosting) -> bool:
    t = target.strip().lower()
    code = COUNTRIES.get(t) if len(t) > 2 else (t.upper() if len(t) == 2 else None)
    if code and len(t) > 2 and t in ("dubai", "abu dhabi"):
        code = None  # city names in COUNTRIES map to their country; compare as a city
    if code and job.location.country == code:
        return True
    if job.location.city and job.location.city.lower() == t:
        return True
    return _contains_word(job.location.raw, t)


@dataclass
class FilterResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)  # why it failed
    notes: list[str] = field(default_factory=list)  # passed, but worth mentioning


def hard_filter(job: JobPosting, prefs: Preferences) -> FilterResult:
    fails: list[str] = []
    notes: list[str] = []

    for c in prefs.excluded_companies:
        if c and c.lower() in job.company_name.lower():
            fails.append(f"You excluded {c}")
    for kw in prefs.excluded_keywords:
        if kw and _contains_word(job.title, kw):
            fails.append(f"Title contains excluded word \"{kw}\"")
    for loc in prefs.excluded_locations:
        if loc and _target_matches(loc, job):
            fails.append(f"Location {job.location.raw} is excluded")

    accepts_remote = "remote" in prefs.work_mode or any(t.strip().lower() == "remote" for t in prefs.target_locations)
    place_targets = [t for t in prefs.target_locations if t.strip().lower() != "remote"]
    if job.work_mode == "remote":
        if prefs.work_mode and not accepts_remote:
            fails.append("Remote role, but you didn't list remote as OK")
    elif not job.location.raw:
        notes.append("Location not stated")
    elif place_targets and not any(_target_matches(t, job) for t in place_targets):
        if prefs.open_to_relocation:
            notes.append(f"Would need relocation to {job.location.raw}")
        else:
            fails.append(f"{job.location.raw} isn't in your target locations")
    if job.work_mode in ("onsite", "hybrid") and prefs.work_mode and job.work_mode not in prefs.work_mode:
        fails.append(f"{job.work_mode.capitalize()} role, but you prefer {', '.join(prefs.work_mode)}")

    if prefs.seniority:
        level = seniority_of(job.title)
        if level not in prefs.seniority:
            fails.append(f"Seniority looks like {level}")

    if job.location.country:
        status = prefs.work_auth.get(job.location.country)
        if status in ("needs_sponsorship", "not_authorized") and _NO_SPONSOR.search(job.description):
            fails.append(f"Says no visa sponsorship, and you'd need it for {job.location.country}")

    return FilterResult(passed=not fails, reasons=fails, notes=notes)


def overlap_signal(job: JobPosting, target_titles: list[str], skills: list[str]) -> tuple[float, int]:
    """(best title-word overlap 0..1, number of profile skills mentioned in the posting)."""
    title_words = _words(job.title)
    best = 0.0
    for t in target_titles:
        tw = _words(t)
        if tw and title_words:
            best = max(best, len(tw & title_words) / len(tw | title_words))
    text = f"{job.title}\n{job.description}"
    hits = sum(1 for s in skills if s and _contains_word(text, s))
    return best, hits


def clearly_unrelated(job: JobPosting, target_titles: list[str], skills: list[str]) -> bool:
    """Skip the LLM for postings with no title overlap and almost no skill overlap."""
    if not target_titles and not skills:
        return False
    title_sim, skill_hits = overlap_signal(job, target_titles, skills)
    return title_sim == 0.0 and skill_hits < 2


_GENERIC_TITLE_WORDS = {"senior", "sr", "junior", "jr", "staff", "principal", "lead", "head", "of", "and", "the",
                        "i", "ii", "iii", "iv", "&", "-", "/", "intern", "associate", "remote", "hybrid"}


def title_relevant(title: str, target_titles: list[str], skills: list[str]) -> bool:
    """Loose check on a job title alone, used to decide whether a custom-site job page is worth opening."""
    if not target_titles and not skills:
        return True
    words = _words(title) - _GENERIC_TITLE_WORDS
    for t in target_titles:
        if words & (_words(t) - _GENERIC_TITLE_WORDS):
            return True
    return any(s and _contains_word(title, s) for s in skills)
