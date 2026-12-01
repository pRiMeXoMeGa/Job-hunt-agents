"""LLM gateway: one interface for every model provider.

Every call names a *task* (e.g. ``memory_extraction``); config.yaml decides
which provider/model serves it, with an optional fallback. All agents ask for
JSON and get a parsed ``dict`` back.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

import yaml

from app.models.common import utcnow

from .usage import env_prices, record_usage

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

# Which environment variable holds the API key for each LiteLLM provider prefix.
PROVIDER_KEYS = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "groq": ("GROQ_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
}


def has_key_for(model: str, env: dict[str, str] | None = None) -> bool:
    """True if the API key for this model's provider is set (unknown providers are assumed OK)."""
    env = os.environ if env is None else env
    provider = model.split("/", 1)[0] if "/" in model else "openai"
    names = PROVIDER_KEYS.get(provider)
    return names is None or any(env.get(n) for n in names)


def apply_overrides(default: TaskConfig, tasks: dict[str, TaskConfig], env: dict[str, str] | None = None) -> tuple[TaskConfig, dict[str, TaskConfig]]:
    """LLM_MODEL in .env replaces every task's model (simplest setup: one provider, one model).
    LLM_FALLBACK_MODEL optionally sets a backup model for every task."""
    env = os.environ if env is None else env
    model = env.get("LLM_MODEL", "").strip()
    fallback = env.get("LLM_FALLBACK_MODEL", "").strip() or None
    if not model:
        return default, tasks
    default = TaskConfig(model=model, fallback=fallback, temperature=default.temperature)
    tasks = {name: TaskConfig(model=model, fallback=fallback, temperature=t.temperature) for name, t in tasks.items()}
    return default, tasks


def missing_keys(default: TaskConfig, tasks: dict[str, TaskConfig], env: dict[str, str] | None = None) -> list[str]:
    """Tasks whose primary model has no API key configured (for `--check`)."""
    problems = []
    for name, cfg in {"default": default, **tasks}.items():
        if not has_key_for(cfg.model, env):
            problems.append(f"task {name}: model {cfg.model} needs its API key in .env (or set LLM_MODEL)")
    return problems


class LiteLLMGateway:
    """Production gateway built on LiteLLM (imported lazily)."""

    def __init__(self, store, monthly_budget_usd: float, config_path: Path | None = None) -> None:
        self.store = store
        self.monthly_budget_usd = monthly_budget_usd
        self.default, self.tasks = apply_overrides(*load_task_config(config_path))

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

        litellm.drop_params = True  # silently drop settings a model doesn't support (e.g. temperature)
        await self._check_budget()
        cfg = self._cfg(task)
        messages = [{"role": "system", "content": system + JSON_INSTRUCTION}, {"role": "user", "content": user}]
        last_error: Exception | None = None
        models = [m for m in (cfg.model, cfg.fallback) if m and has_key_for(m)]
        if not models:
            raise LLMError(f"No API key configured for {cfg.model}. Set LLM_MODEL in .env to a model you have a key for.")
        for model in models:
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
        tin = int(getattr(usage, "prompt_tokens", 0) or 0)
        tout = int(getattr(usage, "completion_tokens", 0) or 0)
        own = env_prices()
        if own is not None:
            usd, priced = tin / 1e6 * own[0] + tout / 1e6 * own[1], True
        else:
            try:
                usd = float(litellm.completion_cost(completion_response=resp) or 0.0)
                priced = usd > 0 or (tin + tout) == 0
            except Exception:
                usd, priced = 0.0, False
        await record_usage(self.store, {
            "task": task, "model": model, "at": utcnow(), "usd": usd, "priced": priced,
            "tokens_in": tin, "tokens_out": tout,
        })


Handler = Callable[[str, str], dict[str, Any]]


class FakeLLM:
    """Deterministic stand-in for tests: one handler per task."""

    def __init__(self, handlers: dict[str, Handler] | None = None, *, store: Any = None,
                 usd_per_call: float = 0.0, tokens_per_call: tuple[int, int] = (0, 0)) -> None:
        self.handlers: dict[str, Handler] = dict(handlers or {})
        self.calls: list[tuple[str, str, str]] = []
        self.store = store
        self.usd_per_call = usd_per_call
        self.tokens_per_call = tokens_per_call

    def on(self, task: str, handler: Handler) -> "FakeLLM":
        self.handlers[task] = handler
        return self

    async def json(self, task: str, system: str, user: str) -> dict[str, Any]:
        self.calls.append((task, system, user))
        if task not in self.handlers:
            raise LLMError(f"FakeLLM has no handler for task {task!r}")
        result = self.handlers[task](system, user)
        await record_usage(self.store, {
            "task": task, "model": "fake/model", "at": utcnow(), "usd": self.usd_per_call, "priced": True,
            "tokens_in": self.tokens_per_call[0], "tokens_out": self.tokens_per_call[1],
        })
        return result
