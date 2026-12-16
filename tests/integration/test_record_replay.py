"""S16 criterion 6: real InProcessBus + Recorder + SqliteEventStore, fixture stream round trip."""

from __future__ import annotations

import asyncio
import itertools
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

import pytest

from polymake.bus.inprocess import InProcessBus
from polymake.events import (
    MarketDiscovered,
    MarketLifecycleChanged,
    TradeObserved,
    dump_event,
    parse_event,
)
from polymake.events.base import EventBase
from polymake.events.primitives import LifecycleState, ResolutionKind
from polymake.store.recorder import Recorder, RecorderConfig
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import StepClock, t

FIXTURE = Path(__file__).parent.parent / "fixtures" / "events" / "phase1_sample_stream.jsonl"
GUARD = 10.0  # hang guard only, never a real wait


def fixture_lines() -> list[str]:
    return FIXTURE.read_text(encoding="utf-8").splitlines()


def fixture_events() -> list[EventBase]:
    return [parse_event(line) for line in fixture_lines()]


def expected_order(events: list[EventBase]) -> list[EventBase]:
    return sorted(events, key=lambda e: e.ts)  # sorted() is stable: ties keep file order


async def replay_all(
    store: SqliteEventStore, types: Sequence[type[EventBase]] | None = None
) -> list[EventBase]:
    return [se.event async for se in store.replay(types=types)]


async def record(
    db: Path, events: list[EventBase], config: RecorderConfig | None = None
) -> tuple[Recorder, SqliteEventStore]:
    store = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    try:
        bus = InProcessBus()
        recorder = Recorder(bus, store) if config is None else Recorder(bus, store, config)
        await recorder.start()
        for event in events:
            await asyncio.wait_for(bus.publish(event), GUARD)
        await asyncio.wait_for(bus.close(drain=True), GUARD)  # CF6 order
        await asyncio.wait_for(recorder.stop(), GUARD)
    except BaseException:
        await store.close()
        raise
    return recorder, store


# --- fixture self-test -------------------------------------------------------


def test_fixture_shape() -> None:
    lines = fixture_lines()
    events = fixture_events()
    assert len(events) == 15  # E2: the 18 legacy book lines are gone
    counts = Counter(type(e) for e in events)
    assert counts[MarketDiscovered] == 1
    assert not any(e.type.startswith("book.") for e in events)
    assert counts[TradeObserved] == 8
    assert counts[MarketLifecycleChanged] >= 5
    assert len({e.event_id for e in events}) == len(events)

    lifecycle = [e for e in events if isinstance(e, MarketLifecycleChanged)]
    states = [e.payload.to_state for e in lifecycle]
    for needed in (
        LifecycleState.DISCOVERED,
        LifecycleState.WATCHING,
        LifecycleState.ENTRY_WINDOW,
        LifecycleState.IN_PLAY,
        LifecycleState.RESOLVED,
    ):
        assert needed in states
    assert any(
        e.payload.from_state == e.payload.to_state == LifecycleState.WATCHING
        and e.payload.new_game_start_at is not None
        for e in lifecycle
    )
    last = lifecycle[-1].payload
    assert last.resolution_kind is ResolutionKind.NORMAL
    assert last.winning_token_id is not None

    stamps = [e.ts for e in events]
    assert any(b < a for a, b in itertools.pairwise(stamps))  # out-of-order ts
    assert any(a == b for a, b in itertools.pairwise(stamps))  # equal ts

    for e in events:
        if isinstance(e, TradeObserved | MarketDiscovered | MarketLifecycleChanged):
            assert e.payload.raw is not None
    assert all(dump_event(parse_event(line)) == line for line in lines)


# --- integration -------------------------------------------------------------


async def test_record_then_replay_everything(tmp_path: Path) -> None:
    events = fixture_events()
    recorder, store = await record(tmp_path / "e.db", events)
    try:
        assert recorder.failed == 0
        assert recorder.abandoned == 0
        got = await replay_all(store)
        assert got == expected_order(events)
        assert [e.event_id for e in got] == [e.event_id for e in expected_order(events)]
    finally:
        await store.close()


async def test_replay_trades_only_in_order(tmp_path: Path) -> None:
    events = fixture_events()
    _, store = await record(tmp_path / "e.db", events)
    try:
        got = await replay_all(store, [TradeObserved])
        trades = [e for e in expected_order(events) if isinstance(e, TradeObserved)]
        assert len(trades) == 8
        assert got == trades
    finally:
        await store.close()


async def test_reopened_file_replays_identically(tmp_path: Path) -> None:
    db = tmp_path / "e.db"
    events = fixture_events()
    _, store = await record(db, events)
    try:
        first = await replay_all(store)
    finally:
        await store.close()

    reopened = await SqliteEventStore.open(db, clock=StepClock(t(500)))
    try:
        second = await replay_all(reopened)
    finally:
        await reopened.close()
    assert second == first
    assert second == expected_order(events)
    assert [dump_event(e) for e in second] == [dump_event(e) for e in first]


@pytest.mark.parametrize("batch_max", [1, 7])
async def test_small_batches_give_same_result(tmp_path: Path, batch_max: int) -> None:
    events = fixture_events()
    _, store = await record(tmp_path / "e.db", events, RecorderConfig(batch_max=batch_max))
    try:
        assert await replay_all(store) == expected_order(events)
    finally:
        await store.close()
