"""Event bus contract (stable). Plan: docs/plans/phase1-foundation.md section 2.5, O3.

Delivery is pull-based: the bus never runs subscriber code.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from enum import StrEnum
from typing import Protocol, TypeVar

from polymake.events.base import EventBase

__all__ = ["BackpressurePolicy", "BusClosedError", "EventBus", "Subscription"]

E = TypeVar("E", bound=EventBase)
E_co = TypeVar("E_co", bound=EventBase, covariant=True)


class BackpressurePolicy(StrEnum):
    """What a publisher does when a subscriber's queue is full (O3)."""

    BLOCK = "block"
    """Default: the publisher waits for space."""
    DROP_OLDEST = "drop_oldest"
    """Opt-in: the oldest queued event is dropped and counted in ``dropped``."""


class BusClosedError(RuntimeError):
    """Raised by ``get``/``publish`` once the bus or subscription is closed and drained."""


class Subscription(Protocol[E_co]):
    """A bounded per-subscriber queue of events."""

    @property
    def name(self) -> str: ...

    @property
    def policy(self) -> BackpressurePolicy: ...

    @property
    def dropped(self) -> int:
        """Events dropped under ``DROP_OLDEST`` (always 0 under ``BLOCK``)."""
        ...

    def __aiter__(self) -> AsyncIterator[E_co]: ...

    async def get(self) -> E_co: ...

    async def close(self) -> None:
        """Stop receiving. Idempotent."""
        ...


class EventBus(Protocol):
    """In-process (later networked) publish/subscribe of typed events."""

    async def publish(self, event: EventBase) -> None: ...

    def subscribe(
        self,
        *event_types: type[E],
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[E]:
        """Subscribe to events whose ``type`` matches one of ``event_types`` exactly."""
        ...

    def subscribe_all(
        self,
        *,
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[EventBase]:
        """Subscribe to every event type."""
        ...

    async def close(self, *, drain: bool = True) -> None: ...
