"""Runtime settings, read from environment variables (and a local .env file).

The same container image runs on your computer and in the cloud; only these
values change between environments.
"""
from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines). Real env vars take precedence."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _csv(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


class Settings(BaseModel):
    # Telegram
    telegram_bot_token: str = ""
    telegram_mode: str = "polling"  # polling | webhook
    telegram_webhook_url: str = ""
    telegram_webhook_secret: str = ""
    telegram_allowed_user_ids: list[str] = Field(default_factory=list)

    # Storage
    mongodb_uri: str = ""
    mongodb_db: str = "jobhunt"
    memory_encryption_key: str = ""  # base64, 32 bytes

    # Behaviour (decided 1 Dec 2026)
    timezone: str = "Asia/Dubai"
    quiet_hours_start: int = 22
    quiet_hours_end: int = 8
    rescan_hours: int = 24
    max_job_age_days: int = 3
    match_show_threshold: int = 65
    show_stretch_matches: bool = False
    digest_max_items: int = 8

    # Custom careers sites (Phase 3)
    browser_enabled: bool = True       # background browser for pages that need JavaScript
    custom_site_max_new_jobs: int = 15  # job pages read per company per scan (the rest wait for the next scan)

    # LLM
    llm_config_path: str = ""  # optional override of app/llm/config.yaml
    llm_monthly_budget_usd: float = 30.0
    show_run_cost: bool = True

    @classmethod
    def from_env(cls, dotenv: Path | None = Path(".env")) -> "Settings":
        if dotenv is not None:
            _load_dotenv(dotenv)
        env = os.environ
        return cls(
            telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_mode=env.get("TELEGRAM_MODE", "polling"),
            telegram_webhook_url=env.get("TELEGRAM_WEBHOOK_URL", ""),
            telegram_webhook_secret=env.get("TELEGRAM_WEBHOOK_SECRET", ""),
            telegram_allowed_user_ids=_csv(env.get("TELEGRAM_ALLOWED_USER_IDS")),
            mongodb_uri=env.get("MONGODB_URI", ""),
            mongodb_db=env.get("MONGODB_DB", "jobhunt"),
            memory_encryption_key=env.get("MEMORY_ENCRYPTION_KEY", ""),
            timezone=env.get("TIMEZONE", "Asia/Dubai"),
            quiet_hours_start=int(env.get("QUIET_HOURS_START", 22)),
            quiet_hours_end=int(env.get("QUIET_HOURS_END", 8)),
            rescan_hours=int(env.get("RESCAN_HOURS", 24)),
            max_job_age_days=int(env.get("MAX_JOB_AGE_DAYS", 3)),
            match_show_threshold=int(env.get("MATCH_SHOW_THRESHOLD", 65)),
            show_stretch_matches=env.get("SHOW_STRETCH_MATCHES", "false").lower() == "true",
            digest_max_items=int(env.get("DIGEST_MAX_ITEMS", 8)),
            llm_config_path=env.get("LLM_CONFIG_PATH", ""),
            llm_monthly_budget_usd=float(env.get("LLM_MONTHLY_BUDGET_USD", 30)),
            show_run_cost=env.get("SHOW_RUN_COST", "true").lower() != "false",
            browser_enabled=env.get("BROWSER_ENABLED", "true").lower() != "false",
            custom_site_max_new_jobs=int(env.get("CUSTOM_SITE_MAX_NEW_JOBS", 15)),
        )

    def validate_for_run(self) -> list[str]:
        problems = []
        if not self.telegram_bot_token:
            problems.append("TELEGRAM_BOT_TOKEN is missing (get one from @BotFather).")
        if not self.telegram_allowed_user_ids:
            problems.append("TELEGRAM_ALLOWED_USER_IDS is missing (your numeric Telegram user id).")
        if not self.mongodb_uri:
            problems.append("MONGODB_URI is missing (MongoDB Atlas connection string).")
        if not self.memory_encryption_key:
            problems.append("MEMORY_ENCRYPTION_KEY is missing (run: python -m app.tools.genkey).")
        if self.telegram_mode == "webhook" and not self.telegram_webhook_url:
            problems.append("TELEGRAM_MODE=webhook needs TELEGRAM_WEBHOOK_URL.")
        return problems
