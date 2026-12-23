"""Live quote source over market-data events (plan docs/plans/phase4-paper.md, E1)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from polymake.contracts.venue import NoQuote, Quote
from polymake.events.base import EventBase
from polymake.events.feed import FeedReason, FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.primitives import Component
from polymake.execution.venues.live import LiveQuoteSource
from tests.conftest import (
    RUN1,
    T0,
    FixedClock,
    make_band_delta,
    make_band_snapshot,
    make_discovered,
    make_trade,
)

D = Decimal
MIN = timedelta(minutes=1)
AT = T0 + 30 * MIN


def resync(ts: datetime, token_id: str) -> FeedStatus:
    return FeedStatus(
        event_id=UUID(int=500),
        ts=ts,
        source=Component.MARKETDATA,
        payload=FeedStatusPayload(
            run_id=RUN1,
            kind=FeedStatusKind.RESYNC_REQUESTED,
            connection_id="s1.c1",
            token_ids=(token_id,),
            reason=FeedReason.SEQ_GAP,
        ),
    )


def status(
    ts: datetime, kind: FeedStatusKind, reason: FeedReason | None = None, token_id: str = "tokA"
) -> FeedStatus:
    scoped = kind not in (FeedStatusKind.STARTED, FeedStatusKind.STOPPED)
    return FeedStatus(
        ts=ts,
        source=Component.MARKETDATA,
        payload=FeedStatusPayload(
            run_id=RUN1,
            kind=kind,
            connection_id="s1.c1" if scoped else None,
            token_ids=(token_id,) if scoped else (),
            reason=reason,
        ),
    )


def best(quote: Quote | NoQuote) -> tuple[str, Decimal, Decimal] | str:
    if isinstance(quote, NoQuote):
        return quote.reason
    return (quote.source, quote.bids[-1].price, quote.asks[-1].price)


async def feed(src: LiveQuoteSource, *events: EventBase) -> None:
    for e in events:
        assert await src.handle(e) == ()


OWN = ("own_book", D("0.5"), D("0.52"))
SNAP = make_band_snapshot(ts=AT - 4 * MIN)
SNAP_B = make_band_snapshot(ts=AT - 4 * MIN, token_id="tokB")


@pytest.mark.parametrize(
    ("events", "at", "expected"),
    [
        ([SNAP], AT, OWN),
        (
            [SNAP, make_band_delta(ts=AT - 2 * MIN, changes=(("BUY", "0.51", "10"),))],
            AT,
            ("own_book", D("0.51"), D("0.52")),
        ),
        # The binary sibling's complement: bids 1 - asks, asks 1 - bids.
        ([make_discovered(), SNAP_B], AT, ("sibling_book", D("0.48"), D("0.50"))),
        ([SNAP_B], AT, "no_book"),
        ([], AT, "no_book"),
        # A breaking status naming the token voids its book until the next snapshot.
        ([SNAP, resync(AT - 3 * MIN, "tokA")], AT, "no_book"),
        (
            [SNAP, resync(AT - 3 * MIN, "tokA"), make_band_snapshot(ts=AT - MIN, local_seq=2)],
            AT,
            OWN,
        ),
        ([SNAP, resync(AT - 3 * MIN, "tokC")], AT, OWN),
        # Liveness: the newest market-data event of any kind must be within 5 minutes.
        ([SNAP], AT + 2 * MIN, "no_book"),
        ([SNAP, make_trade(ts=AT, token_id="tokZ")], AT + 2 * MIN, OWN),
        # Only books in the last 2 hours count, as in the backtest.
        ([SNAP, make_trade(ts=AT + 2 * 60 * MIN)], AT + 2 * 60 * MIN, "no_book"),
    ],
)
async def test_quote_reads_books_like_the_backtest(
    events: list[EventBase], at: datetime, expected: tuple[str, Decimal, Decimal] | str
) -> None:
    src = LiveQuoteSource(FixedClock(at))
    await feed(src, *events)
    assert best(await src.quote("tokA", at)) == expected


async def test_expected_token_waits_for_its_first_snapshot() -> None:
    src = LiveQuoteSource(FixedClock(AT))
    src.expect(["tokA", "tokB"])
    task = asyncio.create_task(src.quote("tokA", AT))
    await asyncio.sleep(0)
    assert not task.done()
    await feed(src, make_band_snapshot(ts=AT))  # at AT itself: quoted just after it
    assert best(await task) == OWN


@pytest.mark.parametrize(
    ("events", "expected"),
    [([], "no_book"), ([make_discovered(), SNAP_B], ("sibling_book", D("0.48"), D("0.50")))],
)
async def test_expected_token_without_a_snapshot_times_out_once(
    events: list[EventBase], expected: tuple[str, Decimal, Decimal] | str
) -> None:
    src = LiveQuoteSource(FixedClock(AT), first_book_wait=timedelta(milliseconds=20))
    await feed(src, *events)
    src.expect(["tokA"])
    assert best(await src.quote("tokA", AT)) == expected
    async with asyncio.timeout(0.01):  # no second wait
        assert best(await src.quote("tokA", AT)) == expected


K = FeedStatusKind
CONNECTED = status(AT - 5 * MIN, K.CONNECTED)
QUIET = AT + 60 * MIN  # an hour with no market-data event at all


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([CONNECTED, SNAP], OWN),  # connected and quiet: still quotes
        ([status(AT - 5 * MIN, K.SUBSCRIBED), SNAP], OWN),
        # the connection closed (naming another token, so tokA's book itself stays valid)
        ([CONNECTED, SNAP, status(AT, K.DISCONNECTED, FeedReason.ERROR, "tokZ")], "no_book"),
        ([SNAP], "no_book"),  # never connected: the newest-event rule
    ],
)
async def test_an_open_connection_keeps_a_quiet_book_alive(
    events: list[EventBase], expected: tuple[str, Decimal, Decimal] | str
) -> None:
    src = LiveQuoteSource(FixedClock(QUIET))
    await feed(src, *events)
    assert best(await src.quote("tokA", QUIET)) == expected
