"""Test doubles for the recorder: a minimal fake EventBus and store wrappers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection, Sequence
from typing import Any
from uuid import UUID

from polymake.contracts.bus import BackpressurePolicy, BusClosedError
from polymake.events.base import EventBase

_CLOSED: Any = object()


class FakeSubscription:
    """Unbounded queue mirroring InProcessSubscription shutdown semantics (plan S12.1).

    ``close()`` discards queued events and ends iteration (``get()`` raises BusClosedError).
    ``end_after_drain()`` is what ``bus.close(drain=True)`` does: queued events stay
    readable, then BusClosedError.
    """

    def __init__(
        self, name: str, policy: BackpressurePolicy, get_error: BaseException | None = None
    ) -> None:
        self._get_error = get_error
        self._name = name
        self._policy = policy
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._closed = False
        self._hard_closed = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def policy(self) -> BackpressurePolicy:
        return self._policy

    @property
    def dropped(self) -> int:
        return 0

    @property
    def is_closed(self) -> bool:
        """True once the consumer called ``close()`` (hard close)."""
        return self._hard_closed

    def deliver(self, event: EventBase) -> None:
        if not self._closed:
            self._queue.put_nowait(event)

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._iter()

    async def _iter(self) -> AsyncIterator[Any]:
        while True:
            try:
                yield await self.get()
            except BusClosedError:
                return

    async def get(self) -> Any:
        if self._get_error is not None:
            raise self._get_error
        if self._hard_closed:
            raise BusClosedError(self._name)
        item = await self._queue.get()
        if item is _CLOSED:
            self._queue.put_nowait(_CLOSED)
            raise BusClosedError(self._name)
        return item

    def end_after_drain(self) -> None:
        """Bus-side graceful close: no more deliveries, queued events remain readable."""
        if not self._closed:
            self._closed = True
            self._queue.put_nowait(_CLOSED)

    async def close(self) -> None:
        """Consumer-side close: discard queued events; iteration ends immediately."""
        self._closed = True
        self._hard_closed = True
        while not self._queue.empty():
            self._queue.get_nowait()
        self._queue.put_nowait(_CLOSED)  # wakes any blocked get()


class FakeBus:
    def __init__(self, *, get_error: BaseException | None = None) -> None:
        """``get_error``: every subscription's ``get()`` raises it (not a BusClosedError)."""
        self._get_error = get_error
        self.subs: list[FakeSubscription] = []
        self.subscribe_all_calls: list[dict[str, Any]] = []

    async def publish(self, event: EventBase) -> None:
        for s in self.subs:
            s.deliver(event)

    def subscribe(self, *event_types: type[EventBase], name: str, **kw: Any) -> Any:
        raise AssertionError("recorder must use subscribe_all")

    def subscribe_all(
        self,
        *,
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> FakeSubscription:
        self.subscribe_all_calls.append({"name": name, "maxsize": maxsize, "policy": policy})
        sub = FakeSubscription(name, policy, self._get_error)
        self.subs.append(sub)
        return sub

    async def close(self, *, drain: bool = True) -> None:
        for s in self.subs:
            if drain:
                s.end_after_drain()
            else:
                await s.close()


class SpyStore:
    """Delegates to a real store, recording ``append_many`` batch sizes.

    ``fail_first`` makes that many leading ``append_many`` calls raise without storing.
    """

    def __init__(
        self,
        inner: Any,
        *,
        fail_first: int = 0,
        reject_ids: Collection[UUID] = (),
        always_fail: bool = False,
    ) -> None:
        """``reject_ids``: any write containing one of these event_ids raises, storing nothing.
        ``always_fail``: every write raises.
        """
        self.inner = inner
        self.batch_sizes: list[int] = []
        self._fail = fail_first
        self.reject_ids = set(reject_ids)
        self.always_fail = always_fail

    def _check(self, events: Sequence[EventBase]) -> None:
        if self.always_fail:
            raise OSError("simulated permanent store failure")
        if any(e.event_id in self.reject_ids for e in events):
            raise OSError("simulated poison event")

    async def append(self, event: EventBase) -> int:
        self._check([event])
        return await self.inner.append(event)

    async def append_many(self, events: Sequence[EventBase]) -> list[int]:
        self.batch_sizes.append(len(events))
        self._check(events)
        if self._fail > 0:
            self._fail -= 1
            raise OSError("simulated store failure")
        return await self.inner.append_many(events)

    def replay(self, **kw: Any) -> Any:
        return self.inner.replay(**kw)

    async def last_seq(self) -> int:
        return await self.inner.last_seq()

    @property
    def duplicate_conflicts(self) -> int:
        return self.inner.duplicate_conflicts

    async def close(self) -> None:
        await self.inner.close()


class FakeSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
