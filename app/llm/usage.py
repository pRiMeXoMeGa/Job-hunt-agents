"""LLM cost monitoring.

* Every model call is recorded in the ``llm_usage`` collection (task, model, tokens, USD).
* ``track_run()`` collects the calls made during one run (a scan, a resume upload) so the
  bot can report "this scan cost $0.012" at the end.
* Prices: LiteLLM's built-in price list, or your own prices from .env when a model
  (e.g. an alias like gemini-flash-latest) isn't in that list.
"""
from __future__ import annotations

import contextvars
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterator


@dataclass
class TaskTotals:
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    usd: float = 0.0
    unpriced_calls: int = 0


@dataclass
class RunCost:
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    usd: float = 0.0
    unpriced_models: set[str] = field(default_factory=set)
    by_task: dict[str, TaskTotals] = field(default_factory=dict)

    def add(self, entry: dict[str, Any]) -> None:
        tin, tout = int(entry.get("tokens_in") or 0), int(entry.get("tokens_out") or 0)
        usd = float(entry.get("usd") or 0.0)
        self.calls += 1
        self.tokens_in += tin
        self.tokens_out += tout
        self.usd += usd
        t = self.by_task.setdefault(entry.get("task", "?"), TaskTotals())
        t.calls += 1
        t.tokens_in += tin
        t.tokens_out += tout
        t.usd += usd
        if entry.get("priced") is False:
            t.unpriced_calls += 1
            self.unpriced_models.add(entry.get("model", "?"))

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


CURRENT_RUN: contextvars.ContextVar[RunCost | None] = contextvars.ContextVar("current_llm_run", default=None)


@contextmanager
def track_run() -> Iterator[RunCost]:
    run = RunCost()
    token = CURRENT_RUN.set(run)
    try:
        yield run
    finally:
        CURRENT_RUN.reset(token)


async def record_usage(store: Any, entry: dict[str, Any]) -> None:
    """Persist one call and add it to the current run (if any)."""
    if store is not None:
        await store.record_llm_usage(entry)
    run = CURRENT_RUN.get()
    if run is not None:
        run.add(entry)


def env_prices(env: dict[str, str] | None = None) -> tuple[float, float] | None:
    """Your own price per 1M tokens (input, output) from .env, used for every model."""
    env = os.environ if env is None else env
    try:
        pin = float(env.get("LLM_PRICE_INPUT_PER_1M", "") or "nan")
        pout = float(env.get("LLM_PRICE_OUTPUT_PER_1M", "") or "nan")
    except ValueError:
        return None
    if pin != pin or pout != pout:  # NaN: not set
        return None
    return pin, pout


def fmt_tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def fmt_usd(usd: float) -> str:
    if usd == 0:
        return "$0"
    return f"${usd:.4f}" if usd < 0.1 else f"${usd:.2f}"


def run_line(run: RunCost, what: str) -> str:
    if run.calls == 0:
        return f"💸 No AI used for this {what} (nothing new to score)."
    line = f"💸 AI cost for this {what}: {fmt_usd(run.usd)} · {run.calls} call{'s' if run.calls != 1 else ''} · {fmt_tokens(run.tokens)} tokens"
    if run.unpriced_models:
        line += " (price unknown for " + ", ".join(sorted(run.unpriced_models)) + ": see /cost)"
    return line


def summarize(entries: list[dict[str, Any]]) -> RunCost:
    total = RunCost()
    for e in entries:
        total.add(e)
    return total


TASK_NAMES = {
    "memory_extraction": "Remembering chat details",
    "resume_parsing": "Reading resumes",
    "job_matching": "Scoring jobs",
    "job_listing": "Finding jobs on careers sites",
    "job_extraction": "Reading job pages",
    "intent_router": "Understanding commands",
}


def cost_report(today: RunCost, month: RunCost, budget: float, now: datetime) -> str:
    pct = (month.usd / budget * 100) if budget else 0
    lines = [
        "💸 *AI cost*",
        f"Today: {fmt_usd(today.usd)} · {today.calls} calls · {fmt_tokens(today.tokens)} tokens",
        f"{now.strftime('%B')}: {fmt_usd(month.usd)} of {fmt_usd(budget)} budget ({pct:.0f}%) · {month.calls} calls · {fmt_tokens(month.tokens)} tokens",
    ]
    if month.by_task:
        lines.append("")
        lines.append("This month by task:")
        for task, t in sorted(month.by_task.items(), key=lambda kv: (-kv[1].usd, -kv[1].calls)):
            lines.append(f"• {TASK_NAMES.get(task, task)}: {fmt_usd(t.usd)} · {t.calls} calls · {fmt_tokens(t.tokens_in + t.tokens_out)} tokens")
    if month.unpriced_models:
        lines.append("")
        lines.append(
            "⚠️ No price known for " + ", ".join(sorted(month.unpriced_models))
            + ". Its calls count as $0 here and don't use up the budget. Set your model's prices in .env "
            "(LLM_PRICE_INPUT_PER_1M and LLM_PRICE_OUTPUT_PER_1M, in USD per million tokens) for exact costs."
        )
    return "\n".join(lines)
