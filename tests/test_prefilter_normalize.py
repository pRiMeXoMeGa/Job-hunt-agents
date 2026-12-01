import pytest

from app.memory.normalize import normalize, to_days, to_money
from app.memory.prefilter import REDACTED, prefilter
from app.memory.registry import Registry

REG = Registry.load()


@pytest.mark.parametrize("text,kind", [
    ("my workday password is Xyz123!", "password"),
    ("pwd: hunter2", "password"),
    ("the OTP is 482913", "otp"),
    ("verification code: 1234", "otp"),
    ("passport number A1234567", "passport_number"),
    ("emirates id 784-1990-1234567-1", "national_id"),
    ("card 4111 1111 1111 1111", "card_number"),
    ("token sk-abcdefghijklmnopqrstuvwxyz123456", "api_token"),
])
def test_secrets_detected_and_redacted(text, kind):
    r = prefilter(text)
    assert kind in r.secret_kinds
    assert REDACTED in r.text


@pytest.mark.parametrize("text", [
    "I passed my AWS certification",
    "my phone is +971 50 123 4567",
    "call me on 00971501234567",
    "I have 7 years of experience and expect 25,000 AED per month",
    "the pin of the map",
])
def test_no_false_secrets(text):
    assert prefilter(text).secret_kinds == []


def test_smalltalk():
    assert prefilter("thanks!").is_smalltalk
    assert prefilter("ok 👍").is_smalltalk
    assert not prefilter("ok, my notice is 30 days").is_smalltalk


@pytest.mark.parametrize("value,days", [
    ("1 month", 30), ("2 months", 60), ("two weeks", 14), ("immediately", 0), ("45", 45), (30, 30), ("3 weeks", 21),
])
def test_to_days(value, days):
    assert to_days(value) == days


def test_money_parsing():
    assert to_money("25k AED per month") == {"amount": 25000.0, "currency": "AED", "period": "month"}
    assert to_money("$120,000 a year") == {"amount": 120000.0, "currency": "USD", "period": "year"}
    assert to_money({"amount": 30000, "currency": "aed", "period": "month"})["currency"] == "AED"
    with pytest.raises(ValueError, match="currency"):
        to_money("25000 per month")
    with pytest.raises(ValueError, match="per month or per year"):
        to_money("25000 AED")


def test_normalize_by_registry_type():
    assert normalize(REG.get("contact.email"), " Aisha@Example.com ") == "aisha@example.com"
    assert normalize(REG.get("contact.phone"), "00971 50 123 4567") == "+971501234567"
    assert normalize(REG.get("links.linkedin"), "linkedin.com/in/x") == "https://linkedin.com/in/x"
    assert normalize(REG.get("location.current_country"), "United Arab Emirates") == "AE"
    assert normalize(REG.get("prefs.work_mode"), "hybrid, on-site and Remote") == ["hybrid", "onsite", "remote"]
    assert normalize(REG.get("work_auth.status"), "resident visa") == "resident_visa"
    assert normalize(REG.get("experience.total_years"), "7 years") == 7.0
    with pytest.raises(ValueError):
        normalize(REG.get("experience.total_years"), "lots")
    with pytest.raises(ValueError):
        normalize(REG.get("contact.email"), "not-an-email")
    with pytest.raises(ValueError):
        normalize(REG.get("prefs.work_mode"), "anywhere")


def test_registry_is_consistent():
    required = {s.key for s in REG.required()}
    assert {"contact.email", "comp.expected_salary", "availability.notice_period_days", "work_auth.status"} <= required
    for spec in REG.required():
        assert spec.question, f"{spec.key} needs an onboarding question"
    for spec in REG.specs.values():
        if spec.key.startswith("eeo."):
            assert spec.sensitivity.value == "S3"
