"""C2: `book_at` and `complement` (plan docs/plans/phase3-signals.md, C2 criteria 3 to 5)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polymake.events.book import (
    BandBook,
    BandDelta,
    BandDeltaPayload,
    BandEvent,
    BandSnapshot,
    BandSnapshotPayload,
    PriceLevel,
    book_at,
    complement,
)
from polymake.events.feed import FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.primitives import Component

D = Decimal
GOLDEN = Path(__file__).parents[1] / "fixtures/events/golden"
T = datetime(2026, 11, 27, 20, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)


def _payload(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / name).read_text().splitlines()[0])["payload"]


def snap(ts: datetime, *, bids: list[str], asks: list[str], seq: int = 1) -> BandSnapshot:
    p = _payload("book.band_snapshot.json")
    p.update(
        token_id="tokA",
        local_seq=seq,
        bids=[{"price": b, "size": "100"} for b in bids],
        asks=[{"price": a, "size": "50"} for a in asks],
    )
    return BandSnapshot.create(ts, BandSnapshotPayload.model_validate(p))


def ask_moved(ts: datetime, *, frm: str, to: str, seq: int) -> BandDelta:
    p = _payload("book.band_delta.json")
    p.update(
        token_id="tokA",
        local_seq=seq,
        changes=[
            {"side": "SELL", "price": frm, "size": "0"},
            {"side": "SELL", "price": to, "size": "50"},
        ],
        entered=[],
    )
    p.pop("best_bid", None)
    p.pop("best_ask", None)
    return BandDelta.create(ts, BandDeltaPayload.model_validate(p))


def status(ts: datetime, kind: FeedStatusKind) -> FeedStatus:
    scoped = kind not in (FeedStatusKind.STARTED, FeedStatusKind.STOPPED)
    reason = {
        FeedStatusKind.RESYNC_REQUESTED: "seq_gap",
        FeedStatusKind.UNSUBSCRIBED: "lifecycle",
        FeedStatusKind.DISCONNECTED: "error",
    }.get(kind)
    payload = FeedStatusPayload.model_validate(
        {
            "run_id": "00000000-0000-0000-0000-000000000064",
            "kind": kind,
            "connection_id": "s1.c1" if scoped else None,
            "token_ids": ["tokA"] if scoped else [],
            "reason": reason,
        }
    )
    return FeedStatus(ts=ts, source=Component.MARKETDATA, payload=payload)


BASE = snap(T - 12 * MIN, bids=["0.47"], asks=["0.49"])


def test_deltas_before_t_apply_and_a_delta_at_t_is_ignored() -> None:
    band: list[BandEvent] = [
        BASE,
        ask_moved(T - MIN, frm="0.49", to="0.5", seq=2),
        ask_moved(T, frm="0.5", to="0.51", seq=3),
    ]
    book = book_at(band, at=T, feed_events=())
    assert book is not None
    assert (book.best_bid(), book.best_ask()) == (D("0.47"), D("0.5"))


@pytest.mark.parametrize(
    ("band", "feed", "best_ask"),
    [
        pytest.param([BASE], [status(T - 5 * MIN, FeedStatusKind.DISCONNECTED)], None, id="disc"),
        pytest.param([BASE], [status(T - 5 * MIN, FeedStatusKind.RESYNC_REQUESTED)], None, id="rs"),
        pytest.param([BASE], [status(T - 5 * MIN, FeedStatusKind.STOPPED)], None, id="stop"),
        pytest.param([BASE], [status(T, FeedStatusKind.DISCONNECTED)], "0.49", id="status-at-t"),
        pytest.param(
            [BASE, ask_moved(T - MIN, frm="0.49", to="0.5", seq=3)], [], None, id="seq-gap"
        ),
        pytest.param(
            [snap(T - timedelta(hours=2, seconds=1), bids=["0.47"], asks=["0.49"])],
            [],
            None,
            id="snapshot-too-old",
        ),
        pytest.param(
            [snap(T - timedelta(hours=2), bids=["0.47"], asks=["0.49"])], [], "0.49", id="2h-edge"
        ),
        pytest.param([ask_moved(T - MIN, frm="0.49", to="0.5", seq=2)], [], None, id="no-snap"),
    ],
)
def test_cf21_breaks_and_lookback(
    band: list[BandEvent], feed: list[FeedStatus], best_ask: str | None
) -> None:
    book = book_at(band, at=T, feed_events=feed)
    got = None if book is None else book.best_ask()
    assert got == (None if best_ask is None else D(best_ask))


def test_complement_flips_prices_and_swaps_sides() -> None:
    book = BandBook()
    book.apply(snap(T - MIN, bids=["0.47"], asks=["0.49"]))
    bids, asks = complement(book)
    assert bids == (PriceLevel(price=D("0.51"), size=D("50")),)
    assert asks == (PriceLevel(price=D("0.53"), size=D("100")),)


def test_complement_keeps_best_last_ordering() -> None:
    book = BandBook()
    book.apply(snap(T - MIN, bids=["0.45", "0.47"], asks=["0.52", "0.49"]))
    bids, asks = complement(book)
    assert [lv.price for lv in bids] == [D("0.48"), D("0.51")]
    assert [lv.price for lv in asks] == [D("0.55"), D("0.53")]
