from __future__ import annotations

from datetime import UTC, datetime

import pytest

from research.calibration import (
    ENTRY_HALF_SPREAD,
    EXIT_HALF_SPREAD,
    THETAS,
    Bet,
    Market,
    Rule,
    bets_of,
    calibration_bins,
    fee,
    simulate,
)

HOLD = Rule("hold", None)
PLUS_10C = Rule("+10c", lambda p: p + 0.10)


def bet(p0: float, won: float, path: tuple[float, ...] = (0.3,) * 6, game: str = "g") -> Bet:
    return Bet("nba", "team", p0, won, path, game)


def test_calibration_bins_group_by_price_and_drop_small_bands() -> None:
    bets = [bet(0.25, 1, game=f"w{i}") for i in range(5)]
    bets += [bet(0.25, 0, game=f"l{i}") for i in range(15)] + [bet(0.75, 1)] * 3
    (band,) = calibration_bins(bets, bands=((0.2, 0.3), (0.7, 0.8)), min_n=15)
    assert (band.lo, band.n, band.avg_price, band.win_rate) == (0.2, 20, 0.25, 0.25)
    # one side per game: the usual standard error of a proportion (sample variance)
    assert band.se == pytest.approx((0.25 * 0.75 / 19) ** 0.5)


@pytest.mark.parametrize("won", [0.0, 1.0])
def test_hold_to_result_pays_the_outcome_minus_entry_costs(won: float) -> None:
    r = simulate([bet(0.3, won)], HOLD)
    buy = 0.3 + ENTRY_HALF_SPREAD
    cost = buy + fee(THETAS["us"], buy)
    assert r.hit_rate == 0
    assert r.gross == pytest.approx((won - buy) / buy)
    assert r.net["us"][0] == pytest.approx((won - cost) / cost)


def test_take_profit_sells_at_the_first_price_at_or_above_target() -> None:
    path = (0.32, 0.41, 0.45, 0.2, 0.1, 0.0)
    r = simulate([bet(0.3, 0.0, path)], PLUS_10C)
    buy = 0.3 + ENTRY_HALF_SPREAD
    out = 0.41 - EXIT_HALF_SPREAD
    theta = THETAS["intl"]
    cost = buy + fee(theta, buy)
    assert r.hit_rate == 1
    assert r.gross == pytest.approx((out - buy) / buy)
    assert r.net["intl"][0] == pytest.approx((out - fee(theta, out) - cost) / cost)


def test_take_profit_never_hit_holds_to_the_result() -> None:
    path = (0.32, 0.35, 0.39, 0.2, 0.1, 0.0)  # never reaches 0.40
    assert (
        simulate([bet(0.3, 1.0, path)], PLUS_10C).gross
        == simulate([bet(0.3, 1.0, path)], HOLD).gross
    )


def _market(league: str, slug: str, pay: str) -> Market:
    return Market(
        slug=slug,
        league=league,
        kickoff=datetime(2026, 12, 1, 20, tzinfo=UTC).isoformat(),
        prices=[pay, "0"],
        tokens=["t0", "t1"],
    )


def _points(pre: float, during: float) -> list[tuple[float, float]]:
    k = datetime(2026, 12, 1, 20, tzinfo=UTC).timestamp()
    return [(k - 900, pre), (k - 300, pre)] + [(k + 300 * i, during) for i in range(8)]


def test_two_sided_market_gives_complementary_sides() -> None:
    sides = bets_of(_market("nba", "nba-lal-bos-2026-12-01", "1"), _points(0.6, 0.7))
    assert isinstance(sides, list)
    a, b = sides
    assert (a.p0, a.won, b.p0, b.won) == pytest.approx((0.6, 1.0, 0.4, 0.0))
    assert b.path[0] == pytest.approx(0.3)


def test_soccer_draw_is_one_side_and_thin_history_is_skipped() -> None:
    draw = bets_of(_market("epl", "epl-ars-che-2026-12-01-draw", "0"), _points(0.25, 0.3))
    assert isinstance(draw, list)
    assert [(s.sport, s.kind) for s in draw] == [("soccer", "draw")]
    assert bets_of(_market("epl", "epl-ars-che-2026-12-01-ars", "1"), []) == (
        "no price history around kickoff"
    )
