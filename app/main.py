"""Entry point: wires everything together and runs the Telegram bot + scheduler.

    python -m app.main            # run the bot
    python -m app.main --check    # verify configuration and database connection, then exit
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path

from app.agents.concierge import Concierge
from app.agents.discovery.agent import DiscoveryAgent
from app.agents.discovery.browser import PlaywrightBrowser, browser_available
from app.agents.discovery.custom import CustomSiteReader
from app.agents.discovery.http import UrllibHttp
from app.agents.matching.agent import MatchingAgent, MatchSettings
from app.agents.profile_agent import ProfileAgent
from app.channels.telegram import TelegramChannel
from app.config import Settings
from app.db.crypto import FieldCipher
from app.db.mongo import MongoStore
from app.llm.gateway import LiteLLMGateway, apply_overrides, load_task_config, missing_keys
from app.memory.manager import MemoryManager
from app.orchestrator.orchestrator import Orchestrator
from app.runtime.scheduler import PeriodicJob, Scheduler

log = logging.getLogger("jobhunt")


def build(settings: Settings, sender) -> tuple[MongoStore, Orchestrator, Concierge]:
    store = MongoStore(settings.mongodb_uri, settings.mongodb_db, FieldCipher(settings.memory_encryption_key))
    llm = LiteLLMGateway(store, settings.llm_monthly_budget_usd, Path(settings.llm_config_path) if settings.llm_config_path else None)
    memory = MemoryManager(store, llm)
    http = UrllibHttp()
    concierge = Concierge(store, sender, tz=settings.timezone, quiet_start=settings.quiet_hours_start,
                          quiet_end=settings.quiet_hours_end, digest_max=settings.digest_max_items)
    orchestrator = Orchestrator(
        store, memory, concierge,
        ProfileAgent(store, llm, memory),
        DiscoveryAgent(store, http, CustomSiteReader(
            http, llm, PlaywrightBrowser() if settings.browser_enabled and browser_available() else None,
            max_new_jobs=settings.custom_site_max_new_jobs)),
        MatchingAgent(store, llm, memory, MatchSettings(settings.match_show_threshold, settings.show_stretch_matches)),
        rescan_hours=settings.rescan_hours,
        max_job_age_days=settings.max_job_age_days,
        monthly_budget_usd=settings.llm_monthly_budget_usd,
        show_run_cost=settings.show_run_cost,
    )
    return store, orchestrator, concierge


async def amain(check_only: bool = False) -> int:
    settings = Settings.from_env()
    problems = settings.validate_for_run()
    llm_default, llm_tasks = apply_overrides(*load_task_config(Path(settings.llm_config_path) if settings.llm_config_path else None))
    problems += missing_keys(llm_default, llm_tasks)
    if problems:
        print("Configuration problems:\n- " + "\n- ".join(problems), file=sys.stderr)
        return 2

    channel = TelegramChannel(settings.telegram_bot_token, settings.telegram_allowed_user_ids)
    store, orchestrator, concierge = build(settings, channel)
    await store.ping()
    await store.init_indexes()
    if check_only:
        print(f"✅ Configuration OK and MongoDB reachable. AI model: {llm_default.model}")
        if not settings.browser_enabled:
            print("ℹ️ Background browser is off (BROWSER_ENABLED=false): JavaScript-only careers sites can't be read.")
        elif not browser_available():
            print("⚠️ Background browser not installed: run `pip install '.[browser]' && playwright install chromium`"
                  " (the Docker image already includes it).")
        else:
            print("✅ Background browser available for custom careers sites.")
        return 0

    channel.register(orchestrator)
    scheduler = Scheduler([
        PeriodicJob("rescan", 15 * 60, orchestrator.due_scans, initial_delay=30),
        PeriodicJob("outbox", 5 * 60, concierge.flush_outbox, initial_delay=10),
    ])
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    async with channel.app:
        await channel.app.start()
        if settings.telegram_mode == "webhook":
            await channel.app.updater.start_webhook(
                listen="0.0.0.0", port=8080, url_path="telegram",
                webhook_url=settings.telegram_webhook_url, secret_token=settings.telegram_webhook_secret or None,
            )
        else:
            await channel.app.updater.start_polling()
        scheduler.start()
        log.info("Bot running in %s mode. Press Ctrl+C to stop.", settings.telegram_mode)
        try:
            await stop.wait()
        finally:
            await scheduler.stop()
            await channel.app.updater.stop()
            await channel.app.stop()
    return 0


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # don't log Telegram URLs (they contain the token)
    sys.exit(asyncio.run(amain(check_only="--check" in sys.argv)))


if __name__ == "__main__":
    run()
