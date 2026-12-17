"""S11b: kickoffs and closes (plan docs/plans/phase2-wallets.md, S11 and S11b, criteria 1 to 6).

Band events are copies of the golden ``book.band_snapshot`` / ``book.band_delta`` payloads
with overrides; market events are copies of the golden ``market.*`` files. K = T0.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polymake.events.base import EventBase
from polymake.events.book import (
    BandDelta,
    BandDeltaPayload,
    BandSnapshot,
    BandSnapshotPayload,
)
from polymake.events.feed import FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.primitives import Component, Side
from polymake.events.wallet import (
    ClosesResolved,
    ClosesResolvedPayload,
    TokenClose,
    WalletTrade,
    WalletTradesFetched,
    WalletTradesPayload,
)
from polymake.wallets.closes import (
    Kickoff,
    band_mid,
    kickoffs_from,
    resolve_close,
    tokens_to_resolve,
    trade_close,
)
from polymake.wallets.history import fold

D = Decimal
GOLDEN = Path(__file__).parents[1] / "fixtures/events/golden"
K = datetime(2026, 11, 27, 20, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)
COND = "0xcond1"
W = "0x" + "1" * 40
ALIVE = K - MIN


def _golden(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / name).read_text().splitlines()[0])


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="microseconds")


def discovered(start: datetime | None, ts: datetime) -> MarketDiscovered:
    d = _golden("market.discovered.json")
    d["ts"] = _iso(ts)
    d["payload"]["market"]["game_start_at"] = None if start is None else _iso(start)
    return MarketDiscovered.model_validate(d)


def lifecycle(new_start: datetime | None, ts: datetime) -> MarketLifecycleChanged:
    d = _golden("market.lifecycle_changed.kickoff_moved.json")
    d["ts"] = _iso(ts)
    d["payload"]["new_game_start_at"] = None if new_start is None else _iso(new_start)
    return MarketLifecycleChanged.model_validate(d)


def snap(
    ts: datetime,
    *,
    bids: list[str],
    asks: list[str],
    token: str = "tokA",
    seq: int = 1,
) -> BandSnapshot:
    p = _golden("book.band_snapshot.json")["payload"]
    p.update(
        token_id=token,
        local_seq=seq,
        bids=[{"price": b, "size": "100"} for b in bids],
        asks=[{"price": a, "size": "100"} for a in asks],
    )
    return BandSnapshot.create(ts, BandSnapshotPayload.model_validate(p))


def delta(
    ts: datetime,
    *,
    changes: list[tuple[str, str, str]],
    token: str = "tokA",
    seq: int = 2,
) -> BandDelta:
    p = _golden("book.band_delta.json")["payload"]
    p.update(
        token_id=token,
        local_seq=seq,
        changes=[{"side": s, "price": pr, "size": sz} for s, pr, sz in changes],
        entered=[],
    )
    p.pop("best_bid", None)
    p.pop("best_ask", None)
    return BandDelta.create(ts, BandDeltaPayload.model_validate(p))


def trade(at: datetime, price: str, token: str = "tokA") -> WalletTrade:
    return WalletTrade(
        token_id=token,
        condition_id=COND,
        outcome_index=0,
        side=Side.BUY,
        price=D(price),
        size=D(10),
        at=at,
        event_slug="epl-ars-che",
        tx_hash=f"0x{at.timestamp():.0f}",
    )


def trades_event(ts: datetime, *trades: WalletTrade) -> WalletTradesFetched:
    return WalletTradesFetched(
        ts=ts,
        source=Component.WALLETS,
        payload=WalletTradesPayload(wallet=W, since=None, capped=False, trades=trades),
    )


def test_1_latest_kickoff_wins_and_unknown_removes() -> None:
    t0 = K - timedelta(days=1)
    t2 = K + timedelta(hours=2)
    events: list[EventBase] = [discovered(K, t0), lifecycle(t2, t0 + MIN)]
    got = kickoffs_from(events)
    assert got[COND].kickoff_at == t2
    assert set(got[COND].token_ids) == {"tokA", "tokB"}
    events.append(lifecycle(None, t0 + 2 * MIN))
    assert COND not in kickoffs_from(events)


def test_1b_plain_lifecycle_keeps_kickoff_and_undiscovered_is_ignored() -> None:
    t0 = K - timedelta(days=1)
    plain = _golden("market.lifecycle_changed.suspended.json")
    plain["ts"] = _iso(t0 + MIN)
    other = _golden("market.lifecycle_changed.kickoff_moved.json")
    other["ts"] = _iso(t0 + MIN)
    other["payload"]["condition_id"] = "0xnever"
    events: list[EventBase] = [
        discovered(K, t0),
        MarketLifecycleChanged.model_validate(plain),
        MarketLifecycleChanged.model_validate(other),
    ]
    got = kickoffs_from(events)
    assert set(got) == {COND}
    assert got[COND].kickoff_at == K


def test_2_band_mid_uses_window_and_ignores_events_at_or_after_kickoff() -> None:
    s = snap(K - 12 * MIN, bids=["0.47"], asks=["0.49"])
    d1 = delta(K - MIN, changes=[("SELL", "0.49", "0"), ("SELL", "0.5", "100")], seq=2)
    d_at_k = delta(K, changes=[("BUY", "0.48", "100")], seq=3)
    assert band_mid([s, d1, d_at_k], kickoff=K, feed_events=()) == D("0.485")


def test_3_no_snapshot_or_no_asks_gives_none() -> None:
    d = delta(K - 5 * MIN, changes=[("BUY", "0.47", "100")])
    assert band_mid([d], kickoff=K, feed_events=()) is None
    s = snap(K - 12 * MIN, bids=["0.47"], asks=[])
    assert band_mid([s], kickoff=K, feed_events=()) is None


def test_4_sibling_mid_gives_complement() -> None:
    sibling = [snap(K - 5 * MIN, bids=["0.61"], asks=["0.63"], token="tokB")]
    got = resolve_close(
        "tokA",
        _kick(),
        own_band=[],
        sibling_band=sibling,
        trades=[],
        feed_events=(),
        recorder_alive_at=ALIVE,
    )
    assert got == TokenClose(
        token_id="tokA", condition_id=COND, kickoff_at=K, price=D("0.38"), source="band_sibling"
    )


def test_5_trade_fallback_and_none() -> None:
    kick = _kick()
    pooled = [
        trade(K - 40 * MIN, "0.40"),
        trade(K - 10 * MIN, "0.45"),
        trade(K + MIN, "0.60"),
    ]
    assert trade_close(pooled, token_id="tokA", kickoff=K) == D("0.45")
    got = resolve_close(
        "tokA",
        kick,
        own_band=[],
        sibling_band=[],
        trades=pooled,
        feed_events=(),
        recorder_alive_at=ALIVE,
    )
    assert (got.price, got.source) == (D("0.45"), "data_api_trade")
    old = [trade(K - 40 * MIN, "0.40")]
    none = resolve_close(
        "tokA",
        kick,
        own_band=[],
        sibling_band=[],
        trades=old,
        feed_events=(),
        recorder_alive_at=ALIVE,
    )
    assert (none.price, none.source) == (None, "none")


def status(
    ts: datetime, kind: FeedStatusKind, *, tokens: tuple[str, ...] = ("tokA",)
) -> FeedStatus:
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
            "token_ids": list(tokens) if scoped else [],
            "reason": reason,
        }
    )
    return FeedStatus(ts=ts, source=Component.MARKETDATA, payload=payload)


def test_c6_quiet_book_folds_from_snapshot_and_deltas() -> None:
    s = snap(K - 20 * MIN, bids=["0.47"], asks=["0.49"], seq=1)
    d1 = delta(K - 8 * MIN, changes=[("SELL", "0.49", "0"), ("SELL", "0.5", "100")], seq=2)
    d2 = delta(K - 3 * MIN, changes=[("BUY", "0.47", "0"), ("BUY", "0.48", "100")], seq=3)
    assert band_mid([s, d1, d2], kickoff=K, feed_events=()) == D("0.49")


def test_c6_seed_snapshot_must_be_within_two_hours() -> None:
    old = snap(K - timedelta(hours=2, seconds=1), bids=["0.47"], asks=["0.49"])
    assert band_mid([old], kickoff=K, feed_events=()) is None
    edge = snap(K - timedelta(hours=2), bids=["0.47"], asks=["0.49"])
    assert band_mid([edge], kickoff=K, feed_events=()) == D("0.48")


@pytest.mark.parametrize(
    "kind",
    [
        FeedStatusKind.DISCONNECTED,
        FeedStatusKind.RESYNC_REQUESTED,
        FeedStatusKind.UNSUBSCRIBED,
        FeedStatusKind.STOPPED,
        FeedStatusKind.STARTED,
    ],
)
def test_c6_feed_break_discards_book_and_falls_through(kind: FeedStatusKind) -> None:
    s = snap(K - 12 * MIN, bids=["0.47"], asks=["0.49"])
    st = status(K - 10 * MIN, kind)
    assert band_mid([s], kickoff=K, feed_events=[st]) is None
    sibling = [snap(K - 5 * MIN, bids=["0.61"], asks=["0.63"], token="tokB")]
    got = resolve_close(
        "tokA",
        _kick(),
        own_band=[s],
        sibling_band=sibling,
        trades=[],
        feed_events=[st],
        recorder_alive_at=ALIVE,
    )
    assert (got.price, got.source) == (D("0.38"), "band_sibling")


def test_c6_feed_status_of_other_token_or_after_kickoff_is_ignored() -> None:
    s = snap(K - 12 * MIN, bids=["0.47"], asks=["0.49"])
    other = status(K - 10 * MIN, FeedStatusKind.DISCONNECTED, tokens=("tokB",))
    late = status(K + MIN, FeedStatusKind.DISCONNECTED)
    assert band_mid([s], kickoff=K, feed_events=[other, late]) == D("0.48")


def test_c6_later_snapshot_after_status_restores_book() -> None:
    s1 = snap(K - 12 * MIN, bids=["0.47"], asks=["0.49"], seq=1)
    st = status(K - 10 * MIN, FeedStatusKind.DISCONNECTED)
    s2 = snap(K - 5 * MIN, bids=["0.49"], asks=["0.51"], seq=2)
    assert band_mid([s1, s2], kickoff=K, feed_events=[st]) == D("0.5")


def test_c6_local_seq_gap_discards_book() -> None:
    s = snap(K - 12 * MIN, bids=["0.47"], asks=["0.49"], seq=1)
    d = delta(K - 5 * MIN, changes=[("BUY", "0.48", "100")], seq=3)
    assert band_mid([s, d], kickoff=K, feed_events=()) is None


def test_c6_new_run_id_discards_book() -> None:
    s = snap(K - 12 * MIN, bids=["0.47"], asks=["0.49"], seq=1)
    p = _golden("book.band_delta.json")["payload"]
    p.update(
        token_id="tokA",
        local_seq=2,
        run_id="00000000-0000-0000-0000-000000000065",
        changes=[{"side": "BUY", "price": "0.48", "size": "100"}],
        entered=[],
    )
    p.pop("best_bid", None)
    p.pop("best_ask", None)
    d = BandDelta.create(K - 5 * MIN, BandDeltaPayload.model_validate(p))
    assert band_mid([s, d], kickoff=K, feed_events=()) is None


def test_c6_trade_close_tie_break_is_order_independent() -> None:
    a = trade(K - 10 * MIN, "0.44")
    b = trade(K - 10 * MIN, "0.46").model_copy(update={"tx_hash": "0xother"})
    assert trade_close([a, b], token_id="tokA", kickoff=K) == D("0.45")
    assert trade_close([b, a], token_id="tokA", kickoff=K) == D("0.45")


def test_c6_snapshot_at_same_ts_as_breaking_status_survives() -> None:
    s1 = snap(K - 12 * MIN, bids=["0.47"], asks=["0.49"], seq=1)
    st = status(K - 5 * MIN, FeedStatusKind.DISCONNECTED)
    s2 = snap(K - 5 * MIN, bids=["0.49"], asks=["0.51"], seq=2)
    assert band_mid([s1, s2], kickoff=K, feed_events=[st]) == D("0.5")


@pytest.mark.parametrize(
    ("alive", "expected"),
    [
        (K - 4 * MIN, ("0.48", "band_mid")),
        (K - 6 * MIN, ("0.45", "data_api_trade")),
        (None, ("0.45", "data_api_trade")),
    ],
)
def test_c6_recorder_liveness_gates_band_sources(
    alive: datetime | None, expected: tuple[str, str]
) -> None:
    own = [snap(K - 12 * MIN, bids=["0.47"], asks=["0.49"])]
    got = resolve_close(
        "tokA",
        _kick(),
        own_band=own,
        sibling_band=[],
        trades=[trade(K - 10 * MIN, "0.45")],
        feed_events=(),
        recorder_alive_at=alive,
    )
    assert (got.price, got.source) == (D(expected[0]), expected[1])


def test_5b_own_band_beats_sibling_and_trades() -> None:
    own = [snap(K - 5 * MIN, bids=["0.47"], asks=["0.49"])]
    sib = [snap(K - 5 * MIN, bids=["0.61"], asks=["0.63"], token="tokB")]
    got = resolve_close(
        "tokA",
        _kick(),
        own_band=own,
        sibling_band=sib,
        trades=[trade(K - MIN, "0.9")],
        feed_events=(),
        recorder_alive_at=ALIVE,
    )
    assert (got.price, got.source) == (D("0.48"), "band_mid")


def test_6_tokens_to_resolve_waits_one_hour_and_skips_done_or_unknown() -> None:
    kicks = kickoffs_from([discovered(K, K - timedelta(days=1))])
    hist = fold([trades_event(K, trade(K - 10 * MIN, "0.45"))])
    assert tokens_to_resolve(hist, kicks, now=K + 59 * MIN) == []
    assert tokens_to_resolve(hist, kicks, now=K + 60 * MIN) == ["tokA"]

    done = TokenClose(token_id="tokA", condition_id=COND, kickoff_at=K, price=None, source="none")
    closed = ClosesResolved(
        ts=K + 2 * 60 * MIN,
        source=Component.WALLETS,
        payload=ClosesResolvedPayload(closes=(done,)),
    )
    hist2 = fold([trades_event(K, trade(K - 10 * MIN, "0.45")), closed])
    assert tokens_to_resolve(hist2, kicks, now=K + timedelta(hours=3)) == []

    no_kick = kickoffs_from([discovered(None, K - timedelta(days=1))])
    assert tokens_to_resolve(hist, no_kick, now=K + timedelta(hours=3)) == []


def _kick() -> Kickoff:
    return kickoffs_from([discovered(K, K - timedelta(days=1))])[COND]
