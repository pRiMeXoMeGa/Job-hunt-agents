"""Shared test helpers: wiring a full system with fakes."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.agents.concierge import Concierge
from app.agents.discovery.agent import DiscoveryAgent
from app.agents.discovery.http import FakeHttp
from app.agents.matching.agent import MatchingAgent
from app.agents.profile_agent import ProfileAgent
from app.channels.base import RecordingSender
from app.db.memory_store import InMemoryStore
from app.llm.gateway import FakeLLM
from app.memory.manager import MemoryManager
from app.orchestrator.orchestrator import Orchestrator


def latest_message(user_prompt: str) -> str:
    m = re.search(r"Latest user message:\n<<<\n(.*)\n>>>", user_prompt, re.S)
    return m.group(1) if m else ""


class RuleExtractor:
    """Fake memory extractor: first rule whose phrase is in the message wins."""

    def __init__(self) -> None:
        self.rules: list[tuple[str, list[dict[str, Any]]]] = []
        self.seen_messages: list[str] = []

    def when(self, phrase: str, *candidates: dict[str, Any]) -> "RuleExtractor":
        self.rules.append((phrase.lower(), list(candidates)))
        return self

    def __call__(self, system: str, user: str) -> dict[str, Any]:
        msg = latest_message(user)
        self.seen_messages.append(msg)
        for phrase, cands in self.rules:
            if phrase in msg.lower():
                return {"candidates": cands}
        return {"candidates": []}


def cand(key: str | None, value: Any, statement: str = "", **extra: Any) -> dict[str, Any]:
    d = {"statement": statement or f"{key} = {value}", "proposed_key": key, "value": value}
    d.update(extra)
    return d


@dataclass
class System:
    store: InMemoryStore
    llm: FakeLLM
    memory: MemoryManager
    sender: RecordingSender
    concierge: Concierge
    http: FakeHttp
    orchestrator: Orchestrator
    extractor: RuleExtractor


def build_system(http_routes: dict[str, Any] | None = None, *, quiet_start: int = 0, quiet_end: int = 0,
                 max_job_age_days: int = 3650) -> System:
    store = InMemoryStore()
    extractor = RuleExtractor()
    llm = FakeLLM({"memory_extraction": extractor})
    memory = MemoryManager(store, llm)
    sender = RecordingSender()
    concierge = Concierge(store, sender, tz="Asia/Dubai", quiet_start=quiet_start, quiet_end=quiet_end)
    http = FakeHttp(http_routes or {})
    orch = Orchestrator(
        store, memory, concierge,
        ProfileAgent(store, llm, memory),
        DiscoveryAgent(store, http),
        MatchingAgent(store, llm, memory),
        max_job_age_days=max_job_age_days,
    )
    return System(store, llm, memory, sender, concierge, http, orch, extractor)
