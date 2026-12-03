"""Test-only recording bus for S13 (plan: ``MarketDataService`` tests).

``FakeBus`` records every ``publish`` and delivers events fed with ``feed`` to subscriptions
whose types match. ``close()`` makes ``publish`` and every ``get`` raise ``BusClosedError``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast

from polymake.contracts import BackpressurePolicy, BusClosedError, EventBus
from polymake.events.base import EventBase


class FakeSub:
    def __init__(self, types: tuple[type[EventBase], ...], name: str, policy: Any) -> None:
        self.types = types
        self.name = name
        self.policy = policy
        self.dropped = 0
        self.closed = False
        self._q: asyncio.Queue[EventBase | None] = asyncio.Queue()

    def put(self, event: EventBase | None) -> None:
        if not self.closed or event is None:
            self._q.put_nowait(event)

    async def get(self) -> EventBase:
        item = await self._q.get()
        if item is None:
            self._q.put_nowait(None)
            raise BusClosedError("closed")
        return item

    def __aiter__(self) -> AsyncIterator[EventBase]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[EventBase]:
        while True:
            try:
                yield await self.get()
            except BusClosedError:
                return

    async def close(self) -> None:
        self.closed = True
        self._q.put_nowait(None)


class FakeBus:
    def __init__(self) -> None:
        self.published: list[EventBase] = []
        self.subs: list[FakeSub] = []
        self.closed = False

    async def publish(self, event: EventBase) -> None:
        if self.closed:
            raise BusClosedError("bus closed")
        self.published.append(event)

    def subscribe(
        self,
        *event_types: type[EventBase],
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> FakeSub:
        sub = FakeSub(event_types, name, policy)
        self.subs.append(sub)
        return sub

    def subscribe_all(self, *, name: str, **_: Any) -> FakeSub:
        return self.subscribe(EventBase, name=name)

    def feed(self, event: EventBase) -> None:
        """What a discovery publisher does: deliver to matching, open subscriptions."""
        for sub in self.subs:
            if isinstance(event, sub.types):
                sub.put(event)

    async def close(self, *, drain: bool = True) -> None:
        self.closed = True
        for sub in self.subs:
            sub.put(None)

    def as_bus(self) -> EventBus:
        return cast("EventBus", self)
