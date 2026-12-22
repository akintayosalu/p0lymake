"""S8: scorer registry and ``sports_pnl@1`` (plan docs/plans/phase2-wallets.md, S8, C2, OP3/4/10).

Synthetic positions are copies of the recorded CLOSED fixture row with fields overridden.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from polymake.contracts.plugins import PluginRef, ScoringInput
from polymake.events.wallet import PositionRun, WalletPosition
from polymake.wallets.parse import parse_page, parse_position
from polymake.wallets.scorers import UnknownScorerError, resolve

AS_OF = datetime(2026, 12, 1, tzinfo=UTC)
FIXTURE = Path(__file__).parents[1] / "fixtures/data_api/v2_positions_closed_sample.json"
W1 = "0x" + "1" * 40
W2 = "0x" + "2" * 40
D = Decimal

_BASE = parse_position(parse_page(FIXTURE.read_text()).rows[0], run="CLOSED")


def pos(
    i: int,
    *,
    pnl: str | int = 100,
    cost: str | int = 1000,
    league: str = "nba",
    game: int | None = None,
    side: int = 0,
    run: PositionRun = "CLOSED",
    price: str = "1",
    fees: str | int = 0,
    age_days: int = 10,
    size: str | int | None = None,
) -> WalletPosition:
    """One row of market ``i``; default cost 1000 (size 2000 at 0.5), one market per game."""
    g = i if game is None else game
    return _BASE.model_copy(
        update={
            "token_id": f"tok-{i}-{side}",
            "condition_id": f"0x{i:064x}",
            "outcome_index": side,
            "run": run,
            "avg_price": D("0.5"),
            "total_size": D(size) if size is not None else D(cost) * 2,
            "current_price": D(price),
            "total_pnl": D(pnl),
            "entry_fees_usdc": D(fees),
            "last_event_at": AS_OF - timedelta(days=age_days),
            "end_date": None,
            "event_slug": f"{league}-h{g}-a{g}-2026-11-20",
        }
    )


def lost(i: int, *, pnl: int, cost: int, run: PositionRun = "REDEEMABLE") -> WalletPosition:
    """Unredeemed lost row: cost fee-free here (fees=0), current_price 0."""
    return pos(i, pnl=pnl, cost=cost, run=run, price="0", age_days=3).model_copy(
        update={"end_date": (AS_OF - timedelta(days=5)).date()}
    )


def run_scorer(
    version: str = "1", /, **wallets: list[WalletPosition]
) -> dict[str, tuple[Decimal, int, bool]]:
    ref = PluginRef(kind="wallet_scorer", definition_id="sports_pnl", version=version)
    scorer = resolve(ref)
    data = ScoringInput(positions={w: rows for w, rows in wallets.items()}, trades={}, closes={})
    return {s.wallet: (s.score, s.n_markets, s.capped) for s in scorer.score(data, as_of=AS_OF)}


def score_of(rows: list[WalletPosition]) -> tuple[Decimal, int, bool] | None:
    return run_scorer(**{W1: rows}).get(W1)


def winners(n: int = 30, *, pnl: str | int = 100, cost: str | int = 1000) -> list[WalletPosition]:
    return [pos(i, pnl=pnl, cost=cost) for i in range(n)]


def test_registry_resolves_and_rejects_unknown_version() -> None:
    ref = PluginRef(kind="wallet_scorer", definition_id="sports_pnl", version="1")
    scorer = resolve(ref)
    assert (scorer.definition_id, scorer.version) == ("sports_pnl", "1")
    with pytest.raises(UnknownScorerError):
        resolve(PluginRef(kind="wallet_scorer", definition_id="sports_pnl", version="9"))


def test_selected_at_exactly_30_markets_not_at_29() -> None:
    assert score_of(winners(30)) == (D("0.1000"), 30, False)
    assert score_of(winners(29)) is None


@pytest.mark.parametrize(("pnl", "selected"), [("50", True), ("49.99", False)])
def test_roi_boundary_is_inclusive_at_five_percent(pnl: str, selected: bool) -> None:
    result = score_of(winners(30, pnl=pnl))
    assert (result is not None) is selected
    if result:
        assert result[0] == D("0.0500")


@pytest.mark.parametrize(("best", "selected"), [("160", True), ("159.99", False)])
def test_robust_pnl_boundary_is_inclusive_at_1000(best: str, selected: bool) -> None:
    # 28 markets at 30, one at `best`, one at 500 (the single best): robust = 840 + best.
    rows = [pos(i, pnl=30, cost=500) for i in range(28)]
    rows += [pos(28, pnl=best, cost=500), pos(29, pnl=500, cost=500)]
    assert (score_of(rows) is not None) is selected


def test_one_big_win_with_many_small_losses_is_not_selected() -> None:
    rows = [pos(0, pnl=5000)] + [pos(i, pnl=-50) for i in range(1, 30)]
    assert score_of(rows) is None


def _other_side(kind: str) -> list[WalletPosition]:
    """16 of the 30 markets get an out-of-scope or stale other side."""
    rows = [
        pos(i, side=1, pnl=0, size="0.01", age_days=200 if kind == "stale" else 10)
        for i in range(16)
    ]
    if kind == "untagged":
        rows = [r.model_copy(update={"event_slug": "not-a-game"}) for r in rows]
    elif kind in ("fifwc", "uslc"):
        rows = [r.model_copy(update={"event_slug": f"{kind}-h-a-2026-11-20"}) for r in rows]
    return rows


@pytest.mark.parametrize("kind", ["fifwc", "uslc", "untagged", "stale"])
def test_out_of_scope_and_stale_rows_do_not_count(kind: str) -> None:
    # Counting them would make 16 of 30 markets two-sided and trip rule (a).
    assert score_of([*winners(30), *_other_side(kind)]) == (D("0.1000"), 30, False)
    # ...and they do not add to n.
    assert score_of([*winners(29), *_other_side(kind)]) is None


def test_row_exactly_180_days_old_is_in_window() -> None:
    assert score_of([*winners(29), pos(29, age_days=180)]) == (D("0.1000"), 30, False)


def test_both_sides_of_one_condition_are_one_market() -> None:
    rows = [*winners(29), pos(29, pnl=60, cost=500), pos(29, pnl=40, cost=500, side=1)]
    assert score_of(rows) == (D("0.1000"), 30, False)


def test_closed_fee_is_not_subtracted_again() -> None:
    rows = [*winners(29), pos(29, pnl=100, fees=2)]
    assert score_of(rows) == (D("0.1000"), 30, False)


@pytest.mark.parametrize("run", ["REDEEMABLE", "REDEEMABLE_LOST"])
def test_unredeemed_loss_counts_total_pnl_and_fee_inclusive_cost(run: PositionRun) -> None:
    loser = lost(30, pnl=-1025, cost=1000, run=run).model_copy(update={"entry_fees_usdc": D(25)})
    # 30 markets at +200/1000, plus -1025 on cost 1000 + 25 fee: 4975 / 31025.
    assert score_of([*winners(30, pnl=200), loser]) == (D("0.1604"), 31, False)


def test_unredeemed_losers_pull_roi_below_threshold() -> None:
    losers = [lost(100 + i, pnl=-300, cost=300) for i in range(10)]
    assert score_of(winners(30) + losers) is None


@pytest.mark.parametrize(("two_sided", "selected"), [(16, False), (15, True)])
def test_two_sided_market_maker_threshold_is_strictly_above_half(
    two_sided: int, selected: bool
) -> None:
    other_side = [pos(i, side=1, pnl=0, size="0.01") for i in range(two_sided)]
    assert (score_of(winners(30) + other_side) is not None) is selected


def _small_large(small: int, per_game: int, small_size: int = 50) -> list[WalletPosition]:
    rows = [pos(i, pnl="2.5", cost=25, size=small_size, game=i // per_game) for i in range(small)]
    rows += [pos(i, pnl=200, cost=2000, size=4000, game=i // per_game) for i in range(small, 30)]
    return rows


@pytest.mark.parametrize(
    ("small", "per_game", "small_size", "selected"),
    [
        (16, 5, 50, False),  # median 50 < 100 and 5 markets per game
        (16, 3, 50, True),  # spread below 5
        (14, 5, 50, True),  # median is 4000
        (16, 5, 100, True),  # median exactly 100 is not "< 100"
    ],
)
def test_small_size_wide_spread_market_maker_rule(
    small: int, per_game: int, small_size: int, selected: bool
) -> None:
    result = score_of(_small_large(small, per_game, small_size))
    assert (result is not None) is selected


def test_equal_scores_order_by_wallet_and_output_is_deterministic() -> None:
    first = run_scorer(**{W2: winners(30), W1: winners(30)})
    assert list(first) == [W1, W2]
    assert run_scorer(**{W2: winners(30), W1: winners(30)}) == first
    # Higher score first, whatever the wallet order.
    ranked = run_scorer(**{W1: winners(30), W2: winners(30, pnl=200)})
    assert list(ranked) == [W2, W1]


# --- sports_pnl@2: same selection, score = robust PnL (plan phase3-signals, W1) ---------

_S8_CASES: dict[str, list[WalletPosition]] = {
    "1-selected": winners(30),
    "2-29-markets": winners(29),
    "3-one-big-win": [pos(0, pnl=5000)] + [pos(i, pnl=-50) for i in range(1, 30)],
    "4-out-of-scope": [*winners(29), *_other_side("fifwc")],
    "4-stale": [*winners(30), *_other_side("stale")],
    "5-both-sides": [*winners(29), pos(29, pnl=60, cost=500), pos(29, pnl=40, cost=500, side=1)],
    "6-closed-fee": [*winners(29), pos(29, pnl=100, fees=2)],
    "6-unredeemed-losers": winners(30) + [lost(100 + i, pnl=-300, cost=300) for i in range(10)],
    "7-two-sided-16": winners(30) + [pos(i, side=1, pnl=0, size="0.01") for i in range(16)],
    "7-two-sided-15": winners(30) + [pos(i, side=1, pnl=0, size="0.01") for i in range(15)],
    "8-spread-5": _small_large(16, 5),
    "8-spread-3": _small_large(16, 3),
    "8-median-large": _small_large(14, 5),
}


@pytest.mark.parametrize("rows", list(_S8_CASES.values()), ids=list(_S8_CASES))
def test_v2_selects_exactly_what_v1_selects(rows: list[WalletPosition]) -> None:
    assert set(run_scorer("2", **{W1: rows})) == set(run_scorer("1", **{W1: rows}))


def test_v2_score_is_robust_pnl_to_the_cent() -> None:
    # 30 markets at +100: total 3000 minus the best market 100.
    assert run_scorer("2", **{W1: winners(30)})[W1] == (D("2900.00"), 30, False)


def test_v2_ranks_higher_robust_pnl_first_even_with_lower_roi() -> None:
    wallets = {W1: winners(30, pnl=200), W2: winners(100)}  # ROI 0.2 / 5800 vs 0.1 / 9900
    assert list(run_scorer("1", **wallets)) == [W1, W2]
    assert list(run_scorer("2", **wallets)) == [W2, W1]


def test_registry_resolves_v2() -> None:
    scorer = resolve(PluginRef(kind="wallet_scorer", definition_id="sports_pnl", version="2"))
    assert (scorer.definition_id, scorer.version) == ("sports_pnl", "2")
