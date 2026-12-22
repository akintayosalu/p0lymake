"""Simulated paper venue: crosses the recorded book as known strictly before the order.

The order's time is the injected clock's ``now()``; the replay sets the clock to the
dispatched event's ``ts`` so a fill never reads a book after its own time. Orders fill
at once against the quote (partially if the book is thin) and nothing rests.

Plan: docs/plans/phase3-signals.md step E1.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from polymake.contracts.clock import Clock
from polymake.contracts.venue import (
    Fill,
    NoQuote,
    OrderAck,
    OrderRequest,
    Quote,
    QuoteSource,
    VenueMode,
)
from polymake.events.book import BandEvent, book_at, complement
from polymake.events.feed import FeedStatus
from polymake.events.primitives import Side

__all__ = ["LIVENESS_WINDOW", "SimulatedVenue", "quote_from", "walk"]

LIVENESS_WINDOW: Final = timedelta(minutes=5)
"""The recorder counts as alive at ``at`` if it wrote any event in ``[at - 5 min, at)``."""


def quote_from(
    own_band: Iterable[BandEvent],
    sibling_band: Iterable[BandEvent],
    *,
    at: datetime,
    feed_events: Sequence[FeedStatus],
    recorder_alive_at: datetime | None,
) -> Quote | NoQuote:
    """The own token's book at ``at``, else the complement of its binary sibling's.

    ``recorder_alive_at`` is the latest ``ts`` of any recording-run event before ``at``.
    """
    if recorder_alive_at is None or recorder_alive_at < at - LIVENESS_WINDOW:
        return NoQuote("no_book")
    if (own := book_at(own_band, at=at, feed_events=feed_events)) is not None:
        return Quote(bids=own.bids(), asks=own.asks(), source="own_book")
    if (sibling := book_at(sibling_band, at=at, feed_events=feed_events)) is not None:
        bids, asks = complement(sibling)
        return Quote(bids=bids, asks=asks, source="sibling_book")
    return NoQuote("no_book")


def walk(quote: Quote, side: Side, size: Decimal, limit: Decimal) -> tuple[Fill, ...]:
    """Take the opposite side best first while its price is within ``limit``."""
    buy = side is Side.BUY
    fills: list[Fill] = []
    remaining = size
    for level in reversed(quote.asks if buy else quote.bids):
        within = level.price <= limit if buy else level.price >= limit
        if remaining <= 0 or not within:
            break
        take = min(remaining, level.size)
        fills.append(Fill(price=level.price, size=take))
        remaining -= take
    return tuple(fills)


class SimulatedVenue:
    def __init__(self, quotes: QuoteSource, clock: Clock) -> None:
        self._quotes = quotes
        self._clock = clock

    @property
    def name(self) -> str:
        return "simulated"

    @property
    def mode(self) -> VenueMode:
        return VenueMode.PAPER

    async def place_order(self, request: OrderRequest) -> OrderAck:
        quote = await self._quotes.quote(request.venue_market_ref, self._clock.now())
        venue_order_id = f"sim-{request.client_order_id}"
        if isinstance(quote, NoQuote):
            return _rejected(request, venue_order_id, quote.reason)
        fills = walk(quote, request.side, request.size, request.price)
        if not fills:
            return _rejected(request, venue_order_id, "no_liquidity")
        filled = sum((f.size for f in fills), Decimal(0))
        return OrderAck(
            client_order_id=request.client_order_id,
            venue_order_id=venue_order_id,
            status="filled" if filled == request.size else "partially_filled",
            fills=fills,
            quote_source=quote.source,
        )

    async def cancel_order(self, venue_order_id: str) -> None:
        raise KeyError(f"{venue_order_id}: the simulated venue never rests an order")

    async def open_orders(self) -> Sequence[OrderAck]:
        return ()


def _rejected(request: OrderRequest, venue_order_id: str, reason: str) -> OrderAck:
    return OrderAck(
        client_order_id=request.client_order_id,
        venue_order_id=venue_order_id,
        status="rejected",
        reason=reason,
    )
