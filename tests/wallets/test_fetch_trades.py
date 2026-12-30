"""S11a: per-wallet trades fetch (plan docs/plans/phase2-wallets.md, step S11a).

Fixtures are the recordings ``v2_trades_user_p1/_p2.json`` behind a scripted fake
``DataApiSource`` (no network). Cursors and terminal pages are synthetic.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from polymake.events.base import EventBase
from polymake.events.primitives import Component
from polymake.events.wallet import WalletTrade, WalletTradesFetched, WalletTradesPayload
from polymake.wallets import fetch
from polymake.wallets.data_api import DataApiError, DataApiResponse, DataApiSource
from polymake.wallets.fetch import PAGE_CAP, FetchReport, fetch_trades
from polymake.wallets.history import fold
from polymake.wallets.parse import parse_trade

from ..conftest import T0, FixedClock
from .stored import index_of

_FIX = Path(__file__).resolve().parent.parent / "fixtures" / "data_api"
W = "0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e"
OTHER = "0x" + "2" * 40
Row = dict[str, Any]


async def run_fetch_trades(
    src: DataApiSource, wallets: list[str], stored: Sequence[EventBase], **kw: Any
) -> tuple[list[WalletTradesFetched], FetchReport]:
    return await fetch.run_fetch_trades(src, wallets, await index_of(stored), **kw)


async def trade_watermarks(events: Sequence[EventBase]) -> dict[str, datetime]:
    return (await index_of(events)).trade_marks


def _rows(name: str) -> list[Row]:
    return json.loads((_FIX / f"v2_trades_user_{name}.json").read_text())["data"]


def _trade(row: Row) -> WalletTrade:
    """Expected trade: the row re-read with exact decimals, as the real client parses it."""
    return parse_trade(json.loads(json.dumps(row), parse_float=Decimal))


def _chain(*pages: list[Row]) -> list[str]:
    """Pages linked by cursors c1, c2, ...; the last one is a synthetic terminal page."""
    out: list[str] = []
    for i, rows in enumerate(pages):
        nxt = f"c{i + 1}" if i + 1 < len(pages) else None
        pag = {"has_more": nxt is not None, "next_cursor": nxt}
        out.append(json.dumps({"data": rows, "pagination": pag}))
    return out


class Scripted:
    """Serves ``scripts[user]`` pages; users in ``fail`` raise."""

    def __init__(self, scripts: dict[str, list[str]], fail: frozenset[str] = frozenset()):
        self.scripts = scripts
        self.fail = fail
        self.calls: list[dict[str, str]] = []

    async def get(self, path: str, params: Mapping[str, str]) -> DataApiResponse:
        assert path == "/v2/trades"
        self.calls.append(dict(params))
        if params["user"] in self.fail:
            raise DataApiError("boom", status=503)
        idx = int(params["cursor"][1:]) if "cursor" in params else 0
        return DataApiResponse(url=path, status=200, text=self.scripts[params["user"]][idx])

    def starts(self, user: str) -> list[str]:
        return [p["start"] for p in self.calls if p["user"] == user and "cursor" not in p]


def _both_pages() -> list[Row]:
    return _rows("p1") + _rows("p2")


async def test_p1_p2_give_one_event_with_all_rows_and_exact_params() -> None:
    since = T0 - timedelta(days=3)
    src = Scripted({W: _chain(_rows("p1"), _rows("p2"), [])})
    ev = await fetch_trades(src, W, since=since)
    assert ev is not None
    assert ev.payload.wallet == W and ev.payload.since == since and not ev.payload.capped
    assert list(ev.payload.trades) == [_trade(r) for r in _both_pages()]
    start = str(int(since.timestamp()))
    base = {"user": W, "taker_only": "false", "start": start, "limit": "1000"}
    assert src.calls == [base, {**base, "cursor": "c1"}, {**base, "cursor": "c2"}]


async def test_start_is_floor_or_watermark_minus_1d_whichever_is_later() -> None:
    floor = datetime(2026, 11, 25, tzinfo=UTC)
    # No watermark: start is the floor.
    src = Scripted({W: _chain(_rows("p1"), [])})
    events, _ = await run_fetch_trades(
        src, [W], [], floor=floor, clock=FixedClock(), store_leagues=("*",)
    )
    assert src.starts(W) == [str(int(floor.timestamp()))]
    assert len(events) == 1

    # Watermark well above floor + 1 d: start is watermark - 86400 s.
    stored = events
    wm = (await trade_watermarks(stored))[W]
    assert wm == max(_trade(r).at for r in _rows("p1"))
    src = Scripted({W: _chain([])})
    await run_fetch_trades(src, [W], stored, floor=floor, clock=FixedClock(), store_leagues=("*",))
    assert src.starts(W) == [str(int(wm.timestamp()) - 86400)]

    # A floor later than watermark - 1 d wins.
    late = wm - timedelta(hours=1)
    src = Scripted({W: _chain([])})
    await run_fetch_trades(src, [W], stored, floor=late, clock=FixedClock(), store_leagues=("*",))
    assert src.starts(W) == [str(int(late.timestamp()))]


async def test_repeated_row_stored_once_and_leagues_counted() -> None:
    p1, p2 = copy.deepcopy(_rows("p1")), copy.deepcopy(_rows("p2"))
    p2.append(copy.deepcopy(p1[0]))  # the same trade shows up again on page 2
    src = Scripted({W: _chain(p1, p2, [])})
    events, report = await run_fetch_trades(
        src, [W], [], floor=T0 - timedelta(days=30), clock=FixedClock(), store_leagues=("*",)
    )
    (ev,) = events
    assert len(ev.payload.trades) == 10
    assert report.new == 10 and report.failed == 0
    assert report.rows_by_league == {"nba": 5, "nhl": 5}  # every league is stored
    assert report.requests == len(src.calls) == 3


async def test_stored_rows_are_not_stored_again() -> None:
    pages = _chain(_rows("p1"), _rows("p2"), [])
    clock, floor = FixedClock(), T0 - timedelta(days=30)
    events1, r1 = await run_fetch_trades(
        Scripted({W: pages}), [W], [], floor=floor, clock=clock, store_leagues=("*",)
    )
    events2, r2 = await run_fetch_trades(
        Scripted({W: pages}), [W], events1, floor=floor, clock=clock, store_leagues=("*",)
    )
    assert r1.new == 10 and r1.unchanged == 0
    assert r2.new == 0 and r2.unchanged == 10
    assert events2[0].payload.trades == ()


async def test_page_cap_sets_capped() -> None:
    base = _rows("p1")[0]
    pages = [
        [{**copy.deepcopy(base), "timestamp": base["timestamp"] - i, "transaction_hash": f"0x{i}"}]
        for i in range(PAGE_CAP + 1)
    ]
    src = Scripted({W: _chain(*pages)})
    ev = await fetch_trades(src, W, since=T0 - timedelta(days=1))
    assert ev is not None and ev.payload.capped is True
    assert len(src.calls) == PAGE_CAP
    assert len(ev.payload.trades) == PAGE_CAP


async def test_failure_gives_none_and_other_wallets_continue() -> None:
    src = Scripted({W: _chain(_rows("p1"), []), OTHER: _chain([])}, fail=frozenset({OTHER}))
    assert await fetch_trades(src, OTHER, since=None) is None
    events, report = await run_fetch_trades(
        src, [W, OTHER], [], floor=T0 - timedelta(days=30), clock=FixedClock(), store_leagues=("*",)
    )
    assert [e.payload.wallet for e in events] == [W]
    assert report.fetched == 1 and report.failed == 1


async def test_trade_watermarks_max_at_across_events_per_wallet_utc() -> None:
    trades = [_trade(r) for r in _both_pages()]
    early, late = trades[-1], trades[0]  # newest first: trades[0] has the later `at`
    assert late.at > early.at

    def ev(wallet: str, ts: int, *rows: WalletTrade) -> WalletTradesFetched:
        payload = WalletTradesPayload(wallet=wallet, since=None, capped=False, trades=rows)
        return WalletTradesFetched(
            ts=T0 + timedelta(seconds=ts), source=Component.WALLETS, payload=payload
        )

    for first, second in ((early, late), (late, early)):  # either event order
        wm = await trade_watermarks([ev(W, 1, first), ev(OTHER, 2, early), ev(W, 3, second)])
        assert wm == {W: late.at, OTHER: early.at}
        assert wm[W].utcoffset() == timedelta(0)
    assert await trade_watermarks([]) == {}


# --- store_leagues filter and --full ------------------------------------------------


async def _run(
    store_leagues: tuple[str, ...], stored: list[WalletTradesFetched] | None = None, **kw: Any
) -> tuple[list[WalletTradesFetched], Any, Scripted]:
    src = Scripted({W: _chain(_rows("p1"), _rows("p2"), [])})
    events, report = await run_fetch_trades(
        src,
        [W],
        stored or [],
        floor=T0 - timedelta(days=30),
        clock=FixedClock(),
        store_leagues=store_leagues,
        **kw,
    )
    return events, report, src


async def test_store_leagues_keeps_only_listed_leagues_and_counts_drops() -> None:
    events, report, _ = await _run(("nba",))
    (ev,) = events
    assert len(ev.payload.trades) == 5
    assert report.rows_by_league == {"nba": 5}
    assert report.dropped_by_league == {"nhl": 5}
    assert report.new == 5


async def test_store_leagues_star_keeps_all_and_untagged_is_dropped_otherwise() -> None:
    _, report, _ = await _run(("*",))
    assert report.rows_by_league == {"nba": 5, "nhl": 5} and not report.dropped_by_league

    p1 = copy.deepcopy(_rows("p1"))
    p1[0]["event_slug"] = "some-politics-market"
    src = Scripted({W: _chain(p1, [])})
    kw: dict[str, Any] = {"floor": T0 - timedelta(days=30), "clock": FixedClock()}
    _, report = await run_fetch_trades(src, [W], [], store_leagues=("nba", "nhl"), **kw)
    assert report.dropped_by_league == {"untagged": 1}
    _, report = await run_fetch_trades(
        Scripted({W: _chain(p1, [])}), [W], [], store_leagues=("*",), **kw
    )
    assert report.rows_by_league.get("untagged") == 1


async def test_dropped_trades_are_not_counted_unchanged_and_full_ignores_watermark() -> None:
    first, _, _ = await _run(("*",))
    events, report, src = await _run(("nba",), first)
    assert report.new == 0 and report.unchanged == 5 and events[0].payload.trades == ()
    assert report.dropped_by_league == {"nhl": 5}
    assert src.starts(W) != [str(int((T0 - timedelta(days=30)).timestamp()))]  # from watermark

    events, report, src = await _run(("*",), first, full=True)
    assert src.starts(W) == [str(int((T0 - timedelta(days=30)).timestamp()))]  # the floor
    assert report.new == 0 and report.unchanged == 10  # unchanged rows still skipped


# --- scanned_through (watermark hold-back) -------------------------------------------


async def test_wallet_with_no_stored_trades_still_advances_its_watermark() -> None:
    newest = max(_trade(r).at for r in _both_pages())
    floor = datetime(2026, 11, 25, tzinfo=UTC)
    kw: dict[str, Any] = {"floor": floor, "clock": FixedClock(), "store_leagues": ("epl",)}
    src = Scripted({W: _chain(_rows("p1"), _rows("p2"), [])})
    events1, _ = await run_fetch_trades(src, [W], [], **kw)
    (ev,) = events1
    assert ev.payload.trades == ()  # all outside store_leagues
    assert ev.payload.scanned_through == newest
    assert await trade_watermarks(events1) == {W: newest}

    src2 = Scripted({W: _chain([])})
    await run_fetch_trades(src2, [W], events1, **kw)
    assert src2.starts(W) == [str(int((newest - timedelta(days=1)).timestamp()))]


async def test_trade_watermark_is_max_of_stored_and_scanned_through_and_old_events_parse() -> None:
    trade = _trade(_rows("p1")[0])

    def ev(scanned: datetime | None) -> WalletTradesFetched:
        payload = WalletTradesPayload(
            wallet=W, since=None, capped=False, trades=(trade,), scanned_through=scanned
        )
        return WalletTradesFetched(ts=T0, source=Component.WALLETS, payload=payload)

    later = trade.at + timedelta(hours=5)
    assert await trade_watermarks([ev(later)]) == {W: later}
    assert await trade_watermarks([ev(trade.at - timedelta(hours=5))]) == {W: trade.at}
    assert await trade_watermarks([ev(None)]) == {W: trade.at}
    old = WalletTradesPayload.model_validate(
        {"wallet": W, "since": None, "capped": False, "trades": []}
    )
    assert old.scanned_through is None


async def test_refetch_that_only_adds_names_stores_no_trade_twice() -> None:
    pages = _chain(_rows("p1"), _rows("p2"), [])
    clock, floor = FixedClock(), T0 - timedelta(days=30)
    kw: dict[str, Any] = {"floor": floor, "clock": clock, "store_leagues": ("*",)}
    events1, _ = await run_fetch_trades(Scripted({W: pages}), [W], [], **kw)
    assert all(t.title and t.outcome for t in events1[0].payload.trades)
    # As stored before names existed: same trades, no names.
    nameless = tuple(
        t.model_copy(update={"title": None, "outcome": None}) for t in events1[0].payload.trades
    )
    old = events1[0].model_copy(
        update={"payload": events1[0].payload.model_copy(update={"trades": nameless})}
    )
    events2, r2 = await run_fetch_trades(Scripted({W: pages}), [W], [old], **kw)
    assert r2.new == 0 and r2.unchanged == 10
    assert events2[0].payload.trades == ()
    assert len(fold([old, *events1]).trades[W]) == 10
