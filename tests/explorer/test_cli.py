"""The explorer's paper routes over a real (temporary) paper store, read-only."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from polymake.events.base import EventBase
from polymake.events.feed import FeedReason, FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.primitives import Component
from polymake.explorer_cli import App, BadRequest
from polymake.paper_config import PaperConfig
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.config import WalletsConfig
from tests.conftest import RUN1, T0, FixedClock, make_band_delta, make_band_snapshot
from tests.explorer.paper_events import entry, exit_, market, settled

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


def _app(tmp: Path, events: Sequence[EventBase] | None, now: Any = NOW) -> App:
    """An app over an empty wallets store and, unless ``events`` is None, a paper store."""
    asyncio.run(_write(tmp / "wallets.sqlite", []))
    if events is not None:
        asyncio.run(_write(tmp / "paper.sqlite", events))
    paper = PaperConfig.model_validate(
        {
            "wallets_config": str(tmp / "wallets.toml"),
            "store_path": str(tmp / "paper.sqlite"),
            "followings": [
                {
                    "name": "f1",
                    "rule": {"definition_id": "follow", "version": "1"},
                    "set": {"definition_id": "sports_pnl", "version": "1"},
                }
            ],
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
