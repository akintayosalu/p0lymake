"""Parametrised ``store`` fixture (plan S13/S14). Each store gets an injected StepClock at T100."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Protocol

import pytest
import pytest_asyncio

from polymake.contracts.store import BookStore, EventStore
from tests.conftest import StepClock, t


class FullStore(EventStore, BookStore, Protocol):
    """A store that is both an EventStore and a BookStore (checked statically by pyright)."""


@pytest.fixture
def clock() -> StepClock:
    return StepClock(t(100))


@pytest_asyncio.fixture(params=["memory", "sqlite"])
async def store(
    request: pytest.FixtureRequest, clock: StepClock, tmp_path: Path
) -> AsyncIterator[FullStore]:
    if request.param == "memory":
        from polymake.store.memory import MemoryEventStore

        s: FullStore = MemoryEventStore(clock)
    else:
        from polymake.store.sqlite import SqliteEventStore

        s = await SqliteEventStore.open(tmp_path / "events.db", clock=clock)
    yield s
    with contextlib.suppress(RuntimeError):  # tests may already have closed it
        await s.close()
