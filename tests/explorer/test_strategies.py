"""Strategy views: titles, set sizes, win rates and the cumulative realized series."""

from __future__ import annotations

from typing import Any

import pytest

from polymake.backtest.config import FollowingConfig
from polymake.events.base import EventBase
from polymake.events.wallet import SmartWalletSet
from polymake.explorer.paper import Limits, Marks, PaperBook
from polymake.explorer.strategies import (
    StrategySpec,
    copied_by,
    followed,
    strategy_detail,
    strategy_rows,
    strategy_wallets,
    wallet_strategies,
)
from polymake.explorer.views import Catalog, Explorer
from polymake.explorer_cli import strategy_spec
from tests.conftest import T0
from tests.explorer.paper_events import (
    DEFAULT,
    FOLLOWINGS,
    W1,
    D,
    H,
    entry,
    exit_,
    market,
    rejected,
    seen,
    set_with,
    settled,
    smart_set,
    us_fee,
)

SPECS = [strategy_spec(FollowingConfig.model_validate(f)) for f in FOLLOWINGS]
F1, TOP20, F2 = SPECS
MARKS = Marks(T0, 15 * H, {}, {}, {})


def _book(*events: EventBase) -> PaperBook:
    limits = {s.name: Limits(D(10000), 25) for s in SPECS}
    return PaperBook([market(), *events], limits, DEFAULT, us_fee)


def _row(book: PaperBook, sets: list[SmartWalletSet], spec: StrategySpec) -> dict[str, Any]:
    rows = {r["name"]: r for r in strategy_rows(book, MARKS, sets, SPECS)}
    assert list(rows) == [s.name for s in SPECS]
    return rows[spec.name]


def test_realized_series_is_cumulative_in_close_order() -> None:
    book = _book(
        *entry(fees="0", at=T0 - 5 * H),
        *exit_(1, "100", "0.50", "0", T0 - 4 * H),  # +10
        *entry(fees="0", token="tokB", n=1, at=T0 - 3 * H),
        *exit_(2, "100", "0.36", "0", T0 - 2 * H, token="tokB", n=1),  # -4
    )
    assert book.realized_series("f1") == [(T0 - 4 * H, D(10)), (T0 - 2 * H, D(6))]
    detail = strategy_detail(book, MARKS, [], F1)
    assert detail is not None
    assert detail["series"] == [
        {"at": (T0 - 4 * H).isoformat(), "realized": 10.0},
        {"at": (T0 - 2 * H).isoformat(), "realized": 6.0},
    ]
    assert detail["realized"] == 6.0
    assert book.realized_series("follow2-pnl1-all") == []


@pytest.mark.parametrize(
    ("sets", "spec", "size", "note"),
    [
        ([smart_set(30, version="2")], TOP20, 20, None),
        ([smart_set(30)], F1, 30, None),
        ([], F1, 0, "no set yet"),
        ([smart_set(30, version="2")], F1, 0, "no set yet"),  # another scorer's set
        # the newest set by as_of, whatever the write order
        ([smart_set(12, as_of=T0), smart_set(30, as_of=T0 - 24 * H)], F1, 12, None),
    ],
)
def test_set_size_is_the_newest_set_cut_at_max_rank(
    sets: list[SmartWalletSet], spec: StrategySpec, size: int, note: str | None
) -> None:
    row = _row(_book(), sets, spec)
    assert (row["set_size"], row["set_note"]) == (size, note)


@pytest.mark.parametrize(
    ("events", "win_rate"),
    [
        ([], None),
        (
            [
                *entry(at=T0 - 5 * H),
                settled("100", "1", T0 - 4 * H),  # won
                *entry(n=1, at=T0 - 5 * H),
                settled("100", "1", T0 - 4 * H, n=1),  # won
                *entry(n=2, at=T0 - 5 * H),
                settled("100", "0", T0 - 4 * H, n=2),  # lost
                *entry(fees="0", n=3, at=T0 - 5 * H),
                *exit_(3, "100", "0.40", "0", T0 - 4 * H, n=3),  # at zero
            ],
            2 / 3,
        ),
    ],
)
def test_win_rate_ignores_trades_at_zero(events: list[EventBase], win_rate: float | None) -> None:
    row = _row(_book(*events), [], F1)
    assert row["win_rate"] == pytest.approx(win_rate)


@pytest.mark.parametrize(
    ("spec", "parts", "cut"),
    [
        (TOP20, ["≥ $25", "profit minus"], "· top 20"),
        (F1, ["≥ $25", "ranked by ROI"], "· all"),
        (F2, ["≥ $1,000", "ranked by ROI"], "· all"),
    ],
)
def test_title_reads_rule_set_and_rank_cut(spec: StrategySpec, parts: list[str], cut: str) -> None:
    assert all(p in spec.title for p in parts), spec.title
    assert spec.title.endswith(cut), spec.title


def test_row_numbers_equal_the_portfolio_summary() -> None:
    book = _book(*entry(), *exit_(1, "100", "0.70", "1.46", T0 - H), *entry(token="tokB", n=1))
    row = _row(book, [], F1)
    summary = book.summary("f1", MARKS)
    assert summary is not None
    keys = ("equity", "realized", "unrealized", "open", "max_open", "closed", "won", "lost")
    assert {k: row[k] for k in keys} == {k: summary[k] for k in keys}


def test_daily_series_groups_closes_by_utc_day() -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    from polymake.explorer.strategies import daily_series

    def at(day: int, hour: int) -> datetime:
        return datetime(2026, 12, day, hour, tzinfo=UTC)

    series = [
        (at(23, 22), Decimal(10)),
        (at(24, 3), Decimal(4)),
        (at(24, 4), Decimal(25)),
        (at(26, 1), Decimal(20)),
    ]
    days = [(d.day.day, d.pnl, d.cumulative, d.closes) for d in daily_series(series)]
    assert days == [(23, 10, 10, 1), (24, 15, 25, 2), (26, -5, 20, 1)]
    assert daily_series([]) == []


# --- wallets in strategy context (W1) -------------------------------------------------------

RANK25 = f"0x{24:040x}"


def test_a_rank_25_wallet_is_in_the_all_strategy_but_not_the_top_20() -> None:
    sets = [smart_set(30, version="1"), smart_set(30, version="2")]
    ranks = {r["name"]: (r["rank"], r["included"]) for r in wallet_strategies(RANK25, sets, SPECS)}
    assert ranks == {F1.name: (25, True), TOP20.name: (25, False), F2.name: (25, True)}
    assert RANK25 in {p.wallet for p in followed(F1, sets)}
    assert RANK25 not in {p.wallet for p in followed(TOP20, sets)}
    assert len(followed(TOP20, sets)) == 20


def test_copied_by_marks_only_filled_copies_with_their_result() -> None:
    book = _book(
        *entry(fees="0", at=T0 - 5 * H),
        settled("100", "1", T0 - H),  # won: +60
        *rejected("tokB", 1, T0 - 4 * H),  # signalled, then no_book: not copied
        *entry(fees="0", token="tokB", n=2, at=T0 - 3 * H, portfolio=F2.name),  # still open
    )
    assert copied_by(book, W1) == {
        "tokA": [{"strategy": "f1", "result": "won", "pnl": 60.0}],
        "tokB": [{"strategy": F2.name, "result": "open", "pnl": 0.0}],
    }
    assert copied_by(book, RANK25) == {}


def test_smart_wallet_rows_count_orders_signals_and_copies() -> None:
    book = _book(
        seen(W1, T0 - 6 * H),
        seen(W1, T0 - 2 * H),
        *entry(fees="0", at=T0 - 5 * H),
        *exit_(1, "100", "0.50", "0", T0 - 4 * H),  # +10
        *rejected("tokB", 1, T0 - 3 * H),
    )
    ex = Explorer(Catalog([], {}, {}), {}, {})
    sets = [set_with(W1, 3, "1"), set_with(W1, 3, "2")]
    rows = {r["wallet"]: r for r in strategy_wallets(ex, book, sets, F1, T0 - 24 * H, T0)}
    assert len(rows) == 30
    w = rows[W1]
    got = {k: w[k] for k in ("rank", "score", "score_unit", "orders_seen", "last_seen")}
    assert got == {
        "rank": 3,
        "score": 28.0,
        "score_unit": "roi",
        "orders_seen": 2,
        "last_seen": (T0 - 2 * H).isoformat(),
    }
    assert (w["signals"], w["copied"], w["copied_pnl"]) == (2, 1, 10.0)
    assert rows[RANK25]["signals"] == rows[RANK25]["orders_seen"] == 0
    top20 = strategy_wallets(ex, book, sets, TOP20, T0 - 24 * H, T0)
    assert (len(top20), top20[2]["score_unit"], top20[2]["signals"]) == (20, "usd", 0)
