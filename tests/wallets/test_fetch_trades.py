"""S11a: per-wallet trades fetch (plan docs/plans/phase2-wallets.md, step S11a).

Fixtures are the recordings ``v2_trades_user_p1/_p2.json`` behind a scripted fake
``DataApiSource`` (no network). Cursors and terminal pages are synthetic.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from polymake.events.primitives import Component
from polymake.events.wallet import WalletTrade, WalletTradesFetched, WalletTradesPayload
from polymake.wallets.data_api import DataApiError, DataApiResponse
from polymake.wallets.fetch import PAGE_CAP, fetch_trades, run_fetch_trades, trade_watermarks
from polymake.wallets.parse import parse_trade

from ..conftest import T0, FixedClock

_FIX = Path(__file__).resolve().parent.parent / "fixtures" / "data_api"
W = "0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e"
OTHER = "0x" + "2" * 40
Row = dict[str, Any]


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
    events, _ = await run_fetch_trades(src, [W], [], floor=floor, clock=FixedClock())
    assert src.starts(W) == [str(int(floor.timestamp()))]
    assert len(events) == 1

    # Watermark well above floor + 1 d: start is watermark - 86400 s.
    stored = events
    wm = trade_watermarks(stored)[W]
    assert wm == max(_trade(r).at for r in _rows("p1"))
    src = Scripted({W: _chain([])})
    await run_fetch_trades(src, [W], stored, floor=floor, clock=FixedClock())
    assert src.starts(W) == [str(int(wm.timestamp()) - 86400)]

    # A floor later than watermark - 1 d wins.
    late = wm - timedelta(hours=1)
    src = Scripted({W: _chain([])})
    await run_fetch_trades(src, [W], stored, floor=late, clock=FixedClock())
    assert src.starts(W) == [str(int(late.timestamp()))]


async def test_repeated_row_stored_once_and_leagues_counted() -> None:
    p1, p2 = copy.deepcopy(_rows("p1")), copy.deepcopy(_rows("p2"))
    p2.append(copy.deepcopy(p1[0]))  # the same trade shows up again on page 2
    src = Scripted({W: _chain(p1, p2, [])})
    events, report = await run_fetch_trades(
        src, [W], [], floor=T0 - timedelta(days=30), clock=FixedClock()
    )
    (ev,) = events
    assert len(ev.payload.trades) == 10
    assert report.new == 10 and report.failed == 0
    assert report.rows_by_league == {"nba": 5, "nhl": 5}  # every league is stored
    assert report.requests == len(src.calls) == 3


async def test_stored_rows_are_not_stored_again() -> None:
    pages = _chain(_rows("p1"), _rows("p2"), [])
    clock, floor = FixedClock(), T0 - timedelta(days=30)
    events1, r1 = await run_fetch_trades(Scripted({W: pages}), [W], [], floor=floor, clock=clock)
    events2, r2 = await run_fetch_trades(
        Scripted({W: pages}), [W], events1, floor=floor, clock=clock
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
        src, [W, OTHER], [], floor=T0 - timedelta(days=30), clock=FixedClock()
    )
    assert [e.payload.wallet for e in events] == [W]
    assert report.fetched == 1 and report.failed == 1


def test_trade_watermarks_max_at_across_events_per_wallet_utc() -> None:
    trades = [_trade(r) for r in _both_pages()]
    early, late = trades[-1], trades[0]  # newest first: trades[0] has the later `at`
    assert late.at > early.at

    def ev(wallet: str, ts: int, *rows: WalletTrade) -> WalletTradesFetched:
        payload = WalletTradesPayload(wallet=wallet, since=None, capped=False, trades=rows)
        return WalletTradesFetched(
            ts=T0 + timedelta(seconds=ts), source=Component.WALLETS, payload=payload
        )

    for first, second in ((early, late), (late, early)):  # either event order
        wm = trade_watermarks([ev(W, 1, first), ev(OTHER, 2, early), ev(W, 3, second)])
        assert wm == {W: late.at, OTHER: early.at}
        assert wm[W].utcoffset() == timedelta(0)
    assert trade_watermarks([]) == {}
