"""S7: Clock and EventBus Protocols (plan section 2.5).

Pyright-strict assignability is the main check (criteria 1, 4, 5); run
``uv run pyright``. Runtime tests cover enum/exception shape and import hygiene.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Generic, TypeVar, assert_type

import pytest
from polymake.contracts.bus import BackpressurePolicy, BusClosedError, EventBus, Subscription
from polymake.contracts.clock import Clock
from polymake.events.base import EventBase
from polymake.events.marketdata import TradeObserved

from tests.conftest import T0, FixedClock, make_trade

E = TypeVar("E", bound=EventBase)


class FakeSubscription(Generic[E]):
    def __init__(self, name: str, policy: BackpressurePolicy) -> None:
        self._name = name
        self._policy = policy

    @property
    def name(self) -> str:
        return self._name

    @property
    def policy(self) -> BackpressurePolicy:
        return self._policy

    @property
    def dropped(self) -> int:
        return 0

    def __aiter__(self) -> AsyncIterator[E]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[E]:
        return
        yield  # pragma: no cover

    async def get(self) -> E:
        raise BusClosedError

    async def close(self) -> None:
        return None


class FakeBus:
    async def publish(self, event: EventBase) -> None:
        return None

    def subscribe(
        self,
        *event_types: type[E],
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[E]:
        return FakeSubscription[E](name, policy)

    def subscribe_all(
        self,
        *,
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[EventBase]:
        return FakeSubscription[EventBase](name, policy)

    async def close(self, *, drain: bool = True) -> None:
        return None


def test_fake_bus_and_clock_assignable() -> None:
    bus: EventBus = FakeBus()
    clock: Clock = FixedClock(T0)
    assert clock.now() == T0
    assert bus is not None


def test_subscribe_return_type() -> None:
    bus: EventBus = FakeBus()
    sub = bus.subscribe(TradeObserved, name="x")
    assert_type(sub, Subscription[TradeObserved])
    all_sub = bus.subscribe_all(name="y")
    assert_type(all_sub, Subscription[EventBase])


def test_subscription_exposes_policy_and_dropped() -> None:
    bus: EventBus = FakeBus()
    sub = bus.subscribe(TradeObserved, name="x", policy=BackpressurePolicy.DROP_OLDEST)
    assert sub.policy is BackpressurePolicy.DROP_OLDEST
    assert sub.dropped == 0
    assert sub.name == "x"


async def test_fake_publish_signature() -> None:
    bus: EventBus = FakeBus()
    await bus.publish(make_trade())
    await bus.close(drain=False)


def test_backpressure_policy_members() -> None:
    assert {m.name for m in BackpressurePolicy} == {"BLOCK", "DROP_OLDEST"}


def test_bus_closed_error_is_runtime_error() -> None:
    assert issubclass(BusClosedError, RuntimeError)


@pytest.mark.parametrize(
    ("proto", "members"),
    [
        (Clock, ["now"]),
        (EventBus, ["publish", "subscribe", "subscribe_all", "close"]),
        (Subscription, ["name", "policy", "dropped", "__aiter__", "get", "close"]),
    ],
)
def test_protocol_members(proto: type, members: list[str]) -> None:
    for m in members:
        assert hasattr(proto, m), m


def test_contracts_import_no_component_package() -> None:
    code = (
        "import sys, polymake.contracts\n"
        "bad = [m for m in sys.modules if m.startswith('polymake.') and m.split('.')[1] in "
        "{'discovery','wallets','marketdata','signals','strategy','risk','execution',"
        "'watchers','store','backtest','api','bus'}]\n"
        "print(','.join(bad))\n"
        "sys.exit(1 if bad else 0)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout + r.stderr


def test_datetime_type_used_by_clock() -> None:
    assert isinstance(FixedClock(T0).now(), datetime)
