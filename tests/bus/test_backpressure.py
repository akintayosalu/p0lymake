"""S11: bus backpressure. Plan: docs/plans/phase1-foundation.md S11 and O3."""

from __future__ import annotations

import asyncio

from polymake.bus import InProcessBus
from polymake.contracts.bus import BackpressurePolicy
from polymake.events import TradeObserved
from tests.conftest import make_band_delta, make_trade


async def spin(n: int = 10) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def test_block_waits_for_room() -> None:
    bus = InProcessBus()
    sub = bus.subscribe(TradeObserved, name="s", maxsize=2)
    e1, e2, e3 = make_trade(1), make_trade(2), make_trade(3)
    await asyncio.wait_for(bus.publish(e1), timeout=1)
    await asyncio.wait_for(bus.publish(e2), timeout=1)
    third = asyncio.create_task(bus.publish(e3))
    await spin()
    assert not third.done()
    got = [await asyncio.wait_for(sub.get(), timeout=1)]
    await asyncio.wait_for(third, timeout=1)
    got.append(await asyncio.wait_for(sub.get(), timeout=1))
    got.append(await asyncio.wait_for(sub.get(), timeout=1))
    assert got == [e1, e2, e3]


async def test_drop_oldest_keeps_newest() -> None:
    bus = InProcessBus()
    sub = bus.subscribe(TradeObserved, name="s", maxsize=2, policy=BackpressurePolicy.DROP_OLDEST)
    assert sub.policy is BackpressurePolicy.DROP_OLDEST
    events = [make_trade(i) for i in range(1, 6)]
    for e in events:
        await asyncio.wait_for(bus.publish(e), timeout=1)
    assert sub.dropped == 3
    got = [await asyncio.wait_for(sub.get(), timeout=1) for _ in range(2)]
    assert got == events[3:]


async def test_slow_drop_subscriber_does_not_hurt_block_subscriber() -> None:
    bus = InProcessBus()
    slow = bus.subscribe_all(name="slow", maxsize=10, policy=BackpressurePolicy.DROP_OLDEST)
    fast = bus.subscribe_all(name="fast", maxsize=4)
    events = [make_trade(i) for i in range(1, 101)]
    received: list[object] = []

    async def consume() -> None:
        for _ in range(100):
            received.append(await fast.get())

    consumer = asyncio.create_task(consume())

    async def produce() -> None:
        for e in events:
            await bus.publish(e)

    await asyncio.wait_for(asyncio.gather(produce(), consumer), timeout=1)
    assert received == events
    assert slow.dropped == 90
    assert fast.dropped == 0


async def test_full_trade_queue_does_not_stall_other_types() -> None:
    bus = InProcessBus()
    trades = bus.subscribe(TradeObserved, name="trades", maxsize=1)
    await bus.publish(make_trade(1))  # trades queue now full
    deltas = bus.subscribe_all(name="all")
    d = make_band_delta()
    await asyncio.wait_for(bus.publish(d), timeout=1)
    assert await asyncio.wait_for(deltas.get(), timeout=1) is d
    assert trades.dropped == 0


async def test_block_dropped_stays_zero() -> None:
    bus = InProcessBus()
    sub = bus.subscribe(TradeObserved, name="s", maxsize=1)
    for i in range(1, 4):
        await asyncio.wait_for(bus.publish(make_trade(i)), timeout=1)
        await asyncio.wait_for(sub.get(), timeout=1)
    assert sub.dropped == 0


async def test_drop_counts_are_per_subscription() -> None:
    bus = InProcessBus()
    small = bus.subscribe_all(name="small", maxsize=1, policy=BackpressurePolicy.DROP_OLDEST)
    big = bus.subscribe_all(name="big", maxsize=3, policy=BackpressurePolicy.DROP_OLDEST)
    for i in range(1, 6):
        await asyncio.wait_for(bus.publish(make_trade(i)), timeout=1)
    assert small.dropped == 4
    assert big.dropped == 2
