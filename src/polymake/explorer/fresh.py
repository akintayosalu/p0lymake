"""Freshness of the explorer's data: the stale notes behind the page's banner, and the
background refresher.

The refresher runs each job on one daemon thread, so jobs never overlap; a job that raises
is logged and runs again at its next turn. Plan: docs/plans/strategies-explorer.md (M2).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

__all__ = ["SET_MAX_AGE", "STORE_MAX_AGE", "Refresher", "Source", "stale"]

_log = logging.getLogger(__name__)

STORE_MAX_AGE = timedelta(minutes=30)
"""A running paper run or recorder writes trades every few seconds."""
SET_MAX_AGE = timedelta(hours=36)
"""The wallets job scores once a day."""


@dataclass(frozen=True)
class Source:
    label: str
    at: datetime | None
    """Its newest time; ``None`` when none was found."""
    max_age: timedelta
    hint: str


def _span(d: timedelta) -> str:
    minutes = int(d.total_seconds() // 60)
    if minutes < 120:
        return f"{minutes} min"
    if minutes < 48 * 60:
        return f"{minutes // 60} h"
    return f"{minutes // (24 * 60)} d"


def stale(now: datetime, sources: Iterable[Source]) -> list[str]:
    """One note per source older than its ``max_age``, or with nothing found."""
    notes: list[str] = []
    for s in sources:
        if s.at is None:
            notes.append(f"{s.label}: none found. {s.hint}")
        elif now - s.at > s.max_age:
            notes.append(
                f"{s.label} is {_span(now - s.at)} old (over {_span(s.max_age)}). {s.hint}"
            )
    return notes


class Refresher:
    """Calls each ``(every_seconds, job)`` every ``every_seconds``, first after one period;
    no jobs, no thread."""

    def __init__(self, jobs: Sequence[tuple[float, Callable[[], object]]]) -> None:
        self._jobs = jobs
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="explorer-refresh", daemon=True)

    def start(self) -> None:
        if self._jobs:
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    def _run(self) -> None:
        due = [time.monotonic() + every for every, _ in self._jobs]
        while not self._stop.wait(max(0.0, min(due) - time.monotonic())):
            for i, (every, job) in enumerate(self._jobs):
                if due[i] > time.monotonic():
                    continue
                try:
                    job()
                except Exception:
                    _log.exception("background refresh failed")
                due[i] = time.monotonic() + every
