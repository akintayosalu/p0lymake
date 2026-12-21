"""PROVISIONAL: venue contract, to be finalised in Phases 4/5 (strategy/paper, Polymarket US).

Plans: docs/plans/phase1-foundation.md section 2.5, docs/plans/phase3-signals.md section 2.4.
No implementation may live outside ``polymake.execution`` (hard rule 5).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from polymake.events.book import PriceLevel
from polymake.events.order import FillLevel
from polymake.events.primitives import PositiveSize, Price, Side

__all__ = [
    "Fill",
    "NoQuote",
    "OrderAck",
    "OrderRequest",
    "Quote",
    "QuoteSource",
    "Venue",
    "VenueMode",
]

Fill = FillLevel


class VenueMode(StrEnum):
    PAPER = "paper"
    LIVE = "live"


class OrderRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    client_order_id: str
    venue_market_ref: str
    side: Side
    price: Price
    size: PositiveSize


class OrderAck(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    client_order_id: str
    venue_order_id: str
    status: str
    fills: tuple[Fill, ...] = ()
    reason: str | None = None
    quote_source: Literal["own_book", "sibling_book"] | None = None


@dataclass(frozen=True)
class Quote:
    """A book to fill against; each side is ordered best last."""

    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]
    source: Literal["own_book", "sibling_book"]


@dataclass(frozen=True)
class NoQuote:
    """Why there is no book: none known (``no_book``) or older than retention."""

    reason: Literal["no_book", "retention"]


class QuoteSource(Protocol):
    async def quote(self, token_id: str, at: datetime) -> Quote | NoQuote:
        """The book for ``token_id`` as known just before ``at``."""
        ...


class Venue(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def mode(self) -> VenueMode: ...

    async def place_order(self, request: OrderRequest) -> OrderAck: ...

    async def cancel_order(self, venue_order_id: str) -> None: ...

    async def open_orders(self) -> Sequence[OrderAck]: ...
