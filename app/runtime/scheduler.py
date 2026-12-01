"""Minimal asyncio scheduler: periodic jobs without extra dependencies.

If the computer was asleep or off, the next tick simply finds the overdue
work (companies whose last scan is too old) and catches up.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

log = logging.getLogger(__name__)


@dataclass
class PeriodicJob:
    name: str
    every_seconds: float
    fn: Callable[[], Awaitable[None]]
    initial_delay: float = 5.0


class Scheduler:
    def __init__(self, jobs: list[PeriodicJob]) -> None:
        self.jobs = jobs
        self._tasks: list[asyncio.Task] = []
        self._stop = asyncio.Event()

    async def _loop(self, job: PeriodicJob) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=job.initial_delay)
            return
        except asyncio.TimeoutError:
            pass
        while not self._stop.is_set():
            try:
                await job.fn()
            except Exception:  # keep the loop alive; one bad run must not stop scheduling
                log.exception("scheduled job %s failed", job.name)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=job.every_seconds)
            except asyncio.TimeoutError:
                continue

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._loop(j), name=f"sched:{j.name}") for j in self.jobs]

    async def stop(self) -> None:
        self._stop.set()
        await asyncio.gather(*self._tasks, return_exceptions=True)
