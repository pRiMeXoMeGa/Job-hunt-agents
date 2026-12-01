"""Deterministic pre-filter (no LLM). Finds secrets before any model sees the text.

Secrets (passwords, OTPs, card numbers, ID/passport numbers, API tokens) are
never stored as memory and are redacted from the text sent to the extractor.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

REDACTED = "[REDACTED]"

_PASSWORD = re.compile(r"(?i)\b(?:pass(?:word|wd|code)?|pwd|pin)\b\s*(?:is|:|=)\s*(\S+)")
_OTP = re.compile(
    r"(?i)\b(?:otp|one[- ]time (?:pass)?code|verification code|security code|2fa(?: code)?|auth(?:entication)? code)\b"
    r"\D{0,15}?(\d{4,8})\b"
)
_PASSPORT = re.compile(r"(?i)\bpassport\s*(?:no\.?|number|#)?\s*(?:is|:)?\s*([A-Z]{0,2}\d{6,9})\b")
_EMIRATES_ID = re.compile(r"\b784-?\d{4}-?\d{7}-?\d\b")
_API_TOKEN = re.compile(
    r"\b(sk-[A-Za-z0-9_\-]{20,}|AKIA[0-9A-Z]{16}|\d{8,10}:[A-Za-z0-9_\-]{35}|ghp_[A-Za-z0-9]{30,})\b"
)
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")

_SMALLTALK = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|k|thanks?|thank you|thx|ty|cool|great|nice|lol|haha+|hi|hello|hey|yes|no|sure|"
    r"👍|🙏|😊|🙂|👌|✅)[\s!.,]*)+$",
    re.I,
)

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"\+?\d[\d\s\-()]{7,}\d")
URL = re.compile(r"https?://\S+|(?:www\.)?linkedin\.com/\S+", re.I)


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


@dataclass
class PrefilterResult:
    text: str  # redacted text, safe to send to an LLM
    secret_kinds: list[str] = field(default_factory=list)
    is_smalltalk: bool = False

    @property
    def has_secret(self) -> bool:
        return bool(self.secret_kinds)


def prefilter(text: str) -> PrefilterResult:
    kinds: list[str] = []
    out = text

    def _sub_group(pattern: re.Pattern[str], kind: str, s: str) -> str:
        def repl(m: re.Match[str]) -> str:
            kinds.append(kind)
            start, end = m.span(1)
            return m.group(0)[: start - m.start()] + REDACTED + m.group(0)[end - m.start():]
        return pattern.sub(repl, s)

    out = _sub_group(_PASSWORD, "password", out)
    out = _sub_group(_OTP, "otp", out)
    out = _sub_group(_PASSPORT, "passport_number", out)

    def _whole(pattern: re.Pattern[str], kind: str, s: str) -> str:
        def repl(m: re.Match[str]) -> str:
            kinds.append(kind)
            return REDACTED
        return pattern.sub(repl, s)

    out = _whole(_EMIRATES_ID, "national_id", out)
    out = _whole(_API_TOKEN, "api_token", out)

    def card_repl(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        raw = m.group(0).strip()
        looks_like_card = digits[0] in "3456" and not raw.startswith(("+", "00"))
        if looks_like_card and 13 <= len(digits) <= 19 and _luhn_ok(digits):
            kinds.append("card_number")
            return REDACTED
        return m.group(0)

    out = _CARD.sub(card_repl, out)
    return PrefilterResult(text=out, secret_kinds=sorted(set(kinds)), is_smalltalk=bool(_SMALLTALK.match(text)))
