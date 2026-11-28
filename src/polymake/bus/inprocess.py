"""In-process asyncio event bus. Plan: docs/plans/phase1-foundation.md S10-S12, O3.

Design notes:
- Each subscription owns a bounded buffer (``collections.deque`` capped by ``maxsize``).
  A custom buffer is used instead of ``asyncio.Queue`` so that close can wake blocked
  publishers and consumers without cancelling their tasks.
- One publish lock serialises publishes, so every subscriber sees the same relative order.
- Publish is all-or-nothing: under the lock it first waits until every matching ``BLOCK``
  queue has room, then appends to every matching queue with no await in between, so a
  cancelled or bus-closed publish reaches no subscriber. A subscription closed by its
  owner mid-wait is skipped. Under ``DROP_OLDEST`` the oldest queued event is discarded
  and counted; it never causes a wait.
- Delivery is pull-based and the bus starts no background tasks.
- Stall warning (S11 addition): a publish waiting for room waits with a timeout of
  ``stall_warning_after`` seconds. Each time that expires while still blocked, it logs
  one WARNING on the ``polymake.bus`` logger naming every full matching BLOCK
  subscription and increments ``stalls``. Nothing is dropped.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable
from typing import Generic, TypeVar, cast

from polymake.contracts.bus import BackpressurePolicy, BusClosedError, Subscription
from polymake.events.base import EventBase
from polymake.events.registry import EVENT_TYPES, event_type_of

__all__ = ["InProcessBus", "InProcessSubscription"]

E = TypeVar("E", bound=EventBase)

_log = logging.getLogger("polymake.bus")


def _registered_type(cls: type[EventBase]) -> str:
    """The ``type`` string of ``cls``, which must be exactly its registered class."""
    try:
        type_string = event_type_of(cls)
    except (TypeError, KeyError) as exc:
        raise ValueError(f"{cls!r} is not a registered event class") from exc
    if EVENT_TYPES.get(type_string) is not cls:
        raise ValueError(f"{cls!r} is not the registered class for event type {type_string!r}")
    return type_string


class _Signal:
    """Wake every current waiter; waiters re-check their condition after waking."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    async def wait(self) -> None:
        event = self._event
        await event.wait()

    def notify_all(self) -> None:
        self._event.set()
        self._event = asyncio.Event()


class InProcessSubscription(Generic[E]):
    """A bounded per-subscriber queue. Created only by ``InProcessBus``."""

    def __init__(
        self,
        *,
        name: str,
        types: frozenset[str] | None,
        maxsize: int,
        policy: BackpressurePolicy,
        on_close: Callable[[str, object], None],
    ) -> None:
        self._name = name
        self._types = types
        self._maxsize = maxsize
        self._policy = policy
        self._on_close = on_close
        self._buffer: deque[EventBase] = deque()
        self._dropped = 0
        self._closed = False
        """Closed by the subscriber: no further deliveries, buffer discarded."""
        self._sealed = False
        """Closed by the bus: no further deliveries, buffer may still be drained."""
        self._signal = _Signal()

    @property
    def name(self) -> str:
        return self._name

    @property
    def policy(self) -> BackpressurePolicy:
        return self._policy

    @property
    def dropped(self) -> int:
        return self._dropped

    def matches(self, event_type: str) -> bool:
        return self._types is None or event_type in self._types

    def __aiter__(self) -> AsyncIterator[E]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[E]:
        while True:
            try:
                event = await self.get()
            except BusClosedError:
                return
            yield event

    async def get(self) -> E:
        while True:
            if self._buffer:
                event = self._buffer.popleft()
                self._signal.notify_all()
                # Only events whose type matched this subscription are ever enqueued.
                return cast(E, event)
            if self._closed or self._sealed:
                raise BusClosedError(f"subscription {self._name!r} is closed")
            await self._signal.wait()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._buffer.clear()
        self._on_close(self._name, self)
        self._signal.notify_all()

    @property
    def accepting(self) -> bool:
        """False once closed by the subscriber or sealed by the bus."""
        return not (self._closed or self._sealed)

    @property
    def closed(self) -> bool:
        """True once closed by the subscriber (not by the bus)."""
        return self._closed

    @property
    def sealed(self) -> bool:
        """True once sealed by the bus."""
        return self._sealed

    def has_room(self) -> bool:
        return len(self._buffer) < self._maxsize

    async def wait_for_change(self) -> None:
        """Wait until a consumer pops, or the subscription is closed or sealed."""
        await self._signal.wait()

    def append(self, event: EventBase) -> None:
        """Enqueue ``event`` synchronously; never awaits.

        Under ``DROP_OLDEST`` a full buffer discards its oldest event. Under ``BLOCK``
        the caller must have checked ``has_room`` first. A no-op if not accepting.
        """
        if not self.accepting:
            return
        if len(self._buffer) >= self._maxsize:
            if self._policy is not BackpressurePolicy.DROP_OLDEST:
                raise RuntimeError("append() on a full BLOCK subscription")
            self._buffer.popleft()
            self._dropped += 1
        self._buffer.append(event)
        self._signal.notify_all()

    def seal(self, *, drain: bool) -> None:
        """Called by the bus on close: stop deliveries and wake every waiter."""
        self._sealed = True
        if not drain:
            self._buffer.clear()
        self._signal.notify_all()


class InProcessBus:
    """Implements ``EventBus`` within one asyncio event loop."""

    def __init__(self, stall_warning_after: float = 5.0) -> None:
        if not stall_warning_after > 0:
            raise ValueError(f"stall_warning_after must be > 0, got {stall_warning_after}")
        self._subscriptions: dict[str, InProcessSubscription[EventBase]] = {}
        self._lock = asyncio.Lock()
        self._closed = False
        self._stall_warning_after = float(stall_warning_after)
        self._stalls = 0

    @property
    def stalls(self) -> int:
        """Number of stall warnings logged by blocked publishes."""
        return self._stalls

    async def publish(self, event: EventBase) -> None:
        if self._closed:
            raise BusClosedError("bus is closed")
        async with self._lock:
            if self._closed:
                raise BusClosedError("bus is closed")
            event_type = event.type
            targets = [sub for sub in self._subscriptions.values() if sub.matches(event_type)]
            # Phase 1: wait until every live BLOCK target has room. Room cannot shrink
            # while waiting, because only the lock holder appends.
            loop = asyncio.get_running_loop()
            deadline: float | None = None
            while True:
                if self._closed:
                    raise BusClosedError("bus closed while publishing")
                full: list[InProcessSubscription[EventBase]] = []
                for sub in targets:
                    if sub.policy is not BackpressurePolicy.BLOCK or sub.closed:
                        continue
                    if sub.sealed:
                        raise BusClosedError("bus closed while publishing")
                    if not sub.has_room():
                        full.append(sub)
                if not full:
                    break
                now = loop.time()
                if deadline is None:
                    deadline = now + self._stall_warning_after
                elif now >= deadline:
                    self._warn_stall(event_type, full)
                    deadline = now + self._stall_warning_after
                # A timed wait on the signal: on timeout only this waiter is cancelled,
                # the signal itself is untouched, and state is re-checked either way.
                try:
                    async with asyncio.timeout(deadline - now):
                        await full[0].wait_for_change()
                except TimeoutError:
                    pass
            # Phase 2: deliver to every target with no await in between.
            for sub in targets:
                sub.append(event)

    def _warn_stall(self, event_type: str, full: list[InProcessSubscription[EventBase]]) -> None:
        self._stalls += 1
        _log.warning(
            "publish of %s blocked for over %.3gs; full BLOCK subscription(s): %s",
            event_type,
            self._stall_warning_after,
            ", ".join(sub.name for sub in full),
        )

    def subscribe(
        self,
        *event_types: type[E],
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[E]:
        if not event_types:
            raise ValueError("subscribe() needs at least one event type")
        types = frozenset(_registered_type(cls) for cls in event_types)
        sub = self._register(name=name, types=types, maxsize=maxsize, policy=policy)
        # Routing is by exact ``type`` string, so this queue only ever holds ``E`` instances.
        return cast(Subscription[E], sub)

    def subscribe_all(
        self,
        *,
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[EventBase]:
        return self._register(name=name, types=None, maxsize=maxsize, policy=policy)

    def _register(
        self,
        *,
        name: str,
        types: frozenset[str] | None,
        maxsize: int,
        policy: BackpressurePolicy,
    ) -> InProcessSubscription[EventBase]:
        if self._closed:
            raise BusClosedError("bus is closed")
        if maxsize < 1:
            raise ValueError(f"maxsize must be >= 1, got {maxsize}")
        if name in self._subscriptions:
            raise ValueError(f"duplicate subscription name {name!r}")
        sub: InProcessSubscription[EventBase] = InProcessSubscription(
            name=name,
            types=types,
            maxsize=maxsize,
            policy=BackpressurePolicy(policy),
            on_close=self._unregister,
        )
        self._subscriptions[name] = sub
        return sub

    def _unregister(self, name: str, sub: object) -> None:
        if self._subscriptions.get(name) is sub:
            del self._subscriptions[name]

    async def close(self, *, drain: bool = True) -> None:
        """Close the bus and seal every subscription.

        With ``drain=True`` consumers may still read already-queued events; with
        ``drain=False`` queued events are discarded. Publishers blocked on room raise
        ``BusClosedError`` and deliver to no subscriber.

        A second ``close()`` call is a no-op whatever its ``drain`` argument, so
        ``close(drain=True)`` followed by ``close(drain=False)`` does not escalate to
        discarding queued events.
        """
        if self._closed:
            return
        self._closed = True
        subs = tuple(self._subscriptions.values())
        self._subscriptions.clear()
        for sub in subs:
            sub.seal(drain=drain)
