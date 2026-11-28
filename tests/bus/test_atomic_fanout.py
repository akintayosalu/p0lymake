"""S10: publish is all-or-nothing across subscribers (review follow-up)."""

from __future__ import annotations

import asyncio

import pytest

from polymake.bus import InProcessBus
from polymake.contracts.bus import BusClosedError, Subscription
from polymake.events import EventBase
from tests.conftest import make_trade


async def spin(n: int = 10) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def get(sub: Subscription[EventBase]) -> EventBase:
    return await asyncio.wait_for(sub.get(), timeout=1)


async def setup() -> tuple[
    InProcessBus, Subscription[EventBase], Subscription[EventBase], EventBase
]:
    bus = InProcessBus()
    a = bus.subscribe_all(name="a", maxsize=4)
    b = bus.subscribe_all(name="b", maxsize=1)
    filler = make_trade(1)
    # Pre-fill B only; publishing would also fill A, so publish then drain A.
    await bus.publish(filler)
    assert await get(a) is filler
    return bus, a, b, filler


async def test_cancelled_blocked_publish_is_not_partially_delivered() -> None:
    bus, a, b, filler = await setup()
    x, y = make_trade(2), make_trade(3)
    task = asyncio.create_task(bus.publish(x))
    await spin()
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # X must be in neither queue: A must be empty.
    probe = asyncio.create_task(a.get())
    await spin()
    assert not probe.done(), "A received X from a cancelled publish"
    probe.cancel()
    # Lock released: drain B, then Y goes to both.
    assert await get(b) is filler
    await asyncio.wait_for(bus.publish(y), timeout=1)
    assert await get(a) is y
    assert await get(b) is y


async def test_close_during_blocked_publish_is_not_partially_delivered() -> None:
    bus, a, b, filler = await setup()
    x = make_trade(2)
    task = asyncio.create_task(bus.publish(x))
    await spin()
    assert not task.done()
    await bus.close(drain=True)
    with pytest.raises(BusClosedError):
        await asyncio.wait_for(task, timeout=1)
    assert await get(b) is filler
    drained = [e async for e in a]
    assert x not in drained
    assert drained == []


async def test_cancelled_blocked_publish_single_subscription() -> None:
    bus = InProcessBus()
    sub = bus.subscribe_all(name="s", maxsize=1)
    first, x, y = make_trade(1), make_trade(2), make_trade(3)
    await bus.publish(first)
    task = asyncio.create_task(bus.publish(x))
    await spin()
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await get(sub) is first
    await asyncio.wait_for(bus.publish(y), timeout=1)
    assert await get(sub) is y
