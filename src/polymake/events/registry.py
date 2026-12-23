"""Event type registry and the canonical JSON codec.

Plan: docs/plans/phase1-foundation.md section 2.4 (decisions O7, O10);
docs/plans/phase1-marketdata.md section 2.3; docs/plans/phase1-book-storage.md section 2.3;
docs/plans/phase2-wallets.md section 2.1; docs/plans/phase3-signals.md sections 2.1 and 2.2;
docs/plans/phase4-paper.md section 2 (``clock.tick`` is deliberately not registered).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Final

from pydantic import Field, TypeAdapter, ValidationError

from polymake.events.base import EventBase
from polymake.events.book import BandDelta, BandSnapshot
from polymake.events.feed import FeedStatus
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.marketdata import TickSizeChanged, TradeObserved
from polymake.events.order import OrderFilled, OrderIntent, OrderRejected
from polymake.events.position import PositionSettled
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal, WalletTradeSeen
from polymake.events.wallet import (
    ClosesResolved,
    SmartWalletSet,
    WalletPositionsFetched,
    WalletTradesFetched,
)

__all__ = [
    "EVENT_TYPES",
    "AnyEvent",
    "UnknownEventTypeError",
    "dump_event",
    "event_type_of",
    "parse_event",
]

AnyEvent = Annotated[
    MarketDiscovered
    | MarketLifecycleChanged
    | BandSnapshot
    | BandDelta
    | TradeObserved
    | FeedStatus
    | TickSizeChanged
    | WalletPositionsFetched
    | WalletTradesFetched
    | ClosesResolved
    | SmartWalletSet
    | WalletTradeSeen
    | SmartFlowSignal
    | OrderIntent
    | OrderFilled
    | OrderRejected
    | RiskDecision
    | PositionSettled,
    Field(discriminator="type"),
]
"""Discriminated union (on ``type``) of every defined event class."""


class UnknownEventTypeError(ValueError):
    """Raised by ``parse_event`` for a ``type`` that is not in ``EVENT_TYPES``."""


def event_type_of(cls: type[EventBase]) -> str:
    """The ``type`` discriminator string of an event class."""
    default = cls.model_fields["type"].default
    if not isinstance(default, str):
        raise TypeError(f"{cls.__name__} does not define a default 'type' string")
    return default


_EVENT_CLASSES: Final[tuple[type[EventBase], ...]] = (
    MarketDiscovered,
    MarketLifecycleChanged,
    BandSnapshot,
    BandDelta,
    TradeObserved,
    FeedStatus,
    TickSizeChanged,
    WalletPositionsFetched,
    WalletTradesFetched,
    ClosesResolved,
    SmartWalletSet,
    WalletTradeSeen,
    SmartFlowSignal,
    OrderIntent,
    OrderFilled,
    OrderRejected,
    RiskDecision,
    PositionSettled,
)

EVENT_TYPES: Final[Mapping[str, type[EventBase]]] = MappingProxyType(
    {event_type_of(cls): cls for cls in _EVENT_CLASSES}
)
"""Read-only map from ``type`` string to event class."""

_ADAPTER: Final[TypeAdapter[AnyEvent]] = TypeAdapter(AnyEvent)


def parse_event(data: str | bytes) -> EventBase:
    """Parse one event from JSON.

    Raises ``UnknownEventTypeError`` for an unknown ``type``, and
    ``ValidationError`` for a bad body or a wrong ``schema_version``.
    """
    try:
        return _ADAPTER.validate_json(data)
    except ValidationError as exc:
        for err in exc.errors():
            if err["type"] == "union_tag_invalid" and err["loc"] == ():
                tag = err.get("ctx", {}).get("tag")
                raise UnknownEventTypeError(f"unknown event type: {tag!r}") from exc
        raise


def dump_event(event: EventBase) -> str:
    """Canonical compact JSON for an event.

    Keys are sorted at every level, separators carry no spaces, ``None`` fields are
    kept as ``null``, Decimals are strings, and datetimes are ISO 8601 UTC with a
    fixed-width ``.ffffff+00:00`` suffix. Events with identical field representations
    dump to identical strings (the store relies on this to detect conflicting
    duplicates, O7). Decimal exponent and trailing zeros are significant, so
    ``Decimal("0.5")`` and ``Decimal("0.50")`` dump differently; signed zero is
    normalised, so ``-0.00`` dumps as ``"0.00"``.
    """
    return json.dumps(
        event.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
