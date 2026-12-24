"""Paper tab views: closed trades, open positions, anomalies and mark states."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest

from polymake.events.base import EventBase
from polymake.explorer.paper import Marks, PaperBook
from tests.conftest import T0
from tests.explorer.paper_events import (
    DEFAULT,
    LIMITS,
    W1,
    entry,
    exit_,
    market,
    settled,
    us_fee,
)

D = Decimal
H = timedelta(hours=1)
M = timedelta(minutes=1)


def book(*events: EventBase) -> PaperBook:
    return PaperBook([market(), *events], LIMITS, DEFAULT, us_fee)


def marks(
    bids: Mapping[str, Decimal] | None = None,
    marked_at: Mapping[str, datetime] | None = None,
    newest: Mapping[str, datetime] | None = None,
) -> Marks:
    return Marks(T0, 15 * M, bids or {}, marked_at or {}, newest or marked_at or {})


def rows(detail: Any, key: str) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], detail[key])


@pytest.mark.parametrize(
    ("closes", "closed_by", "proceeds", "fees", "pnl"),
    [
        ([settled("100", "1", T0 + 2 * H)], ["settled won"], 100.0, 1.67, 58.33),
        (exit_(1, "100", "0.70", "1.46", T0 - H), ["take_profit"], 70.0, 3.13, 26.87),
        (
            [*exit_(1, "40", "0.70", "0.58", T0 - H), settled("60", "0", T0 + 2 * H)],
            ["take_profit", "settled lost"],
            28.0,
            2.25,
            -14.25,
        ),
    ],
)
def test_closed_trade_adds_up_to_the_portfolio(
    closes: list[EventBase], closed_by: list[str], proceeds: float, fees: float, pnl: float
) -> None:
    detail = book(*entry(), *closes).detail("f1", marks())
    assert detail is not None
    (trade,) = cast(list[dict[str, Any]], detail["trades"])
    assert (trade["title"], trade["outcome"], trade["condition_id"]) == (
        "Arsenal vs Chelsea?",
        "Arsenal",
        "0xcond1",
    )
    assert (trade["avg_price"], trade["shares"], trade["cost"]) == (0.4, 100.0, 40.0)
    assert trade["closed_by"] == closed_by
    assert (trade["proceeds"], trade["fees"], trade["pnl"]) == (proceeds, fees, pnl)
    assert (trade["wallet"], trade["rank"], trade["wallet_set"]) == (W1, 3, "sports_pnl@1")
    assert detail["positions"] == []
    assert (detail["realized"], detail["fees"], detail["equity"]) == (pnl, fees, 10000 + pnl)
    assert detail["open"] == 0 and detail["closed"] == 1


def test_open_position_after_a_partial_exit() -> None:
    events = [*entry(), *exit_(1, "40", "0.70", "0.58", T0 - H)]
    detail = book(*events).detail("f1", marks({"tokA": D("0.50")}, {"tokA": T0 - 2 * M}))
    (pos,) = rows(detail, "positions")
    assert (pos["outcome"], pos["shares"], pos["avg_cost"], pos["cost"], pos["fees"]) == (
        "Arsenal",
        60.0,
        0.4,
        24.0,
        1.0,
    )
    assert pos["exit_plan"] == {"exit_at": None, "take_profit": 0.7, "stop_loss": None}
    assert pos["opened_at"] == (T0 - 3 * H).isoformat()
    # 60 x 0.50 - 24 - 1.002; selling costs 0.0695 x 60 x 0.25 = 1.04 (cents)
    assert (pos["mark"], pos["mark_state"], pos["mark_age_s"]) == (0.5, "bid", 120)
    assert (pos["unrealized"], pos["if_sold_now"], pos["realized"]) == (5.0, 3.96, 10.75)
    assert (pos["wallet"], pos["rank"]) == (W1, 3)
    assert rows(detail, "trades") == []
    assert detail is not None
    assert (detail["open"], detail["unrealized"], detail["unmarked"]) == (1, 5.0, 0)


@pytest.mark.parametrize(
    ("m", "expected"),
    [
        # Without a fresh bid the position is at cost: unrealized = if sold now = -entry fees.
        (marks(), (None, -1.67, -1.67, "no_book", None, 1)),
        (marks(marked_at={"tokA": T0}), (None, -1.67, -1.67, "no_bid", 0, 1)),
        (marks(newest={"tokA": T0 - 16 * M}), (None, -1.67, -1.67, "stale", 960, 1)),
        # recent book events without a valid book: a feed break
        (marks(newest={"tokA": T0 - M}), (None, -1.67, -1.67, "no_book", 60, 1)),
        # 100 x 0.50 - 40 - 1.67; selling costs 0.0695 x 100 x 0.25 = 1.74
        (
            marks({"tokA": D("0.50")}, {"tokA": T0 - 14 * M}),
            (0.5, 8.33, 6.59, "bid", 840, 0),
        ),
    ],
)
def test_positions_without_a_fresh_bid_are_at_cost(m: Marks, expected: Any) -> None:
    detail = book(*entry()).detail("f1", m)
    assert detail is not None
    (pos,) = rows(detail, "positions")
    keys = ("mark", "unrealized", "if_sold_now", "mark_state", "mark_age_s")
    assert (*(pos[k] for k in keys), detail["unmarked"]) == expected
    assert (detail["unrealized"], detail["if_sold_now"]) == expected[1:3]
    assert pos["name"] == "Arsenal vs Chelsea? · Arsenal"


def test_closed_trades_and_open_realized_add_up() -> None:
    events = [
        *entry(at=T0 - 5 * H),
        *exit_(1, "100", "0.70", "1.46", T0 - 4 * H),  # +26.87
        *entry(n=1, at=T0 - 3 * H),
        settled("100", "0", T0 - 2 * H, n=1),  # -41.67
        *entry(token="tokB", n=2, at=T0 - 3 * H),
        *exit_(2, "40", "0.70", "0.58", T0 - H, token="tokB", n=2),  # +10.75, 60 left
    ]
    detail = book(*events).detail("f1", marks())
    assert detail is not None
    trades, positions = rows(detail, "trades"), rows(detail, "positions")
    assert [t["pnl"] for t in trades] == [26.87, -41.67]
    assert [(p["outcome"], p["shares"], p["realized"]) for p in positions] == [
        ("Chelsea", 60.0, 10.75)
    ]
    total = sum(D(str(t["pnl"])) for t in trades) + sum(D(str(p["realized"])) for p in positions)
    assert float(total) == detail["realized"] == -4.05
    assert detail["realized_by_day"] == [{"day": T0.date().isoformat(), "pnl": -4.05}]
    assert (detail["closed"], detail["won"], detail["lost"], detail["open"]) == (2, 1, 1, 1)


@pytest.mark.parametrize(
    ("events", "pnl", "trade_fees", "fees"),
    [
        # A second entry on a held token merges into the first entry's trade.
        (
            [*entry(), *entry(n=1, at=T0 - 2 * H), settled("200", "1", T0)],
            116.66,
            3.34,
            3.34,
        ),
        # An exit fill above the shares held closes the position; its proceeds all count.
        ([*entry(), *exit_(1, "120", "0.70", "1.75", T0 - H)], 40.58, 3.42, 3.42),
        # An exit fill with nothing held: its fee is paid, but it belongs to no trade.
        (
            [*entry(), settled("100", "1", T0 - 2 * H), *exit_(1, "50", "0.70", "0.73", T0 - H)],
            58.33,
            1.67,
            2.40,
        ),
    ],
)
def test_anomalies(events: list[EventBase], pnl: float, trade_fees: float, fees: float) -> None:
    detail = book(*events).detail("f1", marks())
    assert detail is not None
    (trade,) = rows(detail, "trades")
    assert (trade["pnl"], trade["fees"]) == (pnl, trade_fees)
    assert (detail["realized"], detail["fees"]) == (pnl, fees)
    assert len(cast(list[str], detail["anomalies"])) == 1
    assert detail["positions"] == []


def test_open_tokens_and_unknown_portfolio() -> None:
    b = book(*entry(), *entry(token="tokB", n=1))
    assert b.open_tokens() == ["tokA", "tokB"]
    assert b.detail("nope", marks()) is None


_STREAM: list[EventBase] = [
    market(),
    *entry(at=T0 - 5 * H),
    # settles a portfolio before its first intent: an anomaly there
    settled("10", "1", T0 - 5 * H, n=2, portfolio="zeta"),
    *exit_(1, "40", "0.70", "0.58", T0 - 4 * H),
    *entry(token="tokB", n=1, at=T0 - 3 * H),
    *entry(n=2, at=T0 - 3 * H, portfolio="zeta"),  # portfolios not in the limits
    *entry(n=3, at=T0 - 3 * H, portfolio="alpha"),
    settled("60", "1", T0 - 2 * H),
    settled("100", "0", T0 - H, token="tokB", n=1),
]


@pytest.mark.parametrize("k", range(len(_STREAM) + 1))
def test_an_incremental_fold_on_a_copy_equals_one_fold(k: int) -> None:
    whole = PaperBook(_STREAM, LIMITS, DEFAULT, us_fee)
    first = PaperBook(_STREAM[:k], LIMITS, DEFAULT, us_fee)
    m = marks({"tokA": D("0.50")}, {"tokA": T0 - M})
    kept = [first.detail(n, m) for n in first.names]
    split = first.copy()
    split.extend(_STREAM[k:])
    assert [first.detail(n, m) for n in first.names] == kept  # the copy took the changes
    assert split.names == whole.names == ["f1", "alpha", "zeta"]
    for name in whole.names:
        assert split.detail(name, m) == whole.detail(name, m)
        assert split.realized_series(name) == whole.realized_series(name)
    zeta = whole.detail("zeta", m)
    assert zeta is not None and len(cast(list[str], zeta["anomalies"])) == 1


def test_a_market_held_on_both_outcomes_lists_two_positions() -> None:
    b = book(
        *entry(at=T0 - 3 * H),
        *entry(token="tokB", n=1, at=T0 - 2 * H),
        *entry(token="tokB", n=2, at=T0 - 5 * H, portfolio="other"),
        settled("100", "0", T0 - H, token="tokB", n=2, portfolio="other"),
    )
    found = {x["portfolio"]: x for x in b.on_market("0xcond1", marks({"tokA": D("0.45")}))}
    assert [p["outcome"] for p in rows(found["f1"], "positions")] == ["Arsenal", "Chelsea"]
    assert [p["mark"] for p in rows(found["f1"], "positions")] == [0.45, None]
    assert rows(found["f1"], "trades") == []
    assert [t["closed_by"] for t in rows(found["other"], "trades")] == [["settled lost"]]
    assert b.on_market("0xother", marks()) == []
