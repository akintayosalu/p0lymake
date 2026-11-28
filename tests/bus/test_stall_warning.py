"""S11 addition: stall warning when a publish waits for room (operator decision, 2026-11-28).

Real time is used with a tiny threshold; assertions are "at least" except where no
warning is expected, to keep the tests stable on a loaded machine.
"""

from __future__ import annotations

import asyncio
import inspect
import logging

import pytest

from polymake.bus import InProcessBus
from polymake.contracts.bus import Subscription
from polymake.events import EventBase
from tests.conftest import make_trade

THRESHOLD = 0.01
LOGGER = "polymake.bus"


def stall_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


async def nap(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def wait_for_stalls(bus: InProcessBus, count: int) -> None:
    """Poll until the bus has emitted `count` warnings (hang guard: 2s)."""

    async def poll() -> None:
        while bus.stalls < count:
            await asyncio.sleep(0.001)

    await asyncio.wait_for(poll(), timeout=2)


async def get(sub: Subscription[EventBase]) -> EventBase:
    return await asyncio.wait_for(sub.get(), timeout=1)


def test_default_threshold_is_5_seconds() -> None:
    param = inspect.signature(InProcessBus).parameters["stall_warning_after"]
    assert param.default == 5.0


@pytest.mark.parametrize("bad", [0, 0.0, -1, -0.5])
def test_non_positive_threshold_rejected(bad: float) -> None:
    with pytest.raises(ValueError):
        InProcessBus(stall_warning_after=bad)


async def test_blocked_publish_warns_and_names_subscription(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    bus = InProcessBus(stall_warning_after=THRESHOLD)
    slow = bus.subscribe_all(name="slow_consumer", maxsize=1)
    await bus.publish(make_trade(1))
    task = asyncio.create_task(bus.publish(make_trade(2)))
    await wait_for_stalls(bus, 1)
    assert not task.done()
    records = stall_records(caplog)
    assert len(records) >= 1
    assert all("slow_consumer" in r.getMessage() for r in records)
    assert bus.stalls >= 1
    await get(slow)
    await asyncio.wait_for(task, timeout=1)


async def test_only_full_subscriptions_are_named(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    bus = InProcessBus(stall_warning_after=THRESHOLD)
    fine = bus.subscribe_all(name="roomy_sub", maxsize=10)
    slow = bus.subscribe_all(name="full_sub", maxsize=1)
    await bus.publish(make_trade(1))
    task = asyncio.create_task(bus.publish(make_trade(2)))
    await wait_for_stalls(bus, 1)
    records = stall_records(caplog)
    assert len(records) >= 1
    for r in records:
        assert "full_sub" in r.getMessage()
        assert "roomy_sub" not in r.getMessage()
    await get(slow)
    await asyncio.wait_for(task, timeout=1)
    assert await get(fine) is not None


async def test_multiple_full_subscriptions_are_all_named(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    bus = InProcessBus(stall_warning_after=THRESHOLD)
    alpha = bus.subscribe_all(name="alpha", maxsize=1)
    bravo = bus.subscribe_all(name="bravo", maxsize=1)
    await bus.publish(make_trade(1))
    task = asyncio.create_task(bus.publish(make_trade(2)))
    await wait_for_stalls(bus, 1)
    records = stall_records(caplog)
    assert len(records) >= 1
    assert any("alpha" in r.getMessage() and "bravo" in r.getMessage() for r in records)
    await get(alpha)
    await get(bravo)
    await asyncio.wait_for(task, timeout=1)


async def test_warning_repeats_but_at_most_once_per_interval(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    interval = 0.03
    bus = InProcessBus(stall_warning_after=interval)
    slow = bus.subscribe_all(name="slow", maxsize=1)
    await bus.publish(make_trade(1))
    loop = asyncio.get_running_loop()
    start = loop.time()
    task = asyncio.create_task(bus.publish(make_trade(2)))
    await wait_for_stalls(bus, 2)
    elapsed = loop.time() - start
    count = len(stall_records(caplog))
    assert count >= 2, "warning should repeat while still blocked"
    assert count <= elapsed / interval + 1, "more than one warning per interval"
    assert bus.stalls == count
    await get(slow)
    await asyncio.wait_for(task, timeout=1)


async def test_no_warning_when_publish_never_waits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    bus = InProcessBus(stall_warning_after=THRESHOLD)
    sub = bus.subscribe_all(name="s", maxsize=4)
    for i in range(3):
        await bus.publish(make_trade(i))
    await nap(THRESHOLD * 5)
    assert stall_records(caplog) == []
    assert bus.stalls == 0
    assert await get(sub) is not None


async def test_no_warning_when_wait_is_shorter_than_threshold(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    bus = InProcessBus(stall_warning_after=30.0)
    sub = bus.subscribe_all(name="s", maxsize=1)
    await bus.publish(make_trade(1))
    task = asyncio.create_task(bus.publish(make_trade(2)))
    await nap(0.02)
    assert not task.done()
    await get(sub)
    await asyncio.wait_for(task, timeout=1)
    assert stall_records(caplog) == []
    assert bus.stalls == 0


async def test_nothing_dropped_after_stall_and_drain(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    bus = InProcessBus(stall_warning_after=THRESHOLD)
    slow = bus.subscribe_all(name="slow", maxsize=1)
    other = bus.subscribe_all(name="other", maxsize=10)
    first, second = make_trade(1), make_trade(2)
    await bus.publish(first)
    task = asyncio.create_task(bus.publish(second))
    await wait_for_stalls(bus, 1)
    assert bus.stalls >= 1
    assert not task.done()
    assert await get(slow) is first
    await asyncio.wait_for(task, timeout=1)
    assert await get(slow) is second
    assert await get(other) is first
    assert await get(other) is second
    assert slow.dropped == 0
    assert other.dropped == 0


async def test_stalls_counts_emitted_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    bus = InProcessBus(stall_warning_after=THRESHOLD)
    assert bus.stalls == 0
    sub = bus.subscribe_all(name="s", maxsize=1)
    await bus.publish(make_trade(1))
    task = asyncio.create_task(bus.publish(make_trade(2)))
    await wait_for_stalls(bus, 1)
    assert bus.stalls == len(stall_records(caplog)) >= 1
    await get(sub)
    await asyncio.wait_for(task, timeout=1)
    settled = bus.stalls
    await nap(THRESHOLD * 3)
    assert bus.stalls == settled, "no warnings once the publish completed"
