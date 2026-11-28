"""Parametrised ``store`` fixture (plan S13/S14). Each store gets an injected StepClock at T100."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from polymake.contracts.store import EventStore
from tests.conftest import StepClock, t


@pytest.fixture
def clock() -> StepClock:
    return StepClock(t(100))


@pytest_asyncio.fixture(params=["memory", "sqlite"])
async def store(
    request: pytest.FixtureRequest, clock: StepClock, tmp_path: Path
) -> AsyncIterator[EventStore]:
    if request.param == "memory":
        from polymake.store.memory import MemoryEventStore

        s: EventStore = MemoryEventStore(clock)
    else:
        from polymake.store.sqlite import SqliteEventStore

        s = await SqliteEventStore.open(tmp_path / "events.db", clock=clock)
    yield s
    with contextlib.suppress(RuntimeError):  # tests may already have closed it
        await s.close()
