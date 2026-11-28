"""S17: RecorderConfig.retain_raw_book_events (O6)."""

from __future__ import annotations

import pytest

from polymake.events import BookDelta, BookSnapshot, MarketDiscovered, TradeObserved
from polymake.events.base import EventBase
from polymake.store.memory import MemoryEventStore
from polymake.store.recorder import Recorder, RecorderConfig
from tests.conftest import (
    StepClock,
    make_delta,
    make_discovered,
    make_snapshot,
    make_trade,
    t,
)
from tests.store.fakes import FakeBus, FakeSleep, SpyStore


async def record(
    events: list[EventBase], config: RecorderConfig | None, store: MemoryEventStore | SpyStore
) -> None:
    bus = FakeBus()
    rec = Recorder(bus, store, config, sleep=FakeSleep())
    await rec.start()
    for e in events:
        await bus.publish(e)
    await bus.close(drain=True)
    await rec.stop()


@pytest.fixture
def mem() -> MemoryEventStore:
    return MemoryEventStore(StepClock(t(100)))


# 1
def test_default_retains_raw() -> None:
    assert RecorderConfig().retain_raw_book_events is True


# 2
async def test_default_keeps_book_delta_raw(mem: MemoryEventStore) -> None:
    await record([make_delta(1, raw="X")], None, mem)
    (se,) = [s async for s in mem.replay()]
    assert isinstance(se.event, BookDelta)
    assert se.event.payload.raw == "X"


# 3
async def test_flag_off_strips_book_raw_only(mem: MemoryEventStore) -> None:
    snap = make_snapshot(1, ts=t(1), raw="X")
    snap = snap.model_copy(update={"payload": snap.payload.model_copy(update={"hash": "h1"})})
    delta = make_delta(2, ts=t(2), raw="X")
    delta = delta.model_copy(update={"payload": delta.payload.model_copy(update={"hash": "h2"})})
    trade = make_trade(3, ts=t(3), raw="Y")
    disc = make_discovered(4, ts=t(4), raw="Y")
    cfg = RecorderConfig(retain_raw_book_events=False)
    await record([snap, delta, trade, disc], cfg, mem)
    out = {se.event.event_id.int: se.event async for se in mem.replay()}

    s_out, d_out = out[1], out[2]
    assert isinstance(s_out, BookSnapshot) and isinstance(d_out, BookDelta)
    assert s_out.payload.raw is None
    assert d_out.payload.raw is None
    assert s_out == snap.model_copy(
        update={"payload": snap.payload.model_copy(update={"raw": None})}
    )
    assert d_out == delta.model_copy(
        update={"payload": delta.payload.model_copy(update={"raw": None})}
    )
    for got, orig in ((s_out, snap), (d_out, delta)):
        assert got.event_id == orig.event_id
        assert got.ts == orig.ts
        assert got.payload.local_seq == orig.payload.local_seq
        assert got.payload.hash == orig.payload.hash
    assert s_out.payload.bids == snap.payload.bids and s_out.payload.asks == snap.payload.asks
    assert d_out.payload.changes == delta.payload.changes

    assert isinstance(out[3], TradeObserved) and out[3].payload.raw == "Y"
    assert isinstance(out[4], MarketDiscovered) and out[4].payload.raw == "Y"


# 4
@pytest.mark.parametrize("batch_max", [1, 500])
async def test_flag_off_duplicate_book_event_stored_once(
    mem: MemoryEventStore, batch_max: int
) -> None:
    ev = make_delta(1, raw="X")
    cfg = RecorderConfig(retain_raw_book_events=False, batch_max=batch_max)
    await record([ev, ev], cfg, mem)
    assert await mem.last_seq() == 1
    assert mem.duplicate_conflicts == 0


async def test_flag_off_retry_after_failure_has_no_conflict(mem: MemoryEventStore) -> None:
    spy = SpyStore(mem, fail_first=1)
    cfg = RecorderConfig(retain_raw_book_events=False)
    await record([make_snapshot(1, raw="X"), make_delta(2, raw="X")], cfg, spy)
    assert await mem.last_seq() == 2
    assert mem.duplicate_conflicts == 0


# 5
def test_model_validate_flag() -> None:
    cfg = RecorderConfig.model_validate({"retain_raw_book_events": False})
    assert cfg.retain_raw_book_events is False
    assert cfg.batch_max == 500
