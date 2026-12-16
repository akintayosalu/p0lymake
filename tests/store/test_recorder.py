"""S16 unit criteria 1-5: Recorder with a fake bus and MemoryEventStore."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Sequence
from pathlib import Path

import pytest

import polymake.store as store_pkg
import polymake.store.recorder as recorder_mod
from polymake.contracts.bus import BackpressurePolicy
from polymake.events import BandDelta, BandSnapshot
from polymake.events.base import EventBase
from polymake.store.memory import MemoryEventStore
from polymake.store.recorder import Recorder, RecorderConfig
from tests.conftest import (
    StepClock,
    make_band_delta,
    make_band_snapshot,
    make_discovered,
    make_lifecycle,
    make_trade,
    t,
)
from tests.store.fakes import FakeBus, FakeSleep, SpyStore


@pytest.fixture
def mem() -> MemoryEventStore:
    return MemoryEventStore(StepClock(t(100)))


async def replay_ids(store: MemoryEventStore) -> list[int]:
    return [se.event.event_id.int async for se in store.replay()]


# 1
async def test_publish_then_stop_stores_all_in_order(mem: MemoryEventStore) -> None:
    bus = FakeBus()
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    for n in (1, 2, 3):
        await bus.publish(make_trade(n, ts=t(n)))
    await bus.close(drain=True)
    await rec.stop()
    assert await replay_ids(mem) == [1, 2, 3]
    assert [se.seq async for se in mem.replay()] == [1, 2, 3]


async def test_subscribes_with_name_and_block_policy(mem: MemoryEventStore) -> None:
    bus = FakeBus()
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    await bus.close(drain=True)
    await rec.stop()
    assert len(bus.subscribe_all_calls) == 1
    call = bus.subscribe_all_calls[0]
    assert call["name"] == "store.recorder"
    assert call["policy"] == BackpressurePolicy.BLOCK


# 2
async def test_batches_bounded_by_batch_max(mem: MemoryEventStore) -> None:
    spy = SpyStore(mem)
    bus = FakeBus()
    rec = Recorder(bus, spy, RecorderConfig(batch_max=2), sleep=FakeSleep())
    await rec.start()
    for n in range(1, 6):
        await bus.publish(make_trade(n, ts=t(n)))
    await bus.close(drain=True)
    await rec.stop()
    assert spy.batch_sizes == [2, 2, 1]
    assert await replay_ids(mem) == [1, 2, 3, 4, 5]


def test_config_defaults_and_validation() -> None:
    assert RecorderConfig().batch_max == 2000
    with pytest.raises(ValueError):
        RecorderConfig(batch_max=0)
    with pytest.raises(ValueError):
        RecorderConfig().batch_max = 5  # type: ignore[misc]  # frozen


# 3
async def test_failed_batch_is_retried_without_duplicates(mem: MemoryEventStore) -> None:
    spy = SpyStore(mem, fail_first=1)
    sleep = FakeSleep()
    bus = FakeBus()
    rec = Recorder(bus, spy, sleep=sleep)
    await rec.start()
    for n in (1, 2, 3):
        await bus.publish(make_trade(n, ts=t(n)))
    await bus.close(drain=True)
    await rec.stop()
    assert spy.batch_sizes[0] == spy.batch_sizes[1] == 3  # same batch retried
    assert await replay_ids(mem) == [1, 2, 3]
    assert mem.duplicate_conflicts == 0
    assert len(sleep.calls) >= 1
    assert all(c > 0 for c in sleep.calls)


# 4
async def test_stop_without_start_is_noop(mem: MemoryEventStore) -> None:
    rec = Recorder(FakeBus(), mem, sleep=FakeSleep())
    await rec.stop()
    assert await mem.last_seq() == 0


async def test_start_twice_raises(mem: MemoryEventStore) -> None:
    bus = FakeBus()
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    try:
        with pytest.raises(RuntimeError):
            await rec.start()
    finally:
        await bus.close(drain=True)
        await rec.stop()


# 5
async def test_stores_all_five_phase1_event_types(mem: MemoryEventStore) -> None:
    events = [
        make_discovered(1, ts=t(0)),
        make_lifecycle(2, ts=t(1)),
        make_band_snapshot(ts=t(2), local_seq=1),
        make_band_delta(ts=t(3), local_seq=2),
        make_trade(5, ts=t(4)),
    ]
    bus = FakeBus()
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    for e in events:
        await bus.publish(e)
    await bus.close(drain=True)
    await rec.stop()
    # Band events go to the book tables (read_book); the rest stay in the event log.
    stored = [se.event async for se in mem.replay()]
    log_events = [e for e in events if not isinstance(e, BandSnapshot | BandDelta)]
    assert stored == log_events
    assert [type(e) for e in stored] == [type(e) for e in log_events]
    book = [e async for e in mem.read_book("tokA")]
    assert [type(e) for e in book] == [BandSnapshot, BandDelta]
    assert book == [e for e in events if isinstance(e, BandSnapshot | BandDelta)]


async def test_band_events_on_bus_are_readable_with_read_book(mem: MemoryEventStore) -> None:
    snap = make_band_snapshot(ts=t(1), local_seq=1)
    delta = make_band_delta(ts=t(2), local_seq=2)
    bus = FakeBus()
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    for e in (snap, make_trade(9, ts=t(1)), delta):
        await bus.publish(e)
    await bus.close(drain=True)
    await rec.stop()
    assert [e async for e in mem.read_book("tokA")] == [snap, delta]


# T4 deletes (the literal is built from parts: the E2 guard bans it)
_RAW_KEY = "retain_raw_" + "book_events"
_STRIP = "strip_book_" + "raw"


def test_raw_retention_is_gone_from_recorder() -> None:
    assert _RAW_KEY not in RecorderConfig.model_fields
    with pytest.raises(ValueError):
        RecorderConfig.model_validate({_RAW_KEY: False})
    assert not hasattr(recorder_mod, _STRIP)
    assert _STRIP not in recorder_mod.__all__
    assert _STRIP not in getattr(store_pkg, "__all__", [])
    assert not hasattr(store_pkg, _STRIP)


def test_recorder_has_no_legacy_book_imports() -> None:
    src = inspect.getsource(recorder_mod)
    assert "BookSn" + "apshot" not in src
    assert "Book" + "Delta" not in src
    assert _RAW_KEY not in src


def test_raw_retention_test_file_is_gone() -> None:
    assert not (Path(__file__).parent / "test_recorder_raw_retention.py").exists()


def test_recorder_suite_has_no_legacy_book_factories() -> None:
    text = Path(__file__).read_text()
    assert "make_snapshot" + "(" not in text
    assert "make_delta" + "(" not in text


async def test_recorder_stores_events_unmodified(mem: MemoryEventStore) -> None:
    # without the strip step, a stored event equals the published one, raw included
    trade = make_trade(1, ts=t(1), raw='{"raw":"x"}')
    bus = FakeBus()
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    await bus.publish(trade)
    await bus.close(drain=True)
    await rec.stop()
    assert [se.event async for se in mem.replay()] == [trade]


# S16 cancellation: stop() must not hang when the store never completes.
async def test_stop_cancelled_does_not_hang_and_leaves_no_tasks() -> None:
    class BlockedStore:
        def __init__(self) -> None:
            self.gate = asyncio.Event()  # never set

        async def append_many(self, events: Sequence[EventBase]) -> list[int]:
            await self.gate.wait()
            return []

    bus = FakeBus()
    rec = Recorder(bus, BlockedStore(), RecorderConfig(batch_max=2), sleep=FakeSleep())  # type: ignore[arg-type]
    before = asyncio.all_tasks()
    await rec.start()
    for n in range(1, 21):
        await bus.publish(make_trade(n, ts=t(n)))
    for _ in range(20):
        await asyncio.sleep(0)  # let reader fill the bounded buffer; writer is stuck
    await bus.close(drain=True)

    async def guarded() -> None:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(rec.stop(), 0.2)

    await asyncio.wait_for(guarded(), 1)
    for _ in range(20):
        await asyncio.sleep(0)
    leftover = {task for task in asyncio.all_tasks() - before if task is not asyncio.current_task()}
    assert leftover == set()


async def _until(predicate: object) -> None:
    check = predicate  # type: ignore[assignment]
    while not check():  # type: ignore[operator]
        await asyncio.sleep(0)


# Unexpected task death must close the subscription so BLOCK cannot freeze the bus.
async def test_reader_dying_closes_subscription_and_stop_raises(mem: MemoryEventStore) -> None:
    bus = FakeBus(get_error=RuntimeError("boom"))
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    sub = bus.subs[0]
    await asyncio.wait_for(_until(lambda: sub.is_closed), 1)
    assert sub.is_closed
    with pytest.raises(RuntimeError, match="boom"):
        await asyncio.wait_for(rec.stop(), 1)


async def test_reader_dying_saves_buffered_events_before_stop_raises(
    mem: MemoryEventStore,
) -> None:
    bus = FakeBus()
    rec = Recorder(bus, mem, RecorderConfig(batch_max=10), sleep=FakeSleep())
    await rec.start()
    sub = bus.subs[0]
    real_get = sub.get
    delivered = 0

    async def get_then_die() -> object:
        nonlocal delivered
        if delivered >= 3:
            raise RuntimeError("reader boom")
        delivered += 1
        return await real_get()

    sub.get = get_then_die  # type: ignore[method-assign]
    for n in (1, 2, 3):
        await bus.publish(make_trade(n, ts=t(n)))
    await asyncio.wait_for(_until(lambda: sub.is_closed), 1)
    with pytest.raises(RuntimeError, match="reader boom"):
        await asyncio.wait_for(rec.stop(), 1)
    assert sub.is_closed
    assert await replay_ids(mem) == [1, 2, 3]
    assert rec.abandoned == 0
    assert rec.failed == 0


async def test_writer_dying_closes_subscription_and_stop_raises(mem: MemoryEventStore) -> None:
    async def exploding_sleep(seconds: float) -> None:
        raise RuntimeError("sleep boom")

    bus = FakeBus()
    rec = Recorder(bus, SpyStore(mem, fail_first=1), sleep=exploding_sleep)
    await rec.start()
    sub = bus.subs[0]
    await bus.publish(make_trade(1, ts=t(1)))
    await asyncio.wait_for(_until(lambda: sub.is_closed), 1)
    assert sub.is_closed
    with pytest.raises(RuntimeError, match="sleep boom"):
        await asyncio.wait_for(rec.stop(), 1)
    assert rec.abandoned == 1
    assert rec.failed == 0


# Cancelling stop() twice in quick succession must still clean up.
async def test_stop_cancelled_twice_closes_subscription_and_leaves_no_tasks() -> None:
    class BlockedStore:
        def __init__(self) -> None:
            self.gate = asyncio.Event()  # never set

        async def append_many(self, events: Sequence[EventBase]) -> list[int]:
            await self.gate.wait()
            return []

    bus = FakeBus()
    rec = Recorder(bus, BlockedStore(), RecorderConfig(batch_max=2), sleep=FakeSleep())  # type: ignore[arg-type]
    before = asyncio.all_tasks()
    await rec.start()
    for n in range(1, 6):
        await bus.publish(make_trade(n, ts=t(n)))
    for _ in range(20):
        await asyncio.sleep(0)
    stopper = asyncio.create_task(rec.stop())
    await asyncio.sleep(0)
    stopper.cancel()
    await asyncio.sleep(0)
    stopper.cancel()
    results = await asyncio.wait_for(asyncio.gather(stopper, return_exceptions=True), 1)
    assert isinstance(results[0], asyncio.CancelledError)
    for _ in range(20):
        await asyncio.sleep(0)
    assert bus.subs[0].is_closed
    leftover = {task for task in asyncio.all_tasks() - before if task is not asyncio.current_task()}
    assert leftover == set()
