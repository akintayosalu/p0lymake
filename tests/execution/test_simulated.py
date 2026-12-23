"""E1: simulated venue, recorded quotes and OMS (plan docs/plans/phase3-signals.md, E1)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from polymake.contracts.venue import (
    NoQuote,
    OrderAck,
    OrderRequest,
    Quote,
    VenueMode,
)
from polymake.events.book import BandEvent, PriceLevel
from polymake.events.order import (
    ExitPlan,
    OrderFilled,
    OrderIntent,
    OrderIntentPayload,
    OrderRejected,
)
from polymake.events.primitives import Component, Side
from polymake.execution.oms import Oms
from polymake.execution.venues.simulated import SimulatedVenue, quote_from
from tests.conftest import T0, FixedClock, make_band_snapshot

D = Decimal
MIN = timedelta(minutes=1)


def levels(*pairs: tuple[str, str]) -> tuple[PriceLevel, ...]:
    return tuple(PriceLevel(price=D(p), size=D(s)) for p, s in pairs)


class StaticQuotes:
    def __init__(self, quote: Quote | NoQuote) -> None:
        self._quote = quote
        self.calls: list[tuple[str, datetime]] = []

    async def quote(self, token_id: str, at: datetime) -> Quote | NoQuote:
        self.calls.append((token_id, at))
        return self._quote


ASKS = Quote(bids=(), asks=levels(("0.50", "300"), ("0.49", "100")), source="own_book")
BIDS = Quote(bids=levels(("0.46", "100"), ("0.47", "100")), asks=(), source="sibling_book")


def request(side: Side, size: str, limit: str) -> OrderRequest:
    return OrderRequest(
        client_order_id="c1",
        venue_market_ref="tokA",
        side=side,
        price=D(limit),
        size=D(size),
    )


@pytest.mark.parametrize(
    ("quote", "side", "size", "limit", "fills", "reason"),
    [
        (ASKS, Side.BUY, "250", "0.50", [("0.49", "100"), ("0.50", "150")], None),
        (ASKS, Side.BUY, "250", "0.49", [("0.49", "100")], None),
        (ASKS, Side.BUY, "250", "0.48", [], "no_liquidity"),
        (BIDS, Side.SELL, "150", "0", [("0.47", "100"), ("0.46", "50")], None),
        (BIDS, Side.SELL, "150", "0.48", [], "no_liquidity"),
        (NoQuote("no_book"), Side.BUY, "250", "0.50", [], "no_book"),
        (NoQuote("retention"), Side.BUY, "250", "0.50", [], "retention"),
    ],
)
async def test_venue_walks_the_book_up_to_the_limit(
    quote: Quote | NoQuote,
    side: Side,
    size: str,
    limit: str,
    fills: list[tuple[str, str]],
    reason: str | None,
) -> None:
    venue = SimulatedVenue(StaticQuotes(quote), FixedClock(T0))
    ack = await venue.place_order(request(side, size, limit))
    assert [(f.price, f.size) for f in ack.fills] == [(D(p), D(s)) for p, s in fills]
    assert ack.reason == reason
    assert ack.quote_source == (quote.source if fills and isinstance(quote, Quote) else None)
    assert await venue.open_orders() == ()


async def test_venue_quotes_at_the_clock_time() -> None:
    quotes = StaticQuotes(ASKS)
    venue = SimulatedVenue(quotes, FixedClock(T0 + MIN))
    assert (venue.name, venue.mode) == ("simulated", VenueMode.PAPER)
    await venue.place_order(request(Side.BUY, "1", "0.50"))
    assert quotes.calls == [("tokA", T0 + MIN)]


AT = T0 + 30 * MIN
SIBLING = make_band_snapshot(
    ts=AT - 10 * MIN, token_id="tokB", bids=(("0.51", "80"),), asks=(("0.53", "40"),)
)
OWN = make_band_snapshot(ts=AT - 10 * MIN, bids=(("0.40", "10"),), asks=(("0.45", "20"),))


@pytest.mark.parametrize(
    ("own", "alive_at", "expected"),
    [
        (
            [],
            AT - MIN,
            Quote(bids=levels(("0.47", "40")), asks=levels(("0.49", "80")), source="sibling_book"),
        ),
        (
            [OWN],
            AT - MIN,
            Quote(bids=levels(("0.40", "10")), asks=levels(("0.45", "20")), source="own_book"),
        ),
        ([], AT - 6 * MIN, NoQuote("no_book")),
        ([OWN], None, NoQuote("no_book")),
    ],
)
def test_quote_from_own_then_sibling_while_recorder_alive(
    own: list[BandEvent], alive_at: datetime | None, expected: Quote | NoQuote
) -> None:
    got = quote_from(own, [SIBLING], at=AT, feed_events=[], recorder_alive_at=alive_at)
    assert got == expected


def test_quote_from_without_any_book_is_no_book() -> None:
    assert quote_from([], [], at=AT, feed_events=[], recorder_alive_at=AT) == NoQuote("no_book")


class LiveVenue:
    name = "fake-live"
    mode = VenueMode.LIVE

    async def place_order(self, request: OrderRequest) -> OrderAck:
        raise AssertionError("never called")

    async def cancel_order(self, venue_order_id: str) -> None: ...

    async def open_orders(self) -> Sequence[OrderAck]:
        return ()


def test_oms_refuses_a_live_venue() -> None:
    with pytest.raises(ValueError, match="paper"):
        Oms(LiveVenue())


def intent(size: str = "250") -> OrderIntent:
    return OrderIntent(
        event_id=UUID(int=22),
        ts=AT,
        source=Component.STRATEGY,
        causation_id=UUID(int=21),
        payload=OrderIntentPayload(
            purpose="entry",
            reason="entry",
            portfolio="p1",
            strategy_id="fixed",
            strategy_version="1",
            token_id="tokA",
            condition_id="0xcond1",
            side=Side.BUY,
            size=D(size),
            limit_price=D("0.50"),
            exit_plan=ExitPlan(exit_at=None),
            closes=None,
        ),
    )


async def test_oms_emits_filled_with_intent_time_and_causation() -> None:
    oms = Oms(SimulatedVenue(StaticQuotes(ASKS), FixedClock(AT)))
    assert oms.accepts == (OrderIntent,)
    [out] = await oms.handle(intent())
    assert isinstance(out, OrderFilled)
    assert (out.ts, out.causation_id, out.source) == (AT, UUID(int=22), Component.EXECUTION)
    p = out.payload
    assert (p.intent_id, p.venue, p.token_id, p.side) == (
        UUID(int=22),
        "simulated",
        "tokA",
        Side.BUY,
    )
    assert (p.requested_size, p.filled_size, p.quote_source) == (D("250"), D("250"), "own_book")


async def test_oms_emits_rejected_with_the_venue_reason() -> None:
    oms = Oms(SimulatedVenue(StaticQuotes(NoQuote("retention")), FixedClock(AT)))
    [out] = await oms.handle(intent())
    assert isinstance(out, OrderRejected)
    assert (out.ts, out.causation_id) == (AT, UUID(int=22))
    assert (out.payload.intent_id, out.payload.reason) == (UUID(int=22), "retention")
