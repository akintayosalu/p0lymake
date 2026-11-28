"""S12: bus unsubscribe and shutdown. Plan: docs/plans/phase1-foundation.md S12."""

from __future__ import annotations

import asyncio

import pytest

from polymake.bus import InProcessBus
from polymake.contracts.bus import BusClosedError
from polymake.events import EventBase, TradeObserved
from tests.conftest import make_trade


async def spin(n: int = 10) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def drain_iter(it: object) -> list[EventBase]:
    async def _go() -> list[EventBase]:
        return [e async for e in it]  # type: ignore[attr-defined]

    return await asyncio.wait_for(_go(), timeout=1)


async def test_subscription_close_stops_delivery_and_ends_iterator() -> None:
    bus = InProcessBus()
    sub = bus.subscribe_all(name="s")
    other = bus.subscribe_all(name="o")
    await sub.close()
    await asyncio.wait_for(bus.publish(make_trade(1)), timeout=1)
    assert await drain_iter(sub) == []
    # other subscribers are unaffected
    assert (await asyncio.wait_for(other.get(), timeout=1)).event_id == make_trade(1).event_id


async def test_subscription_close_releases_blocked_publisher() -> None:
    bus = InProcessBus()
    sub = bus.subscribe(TradeObserved, name="s", maxsize=1)
    await bus.publish(make_trade(1))
    pub = asyncio.create_task(bus.publish(make_trade(2)))
    await spin()
    assert not pub.done()
    await sub.close()
    await asyncio.wait_for(pub, timeout=1)  # completes normally, no exception


async def test_close_drain_true_yields_queued_then_ends() -> None:
    bus = InProcessBus()
    sub = bus.subscribe_all(name="s")
    events = [make_trade(i) for i in range(1, 4)]
    for e in events:
        await bus.publish(e)
    await asyncio.wait_for(bus.close(drain=True), timeout=1)
    assert await drain_iter(sub) == events
    with pytest.raises(BusClosedError):
        await asyncio.wait_for(sub.get(), timeout=1)


async def test_close_drain_false_discards_queued() -> None:
    bus = InProcessBus()
    sub = bus.subscribe_all(name="s")
    for i in range(1, 4):
        await bus.publish(make_trade(i))
    await asyncio.wait_for(bus.close(drain=False), timeout=1)
    assert await drain_iter(sub) == []


async def test_publish_after_close_raises() -> None:
    bus = InProcessBus()
    await bus.close()
    with pytest.raises(BusClosedError):
        await bus.publish(make_trade(1))


async def test_blocked_publisher_gets_bus_closed_on_close() -> None:
    bus = InProcessBus()
    bus.subscribe(TradeObserved, name="s", maxsize=1)
    await bus.publish(make_trade(1))
    pub = asyncio.create_task(bus.publish(make_trade(2)))
    await spin()
    assert not pub.done()
    await asyncio.wait_for(bus.close(drain=False), timeout=1)
    with pytest.raises(BusClosedError):
        await asyncio.wait_for(pub, timeout=1)


async def test_waiting_consumer_released_on_close() -> None:
    bus = InProcessBus()
    sub = bus.subscribe_all(name="s")
    waiter = asyncio.create_task(sub.get())
    await spin()
    assert not waiter.done()
    await asyncio.wait_for(bus.close(), timeout=1)
    with pytest.raises(BusClosedError):
        await asyncio.wait_for(waiter, timeout=1)


async def test_close_is_idempotent() -> None:
    bus = InProcessBus()
    sub = bus.subscribe_all(name="s")
    await sub.close()
    await sub.close()
    await bus.close()
    await bus.close()
    await bus.close(drain=False)
    await sub.close()


async def test_subscribe_after_close_raises() -> None:
    bus = InProcessBus()
    await bus.close()
    with pytest.raises(BusClosedError):
        bus.subscribe(TradeObserved, name="x")
    with pytest.raises(BusClosedError):
        bus.subscribe_all(name="y")


async def test_sub_close_releases_waiting_consumer() -> None:
    bus = InProcessBus()
    sub = bus.subscribe_all(name="s")
    consumer = asyncio.create_task(sub.get())
    await spin()
    assert not consumer.done()
    await sub.close()
    with pytest.raises(BusClosedError):
        await asyncio.wait_for(consumer, timeout=1)
