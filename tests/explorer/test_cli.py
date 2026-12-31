"""The explorer's routes over real (temporary) wallets and paper stores, read-only."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import json
import re
import threading
from collections.abc import Sequence
from concurrent.futures import Future
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote
from uuid import UUID

import pytest

from polymake import explorer_cli
from polymake.contracts.plugins import PluginRef
from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK, BandEvent
from polymake.events.feed import FeedReason, FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.market import MarketDiscovered, MarketDiscoveredPayload
from polymake.events.primitives import Component, Side
from polymake.events.wallet import (
    SmartWalletSet,
    SmartWalletSetPayload,
    WalletScore,
    WalletTrade,
    WalletTradesFetched,
    WalletTradesPayload,
)
from polymake.explorer import public
from polymake.explorer.prices import CLOB_URL, GAMMA_URL, HttpReply
from polymake.explorer_cli import (
    App,
    BadRequest,
    LivePrices,
    _parser,  # pyright: ignore[reportPrivateUsage]
    build_live,
)
from polymake.paper import StoredMarks, stored_marks
from polymake.paper_config import PaperConfig
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.config import WalletsConfig
from tests.conftest import (
    RUN1,
    T0,
    FixedClock,
    make_band_delta,
    make_band_snapshot,
    make_discovered,
    make_lifecycle,
)
from tests.explorer.paper_events import (
    FOLLOWINGS,
    entry,
    exit_,
    market,
    moneyline,
    order,
    rejected,
    seen,
    set_with,
    settled,
    smart_set,
    stored_run,
)

H = timedelta(hours=1)
M = timedelta(minutes=1)
S = timedelta(seconds=1)
NOW = T0 + 30 * M


async def _write(path: Path, events: Sequence[EventBase]) -> None:
    store = await SqliteEventStore.open(path, clock=FixedClock())
    try:
        if events:
            await store.append_many(events)
    finally:
        await store.close()


F1: list[dict[str, object]] = [
    {
        "name": "f1",
        "rule": {"definition_id": "follow", "version": "1"},
        "set": {"definition_id": "sports_pnl", "version": "1"},
    }
]


def _app(
    tmp: Path,
    events: Sequence[EventBase] | None,
    now: Any = NOW,
    followings: Sequence[dict[str, object]] = F1,
    clock: FixedClock | None = None,
    live: LivePrices | None = None,
    public_mode: bool = False,
) -> App:
    """An app over an empty wallets store and, unless ``events`` is None, a paper store."""
    asyncio.run(_write(tmp / "wallets.sqlite", []))
    if events is not None:
        asyncio.run(_write(tmp / "paper.sqlite", events))
    paper = PaperConfig.model_validate(
        {
            "wallets_config": str(tmp / "wallets.toml"),
            "store_path": str(tmp / "paper.sqlite"),
            "followings": list(followings),
            "portfolio": {"bankroll": 5000, "max_open": 10},
        }
    )
    wallets = WalletsConfig(store_path=tmp / "wallets.sqlite")
    app = App(wallets, clock or FixedClock(now), paper, live=live, public=public_mode)
    app.load()
    return app


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_paper_routes_from_the_store(tmp_path: Path) -> None:
    closed = [market(), *entry(), *exit_(1, "100", "0.70", "1.46", T0 - H)]
    # A second entry on tokB, still open, marked by its own stored book.
    reopened = entry(token="tokB", n=1)
    book = [
        make_band_snapshot(ts=T0, token_id="tokB"),
        make_band_delta(ts=T0 + 25 * M, token_id="tokB"),
        # after "now": not read
        make_band_delta(ts=T0 + 40 * M, local_seq=3, token_id="tokB"),
    ]
    app = _app(tmp_path, closed + reopened + book)
    before = _digest(tmp_path / "paper.sqlite")

    summary = cast(dict[str, Any], app.handle("/api/paper", {}))
    assert (summary["available"], summary["missing"], summary["kill"]) == (True, None, False)
    (card,) = summary["portfolios"]
    assert (card["name"], card["bankroll"], card["max_open"], card["open"]) == ("f1", 5000.0, 10, 1)
    assert (card["realized"], card["closed"], card["won"]) == (26.87, 1, 1)

    detail = cast(dict[str, Any], app.handle("/api/paper/f1", {}))
    assert app.handle("/api/paper", {"portfolio": "f1"}) == detail
    (pos,) = detail["positions"]
    assert (pos["outcome"], pos["mark"], pos["mark_state"], pos["mark_age_s"]) == (
        "Chelsea",
        0.5,
        "bid",
        5 * 60,
    )
    (trade,) = detail["trades"]
    assert (trade["outcome"], trade["closed_by"], trade["pnl"]) == (
        "Arsenal",
        ["take_profit"],
        26.87,
    )

    with pytest.raises(BadRequest, match="unknown portfolio"):
        app.handle("/api/paper/nope", {})
    assert _digest(tmp_path / "paper.sqlite") == before
    assert not (tmp_path / "paper.sqlite.lock").exists()


def stopped(at: datetime) -> FeedStatus:
    payload = FeedStatusPayload(
        run_id=RUN1, kind=FeedStatusKind.STOPPED, reason=FeedReason.SHUTDOWN
    )
    return FeedStatus(ts=at, source=Component.MARKETDATA, payload=payload)


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        ([], (0.5, "bid", 300, 1.74)),  # 100 x 0.50 - 40 - 1.67, sold for 1.74 in fees
        # the feed stopped after the newest band event: no book, so at cost
        ([stopped(NOW - M)], (None, "no_book", 300, 0)),
    ],
)
def test_a_feed_break_after_the_newest_book_event_voids_the_mark(
    tmp_path: Path, after: list[EventBase], expected: tuple[Any, ...]
) -> None:
    events = [market(), *entry(), make_band_snapshot(ts=NOW - 5 * M), *after]
    (pos,) = cast(dict[str, Any], _app(tmp_path, events).handle("/api/paper/f1", {}))["positions"]
    mark, state, age, sell_fee = expected
    assert (pos["mark"], pos["mark_state"], pos["mark_age_s"]) == (mark, state, age)
    unrealized = -1.67 if mark is None else 8.33
    assert (pos["unrealized"], pos["if_sold_now"]) == (unrealized, round(unrealized - sell_fee, 2))


def test_an_old_book_is_stale_and_at_cost(tmp_path: Path) -> None:
    app = _app(tmp_path, [market(), *entry(), make_band_snapshot(ts=NOW - 40 * M)])
    (pos,) = cast(dict[str, Any], app.handle("/api/paper/f1", {}))["positions"]
    assert (pos["mark"], pos["mark_state"], pos["mark_age_s"]) == (None, "stale", 40 * 60)
    assert pos["unrealized"] == pos["if_sold_now"] == -1.67


def test_settled_position_is_a_closed_trade(tmp_path: Path) -> None:
    app = _app(tmp_path, [market(), *entry(), settled("100", "0", T0 + H)])
    detail = cast(dict[str, Any], app.handle("/api/paper/f1", {}))
    assert detail["positions"] == []
    assert [(t["closed_by"], t["pnl"]) for t in detail["trades"]] == [(["settled lost"], -41.67)]


def test_missing_paper_store(tmp_path: Path) -> None:
    app = _app(tmp_path, None)
    summary = cast(dict[str, Any], app.handle("/api/paper", {}))
    assert (summary["available"], summary["portfolios"]) == (False, [])
    assert "no paper store" in summary["missing"]
    assert not (tmp_path / "paper.sqlite").exists()
    with pytest.raises(BadRequest, match="no paper store"):
        app.handle("/api/paper/f1", {})


def test_unreadable_paper_store_leaves_the_other_tabs_working(tmp_path: Path) -> None:
    (tmp_path / "paper.sqlite").write_bytes(b"not a sqlite file at all" * 100)
    app = _app(tmp_path, None)
    summary = cast(dict[str, Any], app.handle("/api/paper", {}))
    assert summary["available"] is False
    assert "not readable" in summary["missing"]
    assert cast(dict[str, Any], app.handle("/api/meta", {}))["scorers"] == ["sports_pnl@1"]


def test_strategy_routes_from_the_store(tmp_path: Path) -> None:
    events = [
        market(),
        smart_set(30, version="2"),
        *entry(),
        *exit_(1, "100", "0.70", "1.46", T0 - H),
        *entry(token="tokB", n=1, portfolio="follow2-pnl1-all"),
    ]
    app = _app(tmp_path, events, followings=FOLLOWINGS)
    before = _digest(tmp_path / "paper.sqlite")

    body = cast(dict[str, Any], app.handle("/api/strategies", {}))
    assert (body["available"], body["missing"]) == (True, None)
    rows = cast(list[dict[str, Any]], body["strategies"])
    assert [r["name"] for r in rows] == [f["name"] for f in FOLLOWINGS]
    assert [r["set_size"] for r in rows] == [0, 20, 0]
    cards = {c["name"]: c for c in cast(dict[str, Any], app.handle("/api/paper", {}))["portfolios"]}
    keys = ("equity", "realized", "unrealized", "open", "max_open", "closed", "won", "lost")
    for r in rows:
        assert {k: r[k] for k in keys} == {k: cards[r["name"]][k] for k in keys}

    detail = cast(dict[str, Any], app.handle("/api/strategy/f1", {}))
    assert detail["series"] == [{"at": (T0 - H).isoformat(), "realized": 26.87}]
    assert [t["pnl"] for t in detail["trades"]] == [26.87]
    (pos,) = cast(dict[str, Any], app.handle("/api/strategy/follow2-pnl1-all", {}))["positions"]
    assert pos["outcome"] == "Chelsea"

    for name in ("nope", ""):
        with pytest.raises(BadRequest, match="unknown strategy"):
            app.handle(f"/api/strategy/{name}", {})
    assert _digest(tmp_path / "paper.sqlite") == before


def test_strategies_without_a_paper_store(tmp_path: Path) -> None:
    app = _app(tmp_path, None, followings=FOLLOWINGS)
    body = cast(dict[str, Any], app.handle("/api/strategies", {}))
    assert (body["available"], body["strategies"]) == (False, [])
    assert "no paper store" in body["missing"]
    with pytest.raises(BadRequest, match="no paper store"):
        app.handle("/api/strategy/f1", {})
    assert app.handle("/api/wallets", {}) == []


# --- fast and fresh: marks from the newest snapshot, background refreshes -------------------


async def _status_marks(path: Path, sib: dict[str, str]) -> tuple[StoredMarks, dict[str, datetime]]:
    """``polymake-paper status``'s marks: every band event of the last 2 h."""
    store = await SqliteEventStore.open_read_only(path, clock=FixedClock())
    try:

        async def band(tok: str | None) -> list[BandEvent]:
            if tok is None:
                return []
            return [e async for e in store.read_book(tok, start=NOW - BAND_LOOKBACK, end=NOW)]

        tokens = [f"tok{c}" for c in "ABCDE"]
        books = {tok: (await band(tok), await band(sib.get(tok))) for tok in tokens}
    finally:
        await store.close()
    newest = {t: max(e.ts for e in (*o, *s)) for t, (o, s) in books.items() if o or s}
    return stored_marks(books, at=NOW, feed_events=[]), newest


def test_marks_equal_polymake_paper_status(tmp_path: Path) -> None:
    tokens = ["tokA", "tokB", "tokC", "tokD", "tokE"]
    entries = [e for n, tok in enumerate(tokens) for e in entry(token=tok, n=n)]
    newer = (("0.6", "100"),), (("0.65", "100"),)
    bands = [
        # tokA: the older snapshot is not read, the newer one and the delta after it are
        make_band_snapshot(ts=NOW - 100 * M),
        make_band_snapshot(ts=NOW - 90 * M, local_seq=2, bids=newer[0], asks=newer[1]),
        make_band_delta(ts=NOW - 5 * M, local_seq=3),
        # tokB: no snapshot in the last 2 h, so no own book: priced by tokA's complement
        make_band_snapshot(ts=NOW - 3 * H, token_id="tokB"),
        make_band_delta(ts=NOW - 50 * M, local_seq=2, token_id="tokB"),
        make_band_delta(ts=NOW - 3 * M, local_seq=3, token_id="tokB"),
        # tokC (no market): recent deltas, no book (a feed break); tokD stale; tokE nothing
        make_band_delta(ts=NOW - 50 * M, local_seq=1, token_id="tokC"),
        make_band_delta(ts=NOW - 3 * M, local_seq=2, token_id="tokC"),
        make_band_snapshot(ts=NOW - 40 * M, token_id="tokD"),
    ]
    app = _app(tmp_path, [market(), *entries, *bands])
    sib = {"tokA": "tokB", "tokB": "tokA"}
    ref, newest = asyncio.run(_status_marks(tmp_path / "paper.sqlite", sib))

    body = cast(dict[str, Any], app.handle("/api/paper", {}))
    assert body["mark_notes"] == list(ref.notes) and len(ref.notes) == 2
    positions = cast(dict[str, Any], app.handle("/api/paper/f1", {}))["positions"]
    got = {p["token_id"]: (p["mark"], p["mark_at"], p["mark_state"]) for p in positions}
    for tok in tokens:
        bid = ref.bids.get(tok)
        at = ref.marked_at.get(tok, newest.get(tok))
        assert got[tok][:2] == (None if bid is None else float(bid), at and at.isoformat())
    states = [got[t][2] for t in tokens]
    assert states == ["bid", "bid", "no_book", "stale", "no_book"]


def _without_loaded_at(body: object) -> object:
    if not isinstance(body, dict):
        return body
    return {k: v for k, v in cast(dict[str, Any], body).items() if k != "loaded_at"}


_PAPER_ROUTES = ["/api/strategies", "/api/strategy/f1", "/api/paper", "/api/paper/f1"]
FIRST = [market(), *entry(), make_band_snapshot(ts=NOW - 5 * M)]
LATER = [
    *exit_(1, "40", "0.70", "0.58", NOW - M),
    *entry(token="tokB", n=1, at=NOW - M),
    make_band_snapshot(ts=NOW - 2 * M, token_id="tokB"),
]


def _assert_same_paper_views(app: App, tmp: Path, now: datetime) -> None:
    fresh = _app(tmp, [], clock=FixedClock(now))  # a new load of the same stores
    for route in _PAPER_ROUTES:
        got, want = app.handle(route, {}), fresh.handle(route, {})
        assert _without_loaded_at(got) == _without_loaded_at(want)


def _health(app: App) -> dict[str, Any]:
    return cast(dict[str, Any], app.handle("/api/health", {}))


def test_a_refresh_folds_new_events_and_a_failed_one_keeps_the_state(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FixedClock(NOW)
    app = _app(tmp_path, FIRST, clock=clock)
    version = _health(app)["paper"]["version"]
    assert app.refresh_paper() and _health(app)["paper"]["version"] == version  # nothing new
    asyncio.run(_write(tmp_path / "paper.sqlite", LATER))
    clock.set(NOW + M)
    assert app.refresh_paper()
    assert _health(app)["paper"]["version"] == version + 1
    _assert_same_paper_views(app, tmp_path, NOW + M)
    (pos,) = cast(dict[str, Any], app.handle("/api/paper/f1", {}))["positions"][1:]
    assert (pos["outcome"], pos["mark"]) == ("Chelsea", 0.5)
    before = app.handle("/api/strategy/f1", {})

    for f in tmp_path.glob("paper.sqlite*"):
        f.unlink()  # the drive went away
    clock.set(NOW + 2 * M)
    assert not app.refresh_paper()
    assert "paper refresh failed" in caplog.text
    assert app.handle("/api/strategy/f1", {}) == before
    health = _health(app)
    assert health["refreshed_at"] == (NOW + M).isoformat()
    assert health["failed"] == [{"what": "paper refresh", "at": (NOW + 2 * M).isoformat()}]

    asyncio.run(_write(tmp_path / "paper.sqlite", [*FIRST, *LATER]))  # back
    assert app.refresh_paper()
    assert _health(app)["failed"] == []


def test_a_replaced_paper_store_is_read_whole(tmp_path: Path) -> None:
    clock = FixedClock(NOW)
    app = _app(tmp_path, FIRST, clock=clock)
    for f in tmp_path.glob("paper.sqlite*"):
        f.unlink()
    # as many events or more, so its seqs pass the old ones
    other = [market(), *entry(token="tokB", n=1), *exit_(1, "40", "0.70", "0.58", NOW - M, n=1)]
    asyncio.run(_write(tmp_path / "paper.sqlite", other))
    clock.set(NOW + M)
    assert app.refresh_paper()
    _assert_same_paper_views(app, tmp_path, NOW + M)
    (pos,) = cast(dict[str, Any], app.handle("/api/paper/f1", {}))["positions"]
    assert pos["outcome"] == "Chelsea"


@pytest.mark.parametrize(
    ("band", "paper_stale"),
    [
        # the store's events were written at T0, 40 min before now
        ([], True),
        # but an open position's book is 5 min old: the run is up, the markets are quiet
        ([make_band_snapshot(ts=NOW + 5 * M)], False),
    ],
)
def test_the_paper_banner_counts_open_position_books(
    tmp_path: Path, band: list[EventBase], paper_stale: bool
) -> None:
    health = _health(_app(tmp_path, [market(), *entry(), *band], now=NOW + 10 * M))
    notes = [n for n in health["stale"] if n.startswith("paper store's")]
    assert bool(notes) is paper_stale
    assert health["newest"]["paper_events"] == T0.isoformat()


# --- signals tab ---------------------------------------------------------------------------


def _signals_app(tmp: Path) -> App:
    """f1 saw 3 small orders, 2 outside the price band and 1 it signalled (not entered)."""
    small = [order(n, size="50", seen=T0 - 3 * H + n * M) for n in range(3)]
    band = [order(n, price="0.95", seen=T0 - 2 * H + n * M) for n in range(3, 5)]
    inputs = [moneyline(), smart_set(5), *small, *band, order(5, seen=T0 - H)]
    return _app(tmp, asyncio.run(stored_run(inputs)))


def test_signals_funnel_counts_are_the_rows(tmp_path: Path) -> None:
    body = cast(dict[str, Any], _signals_app(tmp_path).handle("/api/strategy/f1/signals", {}))
    counts = {c["outcome"]: c["n"] for c in body["counts"]}
    assert counts == {"rule:small": 3, "rule:price_band": 2, "strategy skip": 1}
    assert body["total"] == len(body["rows"]) == sum(counts.values()) == body["funnel"][0]["n"]
    assert [f["n"] for f in body["funnel"]] == [6, 6, 6, 1, 0, 0, 0]
    assert body["rows"][0]["outcome"] == "strategy skip"  # newest first
    assert body["mismatches"]["derived_not_stored"] == body["mismatches"]["stored_not_derived"] == 0


@pytest.mark.parametrize(
    ("q", "rows", "total"),
    [
        ({"outcome": "rule:small"}, ["rule:small"] * 3, 6),
        ({"limit": "2"}, ["strategy skip", "rule:price_band"], 6),
        (
            {"from": (T0 - 2 * H).isoformat()},
            ["strategy skip", "rule:price_band", "rule:price_band"],
            3,
        ),
        ({"to": "2026-11-26"}, [], 0),
        ({"wallet": "0x" + "9" * 40}, [], 0),
    ],
)
def test_signals_filters(tmp_path: Path, q: dict[str, str], rows: list[str], total: int) -> None:
    body = cast(dict[str, Any], _signals_app(tmp_path).handle("/api/strategy/f1/signals", q))
    assert [r["outcome"] for r in body["rows"]] == rows
    assert body["total"] == sum(c["n"] for c in body["counts"]) == total


@pytest.mark.parametrize(("q", "rows"), [({}, 1), ({"markets": "all"}, 2)])
def test_signals_list_our_leagues_unless_all_markets(
    tmp_path: Path, q: dict[str, str], rows: int
) -> None:
    dota = order(1, token="tokC", cid="0xdota", slug="dota2-legion1-yes-2026-11-27")
    app = _app(tmp_path, asyncio.run(stored_run([moneyline(), smart_set(5), dota, order(2)])))
    body = cast(dict[str, Any], app.handle("/api/strategy/f1/signals", q))
    assert (len(body["rows"]), body["total"], body["other_markets"]) == (rows, 2, 1)


@pytest.mark.parametrize(
    ("name", "q"),
    [("nope", {}), ("f1", {"limit": "0"}), ("f1", {"from": "yesterday"})],
)
def test_signals_unknown_strategy_or_bad_query(
    tmp_path: Path, name: str, q: dict[str, str]
) -> None:
    with pytest.raises(BadRequest):
        _signals_app(tmp_path).handle(f"/api/strategy/{name}/signals", q)


# --- wallet sets come from the wallets store, as stored -------------------------------------

W1, W2, W3, W4 = ("0x" + c * 40 for c in "1234")
PNL1, PNL2 = (PluginRef(kind="wallet_scorer", definition_id="sports_pnl", version=v) for v in "12")


def stored_set(as_of: datetime, *wallets: str) -> SmartWalletSet:
    scores = tuple(
        WalletScore(wallet=w, score=Decimal(10 - i), n_markets=30, capped=False)
        for i, w in enumerate(wallets)
    )
    payload = SmartWalletSetPayload(
        definition_id="sports_pnl", version="1", as_of=as_of, candidates=9, wallets=scores
    )
    return SmartWalletSet(ts=as_of, source=Component.WALLETS, payload=payload)


def trades_of(wallet: str, *, capped: bool = False) -> WalletTradesFetched:
    trade = WalletTrade(
        token_id="tokA",
        condition_id="0xcond1",
        outcome_index=0,
        side=Side.BUY,
        price=Decimal("0.40"),
        size=Decimal(100),
        at=NOW - H,
        event_slug="epl-ars-che",
        tx_hash="0x" + wallet[-4:],
    )
    payload = WalletTradesPayload(wallet=wallet, since=None, capped=capped, trades=(trade,))
    return WalletTradesFetched(ts=NOW, source=Component.WALLETS, payload=payload)


OLD = stored_set(T0 - 48 * H, W3, W1)
NEW = stored_set(T0 - 24 * H, W1, W2)


def _wallets_app(tmp: Path) -> App:
    """Wallets W1..W4 with one trade each (W4 capped); two stored sports_pnl@1 sets, no @2."""
    events = [*(trades_of(w) for w in (W1, W2, W3)), trades_of(W4, capped=True), NEW, OLD]
    asyncio.run(_write(tmp / "wallets.sqlite", events))
    cfg = WalletsConfig(store_path=tmp / "wallets.sqlite", scorers=(PNL1, PNL2))
    app = App(cfg, FixedClock(NOW))
    app.load()
    return app


def test_stored_sets_listed_newest_first(tmp_path: Path) -> None:
    meta = cast(dict[str, Any], _wallets_app(tmp_path).handle("/api/meta", {}))
    assert meta["scorers"] == ["sports_pnl@1", "sports_pnl@2"]
    assert [(s["id"], s["as_of"], s["wallets"]) for s in meta["sets"]["sports_pnl@1"]] == [
        (str(NEW.event_id), NEW.payload.as_of.isoformat(), 2),
        (str(OLD.event_id), OLD.payload.as_of.isoformat(), 2),
    ]
    assert meta["sets"]["sports_pnl@2"] == []


def _recorded_app(tmp: Path, clock: FixedClock) -> App:
    cfg = WalletsConfig(
        store_path=tmp / "wallets.sqlite",
        recording_store_path=tmp / "events.sqlite",
        scorers=(PNL1,),
    )
    app = App(cfg, clock)
    app.load()
    return app


def renamed(n: int, question: str) -> MarketDiscovered:
    info = make_discovered().payload.market.model_copy(update={"question": question})
    payload = MarketDiscoveredPayload(market=info)
    source = Component.DISCOVERY
    return MarketDiscovered(event_id=UUID(int=n), ts=T0, source=source, payload=payload)


def test_a_store_check_reads_new_and_replaced_recordings_like_a_load(tmp_path: Path) -> None:
    asyncio.run(_write(tmp_path / "wallets.sqlite", [trades_of(W1), NEW]))
    asyncio.run(_write(tmp_path / "events.sqlite", []))
    clock = FixedClock(NOW)
    app = _recorded_app(tmp_path, clock)
    q = {"cid": "0xcond1"}

    def same_as_a_load() -> str:
        fresh = _recorded_app(tmp_path, clock)
        for route, query in [("/api/markets", {}), ("/api/market", q), ("/api/meta", {})]:
            got, want = app.handle(route, query), fresh.handle(route, query)
            assert _without_loaded_at(got) == _without_loaded_at(want)
        return cast(dict[str, Any], app.handle("/api/market", q))["title"]

    events = [
        make_discovered(),
        make_lifecycle(2, ts=T0 + M, from_state="discovered", to_state="watching"),
    ]
    asyncio.run(_write(tmp_path / "events.sqlite", events))
    assert app.refresh_stores()
    assert same_as_a_load() == "Arsenal vs Chelsea?"

    for f in tmp_path.glob("events.sqlite*"):
        f.unlink()
    lifecycle = [
        make_lifecycle(n, ts=T0 + n * M, from_state="discovered", to_state="watching")
        for n in (4, 5)
    ]
    asyncio.run(_write(tmp_path / "events.sqlite", [renamed(3, "Spurs vs Lakers?"), *lifecycle]))
    assert app.refresh_stores()
    assert same_as_a_load() == "Spurs vs Lakers?"


@pytest.mark.parametrize(
    ("book_ts", "rec_stale"),
    [
        # the recording's events were written at T0, 40 min before now, but a book is 5 min old
        (T0 + 35 * M, False),
        (T0, True),
    ],
)
def test_the_recording_banner_counts_book_updates(
    tmp_path: Path, book_ts: datetime, rec_stale: bool
) -> None:
    asyncio.run(_write(tmp_path / "wallets.sqlite", []))
    asyncio.run(_write(tmp_path / "events.sqlite", [make_discovered()]))
    app = _recorded_app(tmp_path, FixedClock(T0 + 40 * M))

    def notes() -> list[str]:
        return [n for n in _health(app)["stale"] if n.startswith("recording's")]

    assert notes()
    asyncio.run(_write(tmp_path / "events.sqlite", [make_band_snapshot(ts=book_ts)]))
    assert app.refresh_stores()
    assert bool(notes()) is rec_stale
    newest = _health(app)["newest"]
    assert (newest["recording_events"], newest["recording"]) == (
        T0.isoformat(),
        book_ts.isoformat(),
    )


def test_a_store_check_reloads_a_changed_wallets_store_once_it_is_still(tmp_path: Path) -> None:
    app = _wallets_app(tmp_path)
    loaded = app.data.ledger
    newer = stored_set(T0, W2)
    # the daily job writes between the first checks, then stops
    for wrote in ([], [trades_of(W3)], [newer]):
        asyncio.run(_write(tmp_path / "wallets.sqlite", wrote))
        assert app.refresh_stores() and app.data.ledger is loaded
    seq = _health(app)["wallets_seq"]
    assert app.refresh_stores() and app.data.ledger is not loaded
    assert _health(app)["wallets_seq"] == seq + 2
    meta = cast(dict[str, Any], app.handle("/api/meta", {}))
    assert meta["sets"]["sports_pnl@1"][0]["id"] == str(newer.event_id)
    rows = cast(list[dict[str, Any]], app.handle("/api/wallets", {}))
    assert [(r["wallet"], r["rank"]) for r in rows] == [(W2, 1)]


@pytest.mark.parametrize(
    ("q", "expected"),
    [
        # the newest stored set as stored: an empty history would score no wallet at all
        ({}, [(W1, 1), (W2, 2)]),
        ({"set": str(NEW.event_id)}, [(W1, 1), (W2, 2)]),
        ({"set": str(OLD.event_id), "rank_from": "2"}, [(W1, 2)]),
        ({"scorer": "sports_pnl@2"}, []),
        (
            {"scorer": "sports_pnl@2", "scope": "all"},
            [(W1, None), (W2, None), (W3, None), (W4, None)],
        ),
        ({"set": str(OLD.event_id), "scope": "all"}, [(W3, 1), (W1, 2), (W2, None), (W4, None)]),
    ],
)
def test_wallets_and_markets_use_the_selected_stored_set(
    tmp_path: Path, q: dict[str, str], expected: list[tuple[str, int | None]]
) -> None:
    app = _wallets_app(tmp_path)
    rows = cast(list[dict[str, Any]], app.handle("/api/wallets", q))
    assert [(r["wallet"], r["rank"]) for r in rows] == expected
    markets = cast(list[dict[str, Any]], app.handle("/api/markets", q))
    assert [m["wallets"] for m in markets] == ([len(expected)] if expected else [])


@pytest.mark.parametrize(
    "q",
    [
        {"set": "not-a-stored-set"},
        {"scorer": "sports_pnl@2", "set": str(NEW.event_id)},  # a set of another scorer
        {"scorer": "nope@1"},
    ],
)
def test_unknown_set_or_scorer_is_a_bad_request(tmp_path: Path, q: dict[str, str]) -> None:
    with pytest.raises(BadRequest):
        _wallets_app(tmp_path).handle("/api/wallets", q)


@pytest.mark.parametrize(
    ("wallet", "q", "rank", "capped"),
    [
        (W1, {}, 1, False),
        (W1, {"set": str(OLD.event_id)}, 2, False),
        (W2, {"set": str(OLD.event_id)}, None, False),
        (W4, {}, None, True),
    ],
)
def test_wallet_detail_ranks_in_the_selected_sets(
    tmp_path: Path, wallet: str, q: dict[str, str], rank: int | None, capped: bool
) -> None:
    app = _wallets_app(tmp_path)
    detail = cast(dict[str, Any], app.handle("/api/wallet", {"wallet": wallet, **q}))
    chosen = OLD if q else NEW
    assert detail["ranks"] == {
        "sports_pnl@1": {"rank": rank, "as_of": chosen.payload.as_of.isoformat()},
        "sports_pnl@2": {"rank": None, "as_of": None},
    }
    assert detail["capped"] is capped
    row = cast(list[dict[str, Any]], app.handle("/api/wallets", {"scope": "all"}))
    assert {r["wallet"]: r["capped"] for r in row}[wallet] is capped


SIGNALS = "/api/strategy/f1/signals"
SIGNAL_INPUTS = [
    moneyline(),
    smart_set(5),
    order(1, size="50", seen=T0 - 3 * H),
    order(2, seen=T0 - 2 * H),
    order(3, price="0.95", seen=T0 - 2 * H + M),
    order(4, smart_set(5).payload.wallets[1].wallet, seen=T0 - H),
]


def _signals_body(app: App, q: dict[str, str] | None = None) -> dict[str, Any]:
    body = cast(dict[str, Any], app.handle(SIGNALS, {"orders": "all", **(q or {})}))
    return {k: v for k, v in body.items() if k not in ("loaded_at", "replay_s")}


def test_a_refresh_feeds_new_orders_to_the_signal_replay(tmp_path: Path) -> None:
    stored = asyncio.run(stored_run(SIGNAL_INPUTS))
    cut = stored.index(SIGNAL_INPUTS[4])  # orders 1-2 (and order 2's signal) at load
    clock = FixedClock(NOW)
    app = _app(tmp_path, stored[:cut], clock=clock)
    replay = app.data.paper.signals
    assert _signals_body(app)["total"] == 2
    version = _health(app)["paper"]["version"]

    asyncio.run(_write(tmp_path / "paper.sqlite", stored[cut:]))
    clock.set(NOW + M)
    assert app.refresh_paper()

    assert app.data.paper.signals is replay  # the same engine, fed only the new events
    assert _health(app)["paper"]["version"] == version + 1
    fresh = _app(tmp_path, [], clock=FixedClock(NOW + M))
    for q in ({}, {"outcome": "strategy skip"}):
        assert _signals_body(app, q) == _signals_body(fresh, q)
    assert _signals_body(app)["total"] == 4


def test_a_replaced_paper_store_rebuilds_the_signal_replay(tmp_path: Path) -> None:
    clock = FixedClock(NOW)
    app = _app(tmp_path, asyncio.run(stored_run(SIGNAL_INPUTS[:3])), clock=clock)
    replay = app.data.paper.signals
    for f in tmp_path.glob("paper.sqlite*"):
        f.unlink()
    # another run's store, with more events, so its seqs pass the old ones
    other = [*SIGNAL_INPUTS[:2], *(order(10 + n, size="50", seen=T0 - H + n * M) for n in range(4))]
    asyncio.run(_write(tmp_path / "paper.sqlite", asyncio.run(stored_run(other))))
    clock.set(NOW + M)
    assert app.refresh_paper()

    assert app.data.paper.signals is not replay
    assert _signals_body(app) == _signals_body(_app(tmp_path, [], clock=FixedClock(NOW + M)))
    assert {c["outcome"]: c["n"] for c in _signals_body(app)["counts"]} == {"rule:small": 4}


def test_a_failed_signal_replay_leaves_the_portfolios_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = asyncio.run(stored_run(SIGNAL_INPUTS))
    whole = _app(tmp_path, events, clock=FixedClock(NOW))

    def boom(*_: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(explorer_cli.SignalReplay, "_observe", boom)
    app = _app(tmp_path, [], clock=FixedClock(NOW))
    assert app.data.paper.signals is None
    assert app.data.paper.signals_missing == "signal replay failed: boom"
    assert app.handle("/api/paper", {}) == whole.handle("/api/paper", {})


# --- wallets and markets in strategy context (W2) -------------------------------------------

STRATEGY_PAPER: list[EventBase] = [
    market(),
    set_with(W1, 3, "1"),
    smart_set(30, version="2"),
    seen(W1, NOW - 50 * M),
    *entry(at=NOW - 50 * M),
    settled("100", "1", NOW - 10 * M),  # f1 copied W1's tokA buy and won 58.33
    *rejected("tokB", 1, NOW - 40 * M),  # signalled, not filled
    *entry(token="tokB", n=2, at=NOW - 45 * M, portfolio="follow2-pnl1-all"),
]


def _context_app(
    tmp: Path,
    wallet_events: Sequence[EventBase] = (trades_of(W1), trades_of(W2)),
    live: LivePrices | None = None,
) -> App:
    asyncio.run(_write(tmp / "wallets.sqlite", wallet_events))
    asyncio.run(_write(tmp / "paper.sqlite", STRATEGY_PAPER))
    paper = PaperConfig.model_validate(
        {
            "wallets_config": str(tmp / "wallets.toml"),
            "store_path": str(tmp / "paper.sqlite"),
            "followings": FOLLOWINGS,
            "portfolio": {"bankroll": 5000, "max_open": 10},
        }
    )
    cfg = WalletsConfig(store_path=tmp / "wallets.sqlite", scorers=(PNL1, PNL2))
    app = App(cfg, FixedClock(NOW), paper, live=live)
    app.load()
    return app


def test_strategy_wallets_route(tmp_path: Path) -> None:
    app = _context_app(tmp_path)
    body = cast(dict[str, Any], app.handle("/api/strategy/f1/wallets", {}))
    rows = {r["wallet"]: r for r in body["wallets"]}
    assert len(rows) == 30
    w = rows[W1]
    keys = ("rank", "score_unit", "bets", "orders_seen", "signals", "copied", "copied_pnl")
    assert {k: w[k] for k in keys} == {
        "rank": 3,
        "score_unit": "roi",
        "bets": 1,
        "orders_seen": 1,
        "signals": 2,
        "copied": 1,
        "copied_pnl": 58.33,
    }
    assert w["last_seen"] == (NOW - 50 * M).isoformat()
    top20 = cast(dict[str, Any], app.handle("/api/strategy/follow1-pnl2-top20/wallets", {}))
    assert (len(top20["wallets"]), top20["wallets"][0]["score_unit"]) == (20, "usd")
    with pytest.raises(BadRequest, match="unknown strategy"):
        app.handle("/api/strategy/nope/wallets", {})


def test_wallet_route_in_strategy_context(tmp_path: Path) -> None:
    app = _context_app(tmp_path)
    w = cast(dict[str, Any], app.handle("/api/wallet", {"wallet": W1, "strategy": "f1"}))
    context = w["context"]
    assert (context["name"], context["rank"], context["included"]) == ("f1", 3, True)
    assert [(s["name"], s["rank"], s["included"]) for s in w["strategies"]] == [
        ("f1", 3, True),
        ("follow1-pnl2-top20", None, False),
        ("follow2-pnl1-all", 3, True),
    ]
    (bet,) = w["bets"]
    assert bet["copied_by"] == [{"strategy": "f1", "result": "won", "pnl": 58.33}]
    # no live prices and no book: the open bet has a price entry, unknown
    assert (bet["price"]["state"], bet["price"]["source"]) == ("unknown", None)
    plain = cast(dict[str, Any], app.handle("/api/wallet", {"wallet": W2}))
    assert (plain["context"], plain["bets"][0]["copied_by"]) == (None, [])
    for q in ({"wallet": W2, "strategy": "f1"}, {"wallet": W1, "strategy": "nope"}):
        with pytest.raises(BadRequest):
            app.handle("/api/wallet", q)


def test_market_route_lists_every_strategys_paper_trades(tmp_path: Path) -> None:
    app = _context_app(tmp_path)
    m = cast(dict[str, Any], app.handle("/api/market", {"cid": "0xcond1", "strategy": "f1"}))
    held = {x["portfolio"]: x for x in m["paper"]}
    assert [t["closed_by"] for t in held["f1"]["trades"]] == [["settled won"]]
    (pos,) = held["follow2-pnl1-all"]["positions"]
    assert (pos["outcome"], pos["price"]["source"]) == ("Chelsea", "paper")
    assert [b["wallet"] for b in m["bets"]] == [W1]  # W2 is not followed by f1
    assert all("price" in o for o in m["outcomes"])
    everyone = cast(dict[str, Any], app.handle("/api/market", {"cid": "0xcond1", "scope": "all"}))
    assert {b["wallet"] for b in everyone["bets"]} == {W1, W2}


# --- live prices --------------------------------------------------------------------------

C9 = "0x" + "c9" * 32
LAKERS = {
    "conditionId": C9,
    "question": "Lakers vs. Celtics",
    "outcomes": '["Lakers", "Celtics"]',
    "clobTokenIds": '["t0", "t1"]',
    "outcomePrices": '["0.6", "0.4"]',
    "closed": False,
    "resolutionStatus": "active",
}


class FakePriceHttp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def get(self, url: str, params: Sequence[tuple[str, str]]) -> HttpReply:
        self.calls.append(("GET", url))
        assert url == f"{GAMMA_URL}/markets"
        return HttpReply(200, json.dumps([LAKERS]))

    async def post(self, url: str, body: object) -> HttpReply:
        self.calls.append(("POST", url))
        assert url == f"{CLOB_URL}/midpoints"
        return HttpReply(200, '{"t0": "0.62", "t1": "0.38"}')


def lakers_trade() -> WalletTradesFetched:
    trade = WalletTrade(
        token_id="t0",
        condition_id=C9,
        outcome_index=0,
        side=Side.BUY,
        price=Decimal("0.55"),
        size=Decimal(100),
        at=NOW - H,
        event_slug="nba-lal-bos-2026-12-01",
        tx_hash="0xc9",
    )
    payload = WalletTradesPayload(wallet=W1, since=None, capped=False, trades=(trade,))
    return WalletTradesFetched(ts=NOW, source=Component.WALLETS, payload=payload)


def test_live_prices_name_and_price_an_unrecorded_market(tmp_path: Path) -> None:
    http = FakePriceHttp()
    live = LivePrices(http, FixedClock(NOW))
    live.start()
    try:
        app = _context_app(tmp_path, [lakers_trade()], live)
        m = cast(dict[str, Any], app.handle("/api/market", {"cid": C9}))
        w = cast(dict[str, Any], app.handle("/api/wallet", {"wallet": W1}))
    finally:
        live.stop()
    assert m["title"] == "Lakers vs. Celtics"
    got = [(o["name"], o["price"]["value"], o["price"]["source"]) for o in m["outcomes"]]
    assert got == [("Lakers", 0.62, "clob"), ("Celtics", 0.38, "clob")]
    (bet,) = w["bets"]
    assert (bet["title"], bet["outcome"]) == ("Lakers vs. Celtics", "Lakers")
    assert (bet["price"]["value"], bet["price"]["basis"]) == (0.62, "mid")
    assert set(http.calls) == {("GET", f"{GAMMA_URL}/markets"), ("POST", f"{CLOB_URL}/midpoints")}


def test_no_live_prices_builds_no_client_and_uses_slug_names(tmp_path: Path) -> None:
    assert _parser().parse_args(["--config", "x", "--no-live-prices"]).live_prices is False
    assert _parser().parse_args(["--config", "x"]).live_prices is True
    assert build_live(False, FixedClock(NOW)) is None
    app = _context_app(tmp_path, [lakers_trade()])
    m = cast(dict[str, Any], app.handle("/api/market", {"cid": C9}))
    assert m["title"] == "NBA · LAL vs BOS · 1 Dec"
    assert [o["price"]["state"] for o in m["outcomes"]] == ["unknown"]


# --- recorder books as a price source -------------------------------------------------------


def trade_on(token: str, index: int) -> WalletTradesFetched:
    trade = WalletTrade(
        token_id=token,
        condition_id="0xcond1",
        outcome_index=index,
        side=Side.BUY,
        price=Decimal("0.40"),
        size=Decimal(100),
        at=NOW - H,
        event_slug="epl-ars-che",
        tx_hash="0x" + token,
    )
    payload = WalletTradesPayload(wallet=W1, since=None, capped=False, trades=(trade,))
    return WalletTradesFetched(ts=NOW, source=Component.WALLETS, payload=payload)


def _books_app(tmp: Path, books: Sequence[EventBase]) -> App:
    """W1 bet on both outcomes of the recorded 0xcond1 (no result yet); no paper store."""
    asyncio.run(_write(tmp / "wallets.sqlite", [trade_on("tokA", 0), trade_on("tokB", 1)]))
    asyncio.run(_write(tmp / "rec.sqlite", [market(), *books]))
    cfg = WalletsConfig(store_path=tmp / "wallets.sqlite", recording_store_path=tmp / "rec.sqlite")
    app = App(cfg, FixedClock(NOW))
    app.load()
    return app


def _prices(app: App) -> dict[str, tuple[Any, Any]]:
    bets = cast(dict[str, Any], app.handle("/api/wallet", {"wallet": W1}))["bets"]
    return {b["token_id"]: (b["price"]["source"], b["price"]["value"]) for b in bets}


A_BOOK = make_band_snapshot(ts=NOW - 5 * M)  # best bid 0.50, best ask 0.52
B_BOOK = make_band_snapshot(
    ts=NOW - 5 * M, token_id="tokB", bids=(("0.3", "10"),), asks=(("0.35", "10"),)
)
NONE = (None, None)


@pytest.mark.parametrize(
    ("books", "cap", "expected"),
    [
        ([A_BOOK, B_BOOK], 20, {"tokA": ("recorder", 0.5), "tokB": ("recorder", 0.3)}),
        # tokB has no book of its own: 1 - tokA's best ask
        ([A_BOOK], 20, {"tokA": ("recorder", 0.5), "tokB": ("recorder", 0.48)}),
        # only the first token (sorted) is read past the cap
        ([A_BOOK], 1, {"tokA": ("recorder", 0.5), "tokB": NONE}),
        # no snapshot in the last 2 h: no recorder book
        ([make_band_snapshot(ts=NOW - 3 * H)], 20, {"tokA": NONE, "tokB": NONE}),
    ],
)
def test_recorder_books_price_open_bets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    books: list[EventBase],
    cap: int,
    expected: dict[str, tuple[Any, Any]],
) -> None:
    monkeypatch.setattr(explorer_cli, "_RECORDER_MAX", cap)
    assert _prices(_books_app(tmp_path, books)) == expected


def test_recorder_marks_are_reused_for_30_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _books_app(tmp_path, [make_band_snapshot(ts=NOW - 5 * M)])
    reads: list[datetime] = []
    real = explorer_cli._read_recorder  # pyright: ignore[reportPrivateUsage]

    async def counted(path: Path, tokens: Any, markets: Any, now: datetime, clock: Any) -> Any:
        reads.append(now)
        return await real(path, tokens, markets, now, clock)

    monkeypatch.setattr(explorer_cli, "_read_recorder", counted)
    clock = cast(FixedClock, app._clock)  # pyright: ignore[reportPrivateUsage]
    _prices(app)
    clock.set(NOW + 30 * S)
    _prices(app)
    clock.set(NOW + 31 * S)
    _prices(app)
    assert reads == [NOW, NOW + 31 * S]


# --- live price views -----------------------------------------------------------------------


class AnyMarketHttp:
    """Gamma knows every asked market (open, tokens ``<cid>-0``/``-1``); the CLOB quotes all."""

    async def get(self, url: str, params: Sequence[tuple[str, str]]) -> HttpReply:
        cids = [v for k, v in params if k == "condition_ids"]
        body = [
            {**LAKERS, "conditionId": c, "clobTokenIds": json.dumps([f"{c}-0", f"{c}-1"])}
            for c in cids
        ]
        return HttpReply(200, json.dumps(body))

    async def post(self, url: str, body: object) -> HttpReply:
        tokens = [cast(dict[str, str], item)["token_id"] for item in cast(list[object], body)]
        return HttpReply(200, json.dumps(dict.fromkeys(tokens, "0.5")))


class HeldBack(LivePrices):
    """Holds submitted work until ``flush``, which runs it in reverse order."""

    def __init__(self, clock: FixedClock) -> None:
        super().__init__(AnyMarketHttp(), clock)
        self.hold = True
        self.held: list[Any] = []

    def _submit(self, work: Any) -> Any:
        if not self.hold:
            return super()._submit(work)
        self.held.append(work)
        return Future[None]()

    def flush(self) -> None:
        self.hold = False
        for work in reversed(self.held):
            super()._submit(work).result(timeout=5)


def test_interleaved_views_keep_both_pages(tmp_path: Path) -> None:
    live = HeldBack(FixedClock(NOW))
    live.view(["A"], ["A-0"], wait=0)
    live.view(["B"], ["B-0"], wait=0)
    live.hold = False
    live.start()
    try:
        live.flush()
        prices = {t: live.cache.get(t) for t in ("A-0", "B-0")}
    finally:
        live.stop()
    assert live.cache.market("A") is not None and live.cache.market("B") is not None
    assert {t: None if p is None else p.source for t, p in prices.items()} == {
        "A-0": "clob",
        "B-0": "clob",
    }


def test_views_older_than_the_ttl_are_dropped(tmp_path: Path) -> None:
    clock = FixedClock(NOW)
    live = LivePrices(AnyMarketHttp(), clock)
    live.start()
    try:
        live.view(["A"], ["A-0"], wait=5)
        clock.set(NOW + 16 * M)
        live.view(["B"], ["B-0"], wait=5)
    finally:
        live.stop()
    assert (live.cache.market("A"), live.cache.get("A-0")) == (None, None)
    assert live.cache.market("B") is not None


class AskedHttp(AnyMarketHttp):
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def get(self, url: str, params: Sequence[tuple[str, str]]) -> HttpReply:
        self.asked += [v for k, v in params if k == "condition_ids"]
        return await super().get(url, params)


@pytest.mark.parametrize(
    ("live", "name"),
    [
        (True, ("Lakers vs. Celtics", "Celtics")),
        (False, ("NBA · LAL vs BOS · 27 Nov", "outcome 1")),
    ],
)
def test_signals_rows_take_gamma_names_for_markets_named_nowhere_else(
    tmp_path: Path, live: bool, name: tuple[str, str]
) -> None:
    cid = "0x" + "d1" * 32
    nba = order(1, token=f"{cid}-1", cid=cid, slug="nba-lal-bos-2026-11-27")
    events = asyncio.run(stored_run([moneyline(), smart_set(5), nba, order(2)]))
    http = AskedHttp()
    prices = LivePrices(http, FixedClock(NOW)) if live else None
    if prices is not None:
        prices.start()
    try:
        app = _app(tmp_path, events, live=prices)
        rows = cast(dict[str, Any], app.handle(SIGNALS, {}))["rows"]
    finally:
        if prices is not None:
            prices.stop()
    named = {r["condition_id"]: (r["title"], r["market_outcome"]) for r in rows}
    assert named == {cid: name, "0xcond1": ("Arsenal vs Chelsea?", "Arsenal")}
    assert set(http.asked) == ({cid} if live else set())  # the paper store names 0xcond1


class BlockingLive(LivePrices):
    """A ``view`` that waits until ``release``, as a slow Gamma fetch would."""

    def __init__(self) -> None:
        super().__init__(AnyMarketHttp(), FixedClock(NOW))
        self.entered = threading.Event()
        self.release = threading.Event()

    def view(self, markets: Any, tokens: Any, *, wait: float) -> None:
        self.entered.set()
        self.release.wait(timeout=10)


def test_a_refresh_applies_while_a_signals_request_waits_on_names(tmp_path: Path) -> None:
    cid = "0x" + "d1" * 32
    inputs = [
        moneyline(),
        smart_set(5),
        order(1, token=f"{cid}-1", cid=cid, slug="nba-lal-bos-2026-11-27"),
        order(2),
        order(3, size="50", seen=T0 - H + M),
    ]
    stored = asyncio.run(stored_run(inputs))
    cut = stored.index(inputs[-1])
    clock, live = FixedClock(NOW), BlockingLive()
    live.start()
    try:
        app = _app(tmp_path, stored[:cut], clock=clock, live=live)
        got: dict[str, Any] = {}
        request = threading.Thread(target=lambda: got.update(body=app.handle(SIGNALS, {})))
        request.start()
        assert live.entered.wait(timeout=5)
        asyncio.run(_write(tmp_path / "paper.sqlite", stored[cut:]))
        clock.set(NOW + M)
        refresh = threading.Thread(target=lambda: got.update(refreshed=app.refresh_paper()))
        refresh.start()
        refresh.join(timeout=5)
        assert not refresh.is_alive() and got["refreshed"]
        assert request.is_alive()  # still waiting on names
        live.release.set()
        request.join(timeout=5)
    finally:
        live.release.set()
        live.stop()
    assert len(got["body"]["rows"]) == 2  # built before the refresh
    assert len(cast(dict[str, Any], app.handle(SIGNALS, {}))["rows"]) == 3


# --- public mode (P1) -----------------------------------------------------------------------

ADDRESS = re.compile(r"0x[0-9a-f]{40}")
TWINS = ("0x1111" + "a" * 32 + "beef", "0x1111" + "b" * 32 + "beef")  # one short id


def _public_app(tmp: Path, *, paper_store: bool = True) -> App:
    """``_context_app``'s stores (plus two wallets sharing a short id) served with ``--public``."""
    wallet_events = [*(trades_of(w) for w in (W1, W2, *TWINS)), NEW, OLD]
    asyncio.run(_write(tmp / "wallets.sqlite", wallet_events))
    if paper_store:
        asyncio.run(_write(tmp / "paper.sqlite", STRATEGY_PAPER))
    paper = PaperConfig.model_validate(
        {
            "wallets_config": str(tmp / "wallets.toml"),
            "store_path": str(tmp / "paper.sqlite"),
            "followings": FOLLOWINGS,
            "portfolio": {"bankroll": 5000, "max_open": 10},
        }
    )
    cfg = WalletsConfig(store_path=tmp / "wallets.sqlite", scorers=(PNL1, PNL2))
    app = App(cfg, FixedClock(NOW), paper, public=True)
    app.load()
    return app


def _short(w: str) -> str:
    return w[:6] + "…" + w[-4:]


PUBLIC_ROUTES: list[tuple[str, dict[str, str]]] = [
    ("/api/health", {}),
    ("/api/meta", {}),
    ("/api/strategies", {}),
    ("/api/strategy/f1", {}),
    ("/api/strategy/f1/signals", {"orders": "all"}),
    ("/api/strategy/f1/signals", {"wallet": _short(W1)}),
    ("/api/strategy/f1/wallets", {}),
    ("/api/paper", {}),
    ("/api/paper/f1", {}),
    ("/api/wallets", {"scope": "all", "rank_to": "100000"}),
    ("/api/wallet", {"wallet": W1}),
    ("/api/wallet", {"wallet": _short(W1), "strategy": "f1"}),
    ("/api/markets", {"scope": "all"}),
    ("/api/market", {"cid": "0xcond1", "scope": "all"}),
    ("/api/market", {"cid": "0xcond1", "strategy": "f1"}),
]


def test_public_responses_hold_no_full_address_or_local_path(tmp_path: Path) -> None:
    app = _public_app(tmp_path)
    for route, q in PUBLIC_ROUTES:
        text = json.dumps(app.handle(route, q), ensure_ascii=False)
        assert not ADDRESS.search(text), route
        assert str(tmp_path) not in text and ".sqlite" not in text, route
    assert cast(dict[str, Any], app.handle("/api/paper", {}))["store"] is None
    with pytest.raises(BadRequest) as e:  # W2 is not followed by f1; the message names it
        app.handle("/api/wallet", {"wallet": W2, "strategy": "f1"})
    assert _short(W2) in str(e.value) and not ADDRESS.search(str(e.value))


def test_public_paper_missing_names_no_path(tmp_path: Path) -> None:
    app = _public_app(tmp_path, paper_store=False)
    for route in ("/api/paper", "/api/strategies"):
        text = json.dumps(app.handle(route, {}))
        assert "no paper data" in text and str(tmp_path) not in text
    with pytest.raises(BadRequest) as e:
        app.handle("/api/strategy/f1", {})
    assert str(tmp_path) not in str(e.value)


def test_public_short_ids_resolve_and_ambiguous_ones_are_refused(tmp_path: Path) -> None:
    app = _public_app(tmp_path)
    w = cast(dict[str, Any], app.handle("/api/wallet", {"wallet": _short(W1)}))
    assert (w["wallet"], w["bets"][0]["wallet"]) == (_short(W1), _short(W1))
    rows = cast(dict[str, Any], app.handle(SIGNALS, {"wallet": _short(W1)}))["rows"]
    assert rows and {r["wallet"] for r in rows} == {_short(W1)}
    with pytest.raises(BadRequest, match="ambiguous"):
        app.handle("/api/wallet", {"wallet": _short(TWINS[0])})


def test_public_mode_ignores_set_scope_and_orders_and_caps_sizes(tmp_path: Path) -> None:
    app = _public_app(tmp_path)
    meta = cast(dict[str, Any], app.handle("/api/meta", {}))
    assert meta["public"] is True
    assert [s["id"] for s in meta["sets"]["sports_pnl@1"]] == [str(NEW.event_id)]

    def ranked(q: dict[str, str]) -> list[tuple[str, int]]:
        return [(r["wallet"], r["rank"]) for r in cast(list[Any], app.handle("/api/wallets", q))]

    assert ranked({}) == [(_short(W1), 1), (_short(W2), 2)]
    for q in ({"set": str(OLD.event_id)}, {"scope": "all"}, {"rank_to": "9" * 50}):
        assert ranked(q) == ranked({})
    w = cast(dict[str, Any], app.handle("/api/wallet", {"wallet": W1, "set": str(OLD.event_id)}))
    assert w["ranks"]["sports_pnl@1"]["rank"] == 1  # the current set's rank, not OLD's 2
    signals = cast(dict[str, Any], app.handle(SIGNALS, {"orders": "all"}))
    assert signals["orders"] == "set"
    with pytest.raises(BadRequest, match="at most 90 days"):
        app.handle("/api/wallets", {"start": "2026-01-01", "end": "2026-12-01"})


def _signals_inputs() -> list[EventBase]:
    small = [order(n, size="50", seen=T0 - 3 * H + n * M) for n in range(3)]
    band = [order(n, price="0.95", seen=T0 - 2 * H + n * M) for n in range(3, 5)]
    return [moneyline(), smart_set(5), *small, *band, order(5, seen=T0 - H)]


@pytest.mark.parametrize("limit", ["100000", "+100000", " 100000", "100_000"])
def test_public_signals_rows_are_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    monkeypatch.setitem(public.CAPS, "limit", 2)
    app = _app(tmp_path, asyncio.run(stored_run(_signals_inputs())), public_mode=True)
    body = cast(dict[str, Any], app.handle(SIGNALS, {"limit": limit}))
    assert (len(body["rows"]), body["total"]) == (2, 6)


def test_public_lists_are_cut_and_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(public, "ROWS", 4)
    app = _app(tmp_path, asyncio.run(stored_run(_signals_inputs())), public_mode=True)
    body = cast(dict[str, Any], app.handle(SIGNALS, {}))
    assert len(body["rows"]) == 4 and "rows" in body["truncated"]


def _serve(
    app: App, requests: Sequence[tuple[str, str]], gate: public.Gate | None = None
) -> list[Any]:
    """``(status, headers, body)`` of each request to the app's server on loopback."""
    out: list[Any] = []
    with explorer_cli._Server(0, app) as server:  # pyright: ignore[reportPrivateUsage]
        if gate is not None:
            server.gate = gate
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            for method, path in requests:
                conn.request(method, path)
                reply = conn.getresponse()
                out.append((reply.status, dict(reply.getheaders()), reply.read()))
            conn.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    return out


def test_public_server_reload_errors_and_headers(tmp_path: Path) -> None:
    app = _public_app(tmp_path)
    wallet = "/api/wallet?wallet=" + quote(_short(TWINS[0]))
    replies = _serve(
        app,
        [
            ("POST", "/api/reload"),
            ("GET", "/api/reload"),
            ("GET", wallet),
            ("GET", "/"),
            ("GET", "/api/meta"),
        ],
    )
    (post, *_), (get, *_), (amb, amb_h, amb_body), (_, page_h, page), (meta, meta_h, _) = replies
    assert (post, get, amb, meta) == (404, 404, 400, 200)
    error = json.loads(amb_body)["error"]
    assert "ambiguous" in error and not ADDRESS.search(error)
    script = re.search(rb"<script>(.*?)</script>", page, re.S)
    assert script is not None
    digest = base64.b64encode(hashlib.sha256(script.group(1)).digest()).decode()
    for h in (amb_h, page_h, meta_h):
        assert f"script-src 'sha256-{digest}'" in h["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in h["Content-Security-Policy"]
        assert (h["X-Content-Type-Options"], h["X-Frame-Options"]) == ("nosniff", "DENY")
        assert (h["Referrer-Policy"], h["Server"]) == ("no-referrer", "explorer")
    assert (meta_h["Cache-Control"], amb_h["Cache-Control"]) == ("public, max-age=30", "no-store")


@pytest.mark.parametrize(
    ("error", "logged"),
    [(BrokenPipeError(), "client disconnected"), (RuntimeError("boom"), "RuntimeError: boom")],
)
def test_a_client_that_left_is_logged_in_one_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    logged: str,
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise error

    monkeypatch.setattr(explorer_cli._Handler, "_send", fail)  # pyright: ignore[reportPrivateUsage]
    caplog.set_level("INFO", "polymake.explorer_cli")
    with pytest.raises(http.client.RemoteDisconnected):
        _serve(_app(tmp_path, None), [("GET", "/api/meta")])
    assert logged in caplog.text
    assert ("Traceback" in caplog.text) is not isinstance(error, BrokenPipeError)


def test_a_full_public_server_turns_requests_away(tmp_path: Path) -> None:
    ((status, _, body),) = _serve(_public_app(tmp_path), [("GET", "/api/meta")], public.Gate(0))
    assert (status, json.loads(body)["error"]) == (503, "busy, try again shortly")


def test_the_local_server_keeps_its_headers(tmp_path: Path) -> None:
    ((status, h, _),) = _serve(_app(tmp_path, None), [("GET", "/api/meta")])
    assert (status, h["Cache-Control"]) == (200, "no-store")
    assert "Content-Security-Policy" not in h and h["Server"] != "explorer"


class CountingHttp(AnyMarketHttp):
    """``AnyMarketHttp`` that records every market and token it is asked for."""

    def __init__(self) -> None:
        self.markets: list[str] = []
        self.tokens: list[str] = []

    async def get(self, url: str, params: Sequence[tuple[str, str]]) -> HttpReply:
        self.markets += [v for k, v in params if k == "condition_ids"]
        return await super().get(url, params)

    async def post(self, url: str, body: object) -> HttpReply:
        self.tokens += [cast(dict[str, str], x)["token_id"] for x in cast(list[object], body)]
        return await super().post(url, body)


def test_public_live_prices_fetch_within_the_budget() -> None:
    clock = FixedClock(NOW)
    http = CountingHttp()
    budget = public.PriceBudget(max_markets=150, max_tokens=300)
    live = LivePrices(http, clock, budget=budget)
    live.start()
    try:
        for i in range(40):  # 40 page views, each showing 20 new markets and 20 new tokens
            live.view([f"m{i}-{j}" for j in range(20)], [f"t{i}-{j}" for j in range(20)], wait=5)
        first = (set(http.markets), set(http.tokens))
        big = [f"big{j}" for j in range(120)]
        live.view(big, [], wait=5)  # the minute's budget is spent: nothing new is fetched
        later = set(http.markets)
        clock.set(NOW + M)
        live.view(big, [], wait=5)
        watched = (len(live._markets), len(live._tokens))  # pyright: ignore[reportPrivateUsage]
    finally:
        live.stop()
    assert (len(first[0]), len(first[1])) == (200, 400)  # 200 markets, 400 tokens a minute
    assert later == first[0]
    assert len(set(http.markets) - first[0]) == 50  # at most 50 new markets per page view
    assert watched == (150, 300)  # the least recently shown are dropped


def test_public_flag() -> None:
    assert _parser().parse_args(["--config", "x", "--public"]).public is True
    assert _parser().parse_args(["--config", "x"]).public is False
