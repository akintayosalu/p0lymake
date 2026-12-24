from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from polymake.explorer.paper import Held
from research.paper_run import (
    Entry,
    Trade,
    both_sides,
    compare,
    headline,
    mean_ci,
    paper_entries,
    realized_steps,
    summarise,
    trade_of,
)

D = Decimal
T0 = datetime(2026, 12, 23, 18, tzinfo=UTC)
CUTOFF = T0 + timedelta(days=2)


def at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def trade(
    token: str,
    *,
    pnl: str = "0",
    opened: float = 0,
    closed: float | None = 5,
    game: str = "nba-a-b",
    market: str | None = None,
    portfolio: str = "p",
    unrealized: str = "0",
    marked: bool = True,
) -> Trade:
    """A $100 position with a $1 entry fee."""
    return Trade(
        portfolio=portfolio,
        token_id=token,
        condition_id=market or game,
        game=game,
        wallet="0xw",
        opened_at=at(opened),
        closed_at=None if closed is None else at(closed),
        cost=D(100),
        entry_fees=D(1),
        fees=D(1),
        realized=D(pnl),
        unrealized=D(unrealized),
        marked=marked,
        closed_by=() if closed is None else ("settled won",),
    )


def test_summary_counts_closed_and_open_positions() -> None:
    trades = [
        trade("a", pnl="50.5", game="g1"),
        trade("b", pnl="-101", game="g2"),
        trade("c", pnl="0", game="g3"),
        trade("d", closed=None, unrealized="-3", game="g4"),
        trade("e", closed=None, unrealized="-1", marked=False, game="g5"),
        trade("x", pnl="999", portfolio="other"),
    ]
    s = summarise("p", D(10000), trades, CUTOFF)
    assert (s.closed, s.won, s.lost, s.open, s.unmarked) == (3, 1, 1, 2, 1)
    assert (s.realized, s.equity, s.fees, s.unrealized) == (D("-50.5"), D("9949.5"), 5, -4)
    assert s.mean.n == 3 and s.mean.value == pytest.approx((0.5 - 1 + 0) / 3)
    assert s.both.games == 0 and s.realized_one_side == s.realized


@pytest.mark.parametrize(
    ("others", "games", "same_market"),
    [
        ([trade("b", opened=2, closed=8)], 1, 1),  # opposite side bought while the first held
        ([trade("b", opened=6, closed=8)], 0, 0),  # bought after the first closed
        ([trade("b", opened=2, closed=None)], 1, 1),  # still open at the cut-off
        ([trade("a", opened=2, closed=8)], 0, 0),  # same token
        ([trade("b", opened=2, closed=8, game="nba-c-d")], 0, 0),  # another game
        ([trade("b", opened=2, closed=8, portfolio="q")], 0, 0),  # another following
        ([trade("b", opened=2, closed=8, market="draw")], 1, 0),  # soccer: another market
        # the same market's other side was held later, apart; only the draw overlapped
        ([trade("b", opened=6, closed=8), trade("c", opened=1, closed=3, market="draw")], 1, 0),
    ],
)
def test_both_sides_needs_two_outcomes_of_one_game_held_together(
    others: list[Trade], games: int, same_market: int
) -> None:
    got = both_sides([trade("a", opened=0, closed=5), *others], CUTOFF)
    assert (got.games, got.same_market, got.positions) == (games, same_market, 2 * games)


def test_both_sides_pnl_includes_open_positions_at_bid() -> None:
    trades = [
        trade("a", pnl="40", closed=5),
        trade("b", closed=None, opened=1, unrealized="-60"),
        trade("c", pnl="7", game="other"),
    ]
    s = summarise("p", D(10000), trades, CUTOFF)
    assert (s.both.realized, s.both.pnl, s.realized_one_side) == (40, -20, 7)


@pytest.mark.parametrize(
    ("markets", "interval_is_a_point"),
    [(["m1", "m1"], True), (["m1", "m2"], False)],  # one market: one cluster to resample
)
def test_interval_resamples_whole_markets(markets: list[str], interval_is_a_point: bool) -> None:
    m = mean_ci([(mk, r) for mk, r in zip(markets, [D(1), D(-1)], strict=True)])
    assert m.ci is not None and m.value == 0
    assert (m.ci[0] == m.ci[1]) is interval_is_a_point


def test_realized_steps_one_per_close_time() -> None:
    trades = [
        trade("b", pnl="-5", closed=9),
        trade("a", pnl="10", closed=3),
        trade("s", pnl="-30", closed=3),  # settled with "a": one step
        trade("c", closed=None, unrealized="50"),
        trade("x", pnl="99", portfolio="other"),
    ]
    got = realized_steps(trades, "p", T0, CUTOFF)
    assert got == [(T0, 0), (at(3), -20), (at(9), -25), (CUTOFF, -25)]


def test_paper_entries_keep_the_window_and_score_settled_only() -> None:
    trades = [
        trade("in", pnl="50.5", opened=1),
        trade("open", opened=2, closed=None),
        trade("late", opened=10),
        trade("early", opened=-1),
        trade("other", opened=1, portfolio="q"),
    ]
    got = paper_entries(trades, "p", T0, at(10))
    assert [(e.token_id, e.ret) for e in got] == [("in", D("0.5")), ("open", None)]


def test_compare_pairs_entries_resolved_on_both_sides() -> None:
    paper = [
        Entry("t1", "w1", "m1", D("0.5")),
        Entry("t2", "w1", "m2", D("-1")),
        Entry("t3", "w2", "m3", D("0.2")),
    ]
    backtest = [
        Entry("t1", "w1", "m1", D("0.4")),
        Entry("t2", "w9", "m2", D("-1")),  # same token, another wallet: no match
        Entry("t3", "w2", "m3", None),  # matched but unresolved in the backtest
    ]
    c = compare("p", paper, backtest)
    assert (c.paper, c.backtest, c.shared) == (3, 3, 2)
    assert (c.paper_mean.n, c.backtest_mean.n) == (3, 2)
    assert (c.paired_paper.n, c.paired_paper.value) == (1, 0.5)
    assert (c.paired_backtest.n, c.paired_backtest.value) == (1, 0.4)
    assert c.paired_diff.value == pytest.approx(0.1)


@pytest.mark.parametrize(
    ("p_pnls", "q_pnls", "expected"),
    [
        (
            ["10", "-5"],
            ["20", "-30"],
            "Over a 23-hour paper run, 1 of 2 followings ended with positive realized P&L "
            "after US fees (-0.1% to +0.1% of bankroll); with 2 closed positions each, no "
            "mean return per position is yet distinguishable from zero",
        ),
        (
            ["10", "20", "30"],
            ["-20", "20", "1"],
            "Over a 23-hour paper run, all 2 followings ended with positive realized P&L "
            "after US fees (+0.0% to +0.6% of bankroll); with 3 closed positions each, the "
            "mean return per position differs from zero at 95% for p (above zero)",
        ),
        ([], [], "none of the 2 followings"),
        ([], [], "no position has closed yet"),
    ],
)
def test_headline_states_window_sign_and_whether_means_differ_from_zero(
    p_pnls: list[str], q_pnls: list[str], expected: str
) -> None:
    trades = [
        trade(f"{n}{i}", pnl=pnl, portfolio=n, game=f"{n}g{i}")
        for n, pnls in (("p", p_pnls), ("q", q_pnls))
        for i, pnl in enumerate(pnls)
    ]
    trades += [trade("open", closed=None, portfolio=n) for n in ("p", "q")]
    summaries = [summarise(n, D(10000), trades, CUTOFF) for n in ("p", "q")]
    assert expected in headline(summaries, timedelta(hours=23), "US")


@pytest.mark.parametrize(
    ("closed_at", "bids", "unrealized", "marked"),
    [
        (None, {"tok": D("0.5")}, D("8.5"), True),  # 60 x 0.50 - 20 - 1.5
        (None, {}, D("-1.5"), False),  # at cost: less the entry fees
        (T0, {"tok": D("0.5")}, D(0), False),
    ],
)
def test_trade_of_values_open_positions_at_the_bid(
    closed_at: datetime | None, bids: dict[str, Decimal], unrealized: Decimal, marked: bool
) -> None:
    held = Held(
        portfolio="p",
        token_id="tok",
        condition_id="m",
        event_slug=None,
        wallet=None,
        opened_at=T0,
        closed_at=closed_at,
        shares=D(60),
        cost=D(20),
        entry_fees=D("1.5"),
        fees=D("2.1"),
        realized=D(3),
        closed_by=(),
    )
    t = trade_of(held, bids)
    assert (t.unrealized, t.marked, t.game, t.fees) == (unrealized, marked, "m", D("2.1"))
