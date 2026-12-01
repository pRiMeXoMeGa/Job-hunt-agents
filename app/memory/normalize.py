"""Value normalization and validation per registry value_type.

The LLM proposes values; this module decides whether they are well-formed and
turns them into canonical shapes (ISO country codes, currency codes, days...).
Raises ``ValueError`` with a human-readable reason when a value can't be used.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from .registry import KeySpec

COUNTRIES = {
    "ae": "AE", "uae": "AE", "united arab emirates": "AE", "emirates": "AE", "dubai": "AE", "abu dhabi": "AE",
    "sa": "SA", "ksa": "SA", "saudi": "SA", "saudi arabia": "SA",
    "qa": "QA", "qatar": "QA", "om": "OM", "oman": "OM", "bh": "BH", "bahrain": "BH", "kw": "KW", "kuwait": "KW",
    "in": "IN", "india": "IN", "pk": "PK", "pakistan": "PK", "eg": "EG", "egypt": "EG", "jo": "JO", "jordan": "JO",
    "lb": "LB", "lebanon": "LB", "gb": "GB", "uk": "GB", "united kingdom": "GB", "england": "GB",
    "us": "US", "usa": "US", "united states": "US", "america": "US", "ca": "CA", "canada": "CA",
    "de": "DE", "germany": "DE", "nl": "NL", "netherlands": "NL", "ie": "IE", "ireland": "IE",
    "fr": "FR", "france": "FR", "es": "ES", "spain": "ES", "sg": "SG", "singapore": "SG",
    "au": "AU", "australia": "AU", "ph": "PH", "philippines": "PH", "lk": "LK", "sri lanka": "LK",
    "bd": "BD", "bangladesh": "BD", "np": "NP", "nepal": "NP", "tr": "TR", "turkey": "TR", "türkiye": "TR",
}

CURRENCIES = {
    "aed": "AED", "dirham": "AED", "dirhams": "AED", "dhs": "AED", "dh": "AED",
    "sar": "SAR", "riyal": "SAR", "riyals": "SAR", "qar": "QAR", "omr": "OMR", "bhd": "BHD", "kwd": "KWD",
    "usd": "USD", "$": "USD", "dollar": "USD", "dollars": "USD",
    "eur": "EUR", "€": "EUR", "euro": "EUR", "euros": "EUR",
    "gbp": "GBP", "£": "GBP", "pound": "GBP", "pounds": "GBP",
    "inr": "INR", "₹": "INR", "rupee": "INR", "rupees": "INR", "lpa": "INR",
    "pkr": "PKR", "egp": "EGP", "cad": "CAD", "aud": "AUD", "sgd": "SGD",
}


def to_country(value: Any) -> str:
    v = str(value).strip().lower()
    if v in COUNTRIES:
        return COUNTRIES[v]
    if len(v) == 2 and v.isalpha():
        return v.upper()
    raise ValueError(f"Unknown country: {value!r}")


_NUM = re.compile(r"(\d+(?:[.,]\d+)?)\s*(k|m|lakh|lakhs|lpa)?", re.I)


def _parse_amount(text: str) -> float:
    m = _NUM.search(text.replace(",", ""))
    if not m:
        raise ValueError("no amount found")
    amount = float(m.group(1))
    mult = (m.group(2) or "").lower()
    if mult == "k":
        amount *= 1_000
    elif mult == "m":
        amount *= 1_000_000
    elif mult in ("lakh", "lakhs", "lpa"):
        amount *= 100_000
    return amount


def to_money(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        amount = value.get("amount")
        currency = value.get("currency")
        period = value.get("period")
        if isinstance(amount, str):
            amount = _parse_amount(amount)
    else:
        text = str(value)
        amount = _parse_amount(text)
        currency = next((c for k, c in CURRENCIES.items() if re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", text.lower())), None)
        low = text.lower()
        period = (
            "year" if re.search(r"\b(year|yearly|annual|annually|per annum|pa|lpa|p\.a\.)\b", low)
            else "month" if re.search(r"\b(month|monthly|pm|p\.m\.|/mo)\b", low)
            else None
        )
    if amount is None or float(amount) <= 0:
        raise ValueError("salary amount is missing")
    if not currency:
        raise ValueError("currency is missing (e.g. AED, USD)")
    currency = CURRENCIES.get(str(currency).lower(), str(currency).upper())
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError(f"unknown currency {currency!r}")
    if period not in ("month", "year"):
        raise ValueError("say whether it's per month or per year")
    return {"amount": round(float(amount), 2), "currency": currency, "period": period}


_DURATION = re.compile(r"(\d+(?:\.\d+)?)\s*(day|days|d|week|weeks|wk|month|months|mo)\b", re.I)


def to_days(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("expected a duration")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower()
    if text.isdigit():
        return int(text)
    if any(w in text for w in ("immediate", "right away", "asap", "now", "no notice")):
        return 0
    m = _DURATION.search(text)
    if m:
        n = float(m.group(1))
        unit = m.group(2)
        if unit.startswith("w"):
            return int(n * 7)
        if unit.startswith("mo") or unit.startswith("month"):
            return int(n * 30)
        return int(n)
    words = {"one": 1, "a": 1, "an": 1, "two": 2, "three": 3, "four": 4, "six": 6}
    m = re.search(r"\b(one|a|an|two|three|four|six)\s+(week|weeks|month|months)\b", text)
    if m:
        n = words[m.group(1)]
        return n * (7 if m.group(2).startswith("week") else 30)
    raise ValueError(f"couldn't understand duration {value!r}")


def _to_list(value: Any) -> list[str]:
    if isinstance(value, str):
        items = re.split(r",|;|\n|\band\b", value)
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        raise ValueError("expected a list")
    out: list[str] = []
    for item in items:
        s = str(item).strip()
        if s and s.lower() not in (x.lower() for x in out):
            out.append(s)
    if not out:
        raise ValueError("empty list")
    return out


def normalize(spec: KeySpec, value: Any) -> Any:
    vt = spec.value_type
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError("no value given")
    if vt == "str":
        return str(value).strip()
    if vt == "int":
        if spec.key.endswith("_days"):
            return to_days(value)
        return int(float(str(value).strip()))
    if vt == "float":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        m = re.search(r"\d+(?:\.\d+)?", str(value))
        if not m:
            raise ValueError(f"expected a number, got {value!r}")
        return float(m.group(0))
    if vt == "bool":
        if isinstance(value, bool):
            return value
        v = str(value).strip().lower()
        if v in ("yes", "y", "true", "1", "sure", "open"):
            return True
        if v in ("no", "n", "false", "0", "not open"):
            return False
        raise ValueError(f"expected yes/no, got {value!r}")
    if vt == "email":
        v = str(value).strip()
        if not re.fullmatch(r"[\w.+-]+@[\w-]+\.[\w.-]+", v):
            raise ValueError(f"not an email address: {v!r}")
        return v.lower()
    if vt == "phone":
        v = re.sub(r"[^\d+]", "", str(value))
        if len(re.sub(r"\D", "", v)) < 8:
            raise ValueError("phone number looks too short")
        if v.startswith("00"):
            v = "+" + v[2:]
        return v
    if vt == "url":
        v = str(value).strip()
        if not re.match(r"https?://", v):
            v = "https://" + v.lstrip("/")
        if "." not in v:
            raise ValueError(f"not a URL: {value!r}")
        return v
    if vt == "country":
        return to_country(value)
    if vt == "money":
        return to_money(value)
    if vt == "date":
        return date.fromisoformat(str(value).strip()[:10]).isoformat()
    if vt == "enum":
        v = str(value).strip().lower().replace(" ", "_")
        if v not in spec.enum:
            raise ValueError(f"expected one of {list(spec.enum)}, got {value!r}")
        return v
    if vt == "list_str":
        return _to_list(value)
    if vt == "list_enum":
        items = [i.lower().replace(" ", "_").replace("on-site", "onsite").replace("on_site", "onsite") for i in _to_list(value)]
        bad = [i for i in items if i not in spec.enum]
        if bad:
            raise ValueError(f"unknown option(s) {bad}; expected {list(spec.enum)}")
        return items
    if vt == "json":
        return value
    raise ValueError(f"unsupported value_type {vt}")
