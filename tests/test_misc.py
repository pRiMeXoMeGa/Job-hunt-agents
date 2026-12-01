import asyncio

import pytest

from app.channels.telegram import chunk, to_telegram_html
from app.config import Settings
from app.db.crypto import FieldCipher
from app.llm.gateway import LLMError, load_task_config, parse_json_reply
from app.orchestrator.companies import looks_like_careers_url, parse_company_lines
from app.runtime.scheduler import PeriodicJob, Scheduler


def test_parse_json_reply_variants():
    assert parse_json_reply('{"a": 1}') == {"a": 1}
    assert parse_json_reply('```json\n{"a": 2}\n```') == {"a": 2}
    assert parse_json_reply('Sure! Here you go: {"a": 3} hope it helps') == {"a": 3}
    with pytest.raises(LLMError):
        parse_json_reply("no json here")
    with pytest.raises(LLMError):
        parse_json_reply("[1, 2]")


def test_llm_task_config_loads():
    default, tasks = load_task_config()
    assert {"memory_extraction", "resume_parsing", "job_matching"} <= set(tasks)
    assert all("/" in t.model for t in tasks.values())  # provider/model strings


def test_cipher_roundtrip_and_tamper_detection():
    key = FieldCipher.generate_key()
    c = FieldCipher(key)
    token = c.encrypt({"amount": 30000, "currency": "AED"})
    assert "30000" not in token and c.decrypt(token) == {"amount": 30000, "currency": "AED"}
    assert c.decrypt("plain") == "plain"
    with pytest.raises(Exception):
        FieldCipher(FieldCipher.generate_key()).decrypt(token)  # wrong key fails loudly
    with pytest.raises(ValueError):
        FieldCipher("c2hvcnQ=")


def test_company_line_parsing():
    lines = parse_company_lines(
        "Careem - https://careers.careem.com\n"
        "https://jobs.lever.co/beta\n"
        "Stripe: stripe.com/jobs\n"
        "• Gamma | https://jobs.ashbyhq.com/gamma\n"
        "random text without links\n"
        "https://jobs.lever.co/beta"  # duplicate
    )
    assert [(l.name, l.url) for l in lines] == [
        ("Careem", "https://careers.careem.com"),
        ("Beta", "https://jobs.lever.co/beta"),
        ("Stripe", "https://stripe.com/jobs"),
        ("Gamma", "https://jobs.ashbyhq.com/gamma"),
    ]
    assert looks_like_careers_url("https://careers.careem.com")
    assert looks_like_careers_url("https://boards.greenhouse.io/acme")
    assert not looks_like_careers_url("https://linkedin.com/in/me")
    assert not looks_like_careers_url("https://myportfolio.dev")


def test_telegram_formatting():
    assert to_telegram_html("*Senior <Data> Engineer* & co") == "<b>Senior &lt;Data&gt; Engineer</b> &amp; co"
    assert to_telegram_html("2 * 3 = 6") == "2 * 3 = 6"
    parts = chunk("line\n" * 2000, size=100)
    assert all(len(p) <= 100 for p in parts) and "".join(parts).count("line") == 2000
    assert chunk("x" * 250, size=100) == ["x" * 100, "x" * 100, "x" * 50]


def test_settings_validation(monkeypatch):
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USER_IDS", "MONGODB_URI", "MEMORY_ENCRYPTION_KEY"):
        monkeypatch.delenv(k, raising=False)
    s = Settings.from_env(dotenv=None)
    assert len(s.validate_for_run()) == 4
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "1, 2")
    assert Settings.from_env(dotenv=None).telegram_allowed_user_ids == ["1", "2"]


async def test_scheduler_runs_and_survives_errors():
    runs = []

    async def ok():
        runs.append("ok")

    async def boom():
        runs.append("boom")
        raise RuntimeError("x")

    sched = Scheduler([PeriodicJob("ok", 0.01, ok, initial_delay=0), PeriodicJob("boom", 0.01, boom, initial_delay=0)])
    sched.start()
    await asyncio.sleep(0.08)
    await sched.stop()
    assert runs.count("ok") >= 2 and runs.count("boom") >= 2


def test_llm_model_override_and_key_checks():
    from app.llm.gateway import apply_overrides, has_key_for, missing_keys

    default, tasks = load_task_config()
    env = {"GEMINI_API_KEY": "x", "LLM_MODEL": "gemini/gemini-flash-latest"}
    d2, t2 = apply_overrides(default, tasks, env)
    assert d2.model == "gemini/gemini-flash-latest"
    assert all(t.model == "gemini/gemini-flash-latest" and t.fallback is None for t in t2.values())
    assert missing_keys(d2, t2, env) == []
    # without the override, Anthropic/OpenAI tasks are flagged when only Gemini is set
    assert missing_keys(default, tasks, {"GEMINI_API_KEY": "x"})
    assert has_key_for("gemini/x", {"GOOGLE_API_KEY": "y"})
    assert not has_key_for("openai/gpt-4o-mini", {})
    assert has_key_for("ollama/llama3", {})  # unknown provider: assume OK
