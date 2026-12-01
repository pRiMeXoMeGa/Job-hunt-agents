"""LLM gateway: one interface for every model provider.

Every call names a *task* (e.g. ``memory_extraction``); config.yaml decides
which provider/model serves it, with an optional fallback. All agents ask for
JSON and get a parsed ``dict`` back.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

import yaml

from app.models.common import utcnow

log = logging.getLogger(__name__)

DEFAULT_CONFIG = Path(__file__).with_name("config.yaml")


class LLMError(RuntimeError):
    pass


class BudgetExceeded(LLMError):
    pass


class LLM(Protocol):
    async def json(self, task: str, system: str, user: str) -> dict[str, Any]: ...


def parse_json_reply(text: str) -> dict[str, Any]:
    """Parse a model reply that should be JSON, tolerating code fences or chatter."""
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise LLMError(f"Model did not return JSON: {text[:200]!r}")
        value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise LLMError("Model returned JSON that is not an object")
    return value


@dataclass
class TaskConfig:
    model: str
    fallback: str | None = None
    temperature: float = 0.0


def load_task_config(path: Path | None = None) -> tuple[TaskConfig, dict[str, TaskConfig]]:
    data = yaml.safe_load((path or DEFAULT_CONFIG).read_text())
    default = TaskConfig(**data.get("default", {}))
    tasks = {
        name: TaskConfig(
            model=cfg.get("model", default.model),
            fallback=cfg.get("fallback"),
            temperature=cfg.get("temperature", default.temperature),
        )
        for name, cfg in (data.get("tasks") or {}).items()
    }
    return default, tasks


JSON_INSTRUCTION = "\n\nRespond with a single JSON object only. No prose, no code fences."


class LiteLLMGateway:
    """Production gateway built on LiteLLM (imported lazily)."""

    def __init__(self, store, monthly_budget_usd: float, config_path: Path | None = None) -> None:
        self.store = store
        self.monthly_budget_usd = monthly_budget_usd
        self.default, self.tasks = load_task_config(config_path)

    def _cfg(self, task: str) -> TaskConfig:
        return self.tasks.get(task, self.default)

    async def _check_budget(self) -> None:
        now = utcnow()
        month_start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
        spent = await self.store.llm_spend_since(month_start)
        if spent >= self.monthly_budget_usd:
            raise BudgetExceeded(f"Monthly LLM budget of ${self.monthly_budget_usd:.2f} reached (${spent:.2f}).")

    async def json(self, task: str, system: str, user: str) -> dict[str, Any]:
        import litellm  # lazy: keeps tests free of the dependency

        await self._check_budget()
        cfg = self._cfg(task)
        messages = [{"role": "system", "content": system + JSON_INSTRUCTION}, {"role": "user", "content": user}]
        last_error: Exception | None = None
        for model in [m for m in (cfg.model, cfg.fallback) if m]:
            for attempt in range(2):  # one retry for malformed JSON
                try:
                    resp = await litellm.acompletion(model=model, messages=messages, temperature=cfg.temperature)
                    text = resp.choices[0].message.content or ""
                    await self._record(task, model, resp)
                    return parse_json_reply(text)
                except LLMError as exc:
                    last_error = exc
                    log.warning("task=%s model=%s bad JSON (attempt %s)", task, model, attempt + 1)
                except Exception as exc:  # provider error: try fallback model
                    last_error = exc
                    log.warning("task=%s model=%s failed: %s", task, model, type(exc).__name__)
                    break
        raise LLMError(f"All models failed for task {task}: {last_error}")

    async def _record(self, task: str, model: str, resp: Any) -> None:
        import litellm

        usage = getattr(resp, "usage", None)
        try:
            usd = float(litellm.completion_cost(completion_response=resp))
        except Exception:
            usd = 0.0
        await self.store.record_llm_usage({
            "task": task, "model": model, "at": utcnow(), "usd": usd,
            "tokens_in": getattr(usage, "prompt_tokens", None),
            "tokens_out": getattr(usage, "completion_tokens", None),
        })


Handler = Callable[[str, str], dict[str, Any]]


class FakeLLM:
    """Deterministic stand-in for tests: one handler per task."""

    def __init__(self, handlers: dict[str, Handler] | None = None) -> None:
        self.handlers: dict[str, Handler] = dict(handlers or {})
        self.calls: list[tuple[str, str, str]] = []

    def on(self, task: str, handler: Handler) -> "FakeLLM":
        self.handlers[task] = handler
        return self

    async def json(self, task: str, system: str, user: str) -> dict[str, Any]:
        self.calls.append((task, system, user))
        if task not in self.handlers:
            raise LLMError(f"FakeLLM has no handler for task {task!r}")
        return self.handlers[task](system, user)
