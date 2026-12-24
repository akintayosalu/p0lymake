"""The explorer's routes over real (temporary) wallets and paper stores, read-only."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from polymake.contracts.plugins import PluginRef
from polymake.events.base import EventBase
from polymake.events.feed import FeedReason, FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.primitives import Component, Side
from polymake.events.wallet import (
    SmartWalletSet,
    SmartWalletSetPayload,
    WalletScore,
    WalletTrade,
    WalletTradesFetched,
    WalletTradesPayload,
)
from polymake.explorer_cli import App, BadRequest
from polymake.paper_config import PaperConfig
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.config import WalletsConfig
from tests.conftest import RUN1, T0, FixedClock, make_band_delta, make_band_snapshot
from tests.explorer.paper_events import FOLLOWINGS, entry, exit_, market, settled, smart_set

H = timedelta(hours=1)
M = timedelta(minutes=1)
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
    app = App(WalletsConfig(store_path=tmp / "wallets.sqlite"), FixedClock(now), paper)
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
