"""ST1: Recorder.wait_finished() (plan phase1-runner ST1 criteria 1-6)."""

from __future__ import annotations

import asyncio

import pytest

from polymake.store.memory import MemoryEventStore
from polymake.store.recorder import Recorder, RecorderConfig, RecorderFailedError
from tests.conftest import StepClock, make_trade, t
from tests.store.fakes import FakeBus, FakeSleep, SpyStore

GUARD = 2.0  # hang guard only; nothing here depends on elapsed time


@pytest.fixture
def mem() -> MemoryEventStore:
    return MemoryEventStore(StepClock(t(100)))


async def spin(n: int = 10) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


# 1
async def test_pending_while_bus_open(mem: MemoryEventStore) -> None:
    bus = FakeBus()
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    await bus.publish(make_trade(1, ts=t(1)))
    waiter = asyncio.create_task(rec.wait_finished())
    await spin(10)
    assert not waiter.done()
    await bus.close(drain=True)
    await asyncio.wait_for(waiter, GUARD)
    await rec.stop()


# 2
async def test_returns_after_bus_close_and_stop_ok(mem: MemoryEventStore) -> None:
    bus = FakeBus()
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    await bus.publish(make_trade(1, ts=t(1)))
    await bus.close(drain=True)
    await asyncio.wait_for(rec.wait_finished(), GUARD)
    await rec.stop()


# 3
async def test_returns_on_trip_while_bus_open(mem: MemoryEventStore) -> None:
    bus = FakeBus()
    spy = SpyStore(mem, always_fail=True)
    rec = Recorder(bus, spy, RecorderConfig(max_consecutive_failures=2), sleep=FakeSleep())
    await rec.start()
    waiter = asyncio.create_task(rec.wait_finished())
    await bus.publish(make_trade(1, ts=t(1)))
    await spin()
    assert not waiter.done()  # one failed batch is not a trip
    await bus.publish(make_trade(2, ts=t(2)))
    await asyncio.wait_for(waiter, GUARD)
    with pytest.raises(RecorderFailedError):
        await rec.stop()


# 4
async def test_returns_when_writer_dies_and_stop_reraises(mem: MemoryEventStore) -> None:
    async def exploding_sleep(seconds: float) -> None:
        raise RuntimeError("sleep boom")

    bus = FakeBus()
    rec = Recorder(bus, SpyStore(mem, fail_first=1), sleep=exploding_sleep)
    await rec.start()
    await bus.publish(make_trade(1, ts=t(1)))
    await asyncio.wait_for(rec.wait_finished(), GUARD)
    with pytest.raises(RuntimeError, match="sleep boom"):
        await rec.stop()


# 5
async def test_concurrent_calls_and_cancel_leaves_recorder_running(
    mem: MemoryEventStore,
) -> None:
    bus = FakeBus()
    rec = Recorder(bus, mem, sleep=FakeSleep())
    await rec.start()
    a = asyncio.create_task(rec.wait_finished())
    b = asyncio.create_task(rec.wait_finished())
    await spin()
    a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await a
    await spin()
    assert not b.done()
    await bus.publish(make_trade(1, ts=t(1)))  # recorder still consuming
    await spin()
    assert [se.event.event_id.int async for se in mem.replay()] == [1]
    c = asyncio.create_task(rec.wait_finished())
    await bus.close(drain=True)
    await asyncio.wait_for(asyncio.gather(b, c), GUARD)
    await rec.stop()


# 6
async def test_before_start_raises_runtime_error(mem: MemoryEventStore) -> None:
    rec = Recorder(FakeBus(), mem, sleep=FakeSleep())
    with pytest.raises(RuntimeError):
        await rec.wait_finished()
