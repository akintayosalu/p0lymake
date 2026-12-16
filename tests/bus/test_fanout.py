"""S10: bus publish, subscribe, fan-out. Plan: docs/plans/phase1-foundation.md S10."""

from __future__ import annotations

import asyncio
from typing import TypeVar, assert_type

import pytest

from polymake.bus import InProcessBus
from polymake.contracts.bus import BackpressurePolicy, Subscription
from polymake.events import BandDelta, EventBase, TradeObserved
from tests.conftest import make_band_delta, make_trade

T = TypeVar("T", bound=EventBase)


async def take(sub: Subscription[T], n: int) -> list[T]:
    async def _go() -> list[T]:
        return [await sub.get() for _ in range(n)]

    return await asyncio.wait_for(_go(), timeout=1)


async def test_exact_type_routing() -> None:
    bus = InProcessBus()
    trades = bus.subscribe(TradeObserved, name="trades")
    deltas = bus.subscribe(BandDelta, name="deltas")
    a, b, c = make_trade(1), make_band_delta(), make_trade(3)
    for e in (a, b, c):
        await bus.publish(e)
    assert await take(trades, 2) == [a, c]
    assert await take(deltas, 1) == [b]


async def test_multi_type_subscription_in_publish_order() -> None:
    bus = InProcessBus()
    sub = bus.subscribe(TradeObserved, BandDelta, name="both")
    # R5: multi-type subscribe is typed as the union of the requested types.
    assert_type(sub, Subscription[TradeObserved | BandDelta])
    a, b, c = make_trade(1), make_band_delta(), make_trade(3)
    for e in (a, b, c):
        await bus.publish(e)
    assert await take(sub, 3) == [a, b, c]


async def test_subscribe_all_gets_everything() -> None:
    bus = InProcessBus()
    sub = bus.subscribe_all(name="all")
    events = [make_trade(1), make_band_delta(), make_trade(3)]
    for e in events:
        await bus.publish(e)
    assert await take(sub, 3) == events


async def test_concurrent_publishers_give_identical_order() -> None:
    bus = InProcessBus()
    s1 = bus.subscribe_all(name="s1", maxsize=2)
    s2 = bus.subscribe_all(name="s2", maxsize=2)

    async def pub(base: int) -> None:
        for i in range(50):
            await bus.publish(make_trade(base + i))

    async def consume(sub: Subscription[EventBase], lag: int) -> list[str]:
        out: list[str] = []
        for _ in range(100):
            out.append(str((await sub.get()).event_id))
            for _ in range(lag):  # uneven consumer speeds expose interleaving
                await asyncio.sleep(0)
        return out

    async def run() -> tuple[list[str], list[str]]:
        c1 = asyncio.create_task(consume(s1, 0))
        c2 = asyncio.create_task(consume(s2, 3))
        await asyncio.gather(pub(1000), pub(2000))
        return await c1, await c2

    got1, got2 = await asyncio.wait_for(run(), timeout=2)
    assert len(got1) == 100
    assert len(set(got1)) == 100
    assert got1 == got2


async def test_identity_is_preserved() -> None:
    bus = InProcessBus()
    s1 = bus.subscribe_all(name="s1")
    s2 = bus.subscribe(TradeObserved, name="s2")
    e = make_trade(1)
    await bus.publish(e)
    assert (await take(s1, 1))[0] is e
    assert (await take(s2, 1))[0] is e


async def test_publish_without_subscribers() -> None:
    bus = InProcessBus()
    await asyncio.wait_for(bus.publish(make_trade(1)), timeout=1)


async def test_late_subscriber_misses_earlier_events() -> None:
    bus = InProcessBus()
    await bus.publish(make_trade(1))
    sub = bus.subscribe_all(name="late")
    later = make_trade(2)
    await bus.publish(later)
    assert await take(sub, 1) == [later]


def test_subscribe_validation() -> None:
    bus = InProcessBus()
    with pytest.raises(ValueError):
        bus.subscribe(name="none")  # type: ignore[call-overload]
    with pytest.raises(ValueError):
        bus.subscribe(TradeObserved, name="zero", maxsize=0)
    with pytest.raises(ValueError):
        bus.subscribe_all(name="neg", maxsize=-1)


def test_duplicate_name_rejected() -> None:
    bus = InProcessBus()
    bus.subscribe(TradeObserved, name="dup")
    with pytest.raises(ValueError):
        bus.subscribe(BandDelta, name="dup")
    with pytest.raises(ValueError):
        bus.subscribe_all(name="dup")


def test_defaults() -> None:
    bus = InProcessBus()
    sub = bus.subscribe(TradeObserved, name="x")
    assert sub.name == "x"
    assert sub.policy is BackpressurePolicy.BLOCK
    assert sub.dropped == 0


def test_subscribe_rejects_unregistered_subclass() -> None:
    class FakeTrade(TradeObserved):
        pass

    bus = InProcessBus()
    with pytest.raises(ValueError):
        bus.subscribe(FakeTrade, name="fake")
    with pytest.raises(ValueError):
        bus.subscribe(TradeObserved, FakeTrade, name="fake2")
    # name was not consumed by the failed attempts
    bus.subscribe(TradeObserved, name="fake")
