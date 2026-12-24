from __future__ import annotations

from datetime import UTC, datetime

import pytest

from research._common import bet_date, is_moneyline, short_wallet, slug_kind
from research._stats import clustered_se, quantile, quarters, rank_correlation, ranks
from tests.wallets.test_sports_pnl import pos


@pytest.mark.parametrize(
    ("xs", "ys", "rho"),
    [
        ([1, 2, 3, 4, 5], [10, 20, 30, 40, 50], 1.0),
        ([1, 2, 3, 4, 5], [5, 4, 3, 2, 1], -1.0),
        ([1, 2, 3, 4, 5], [1, 100, 2, 3, 4], 0.4),  # Spearman ignores the outlier's size
        ([1, 2, 3, 4], [1, 1, 2, 2], 2 / 5**0.5),  # ties take average ranks
    ],
)
def test_rank_correlation(xs: list[float], ys: list[float], rho: float) -> None:
    assert rank_correlation(xs, ys) == pytest.approx(rho)


def test_ties_share_their_average_rank() -> None:
    assert ranks([3.0, 1.0, 3.0, 2.0]) == [3.5, 1.0, 3.5, 2.0]


@pytest.mark.parametrize(("n", "sizes"), [(8, [2, 2, 2, 2]), (10, [2, 3, 3, 2]), (5, [1, 1, 2, 1])])
def test_quarters_are_balanced_and_ordered_high_to_low(n: int, sizes: list[int]) -> None:
    groups = quarters(list(range(n)), key=float)
    assert [len(g) for g in groups] == sizes
    flat = [x for g in groups for x in g]
    assert flat == sorted(range(n), reverse=True)


def test_quantile_interpolates() -> None:
    xs = [0.0, 10.0, 20.0, 30.0]
    assert quantile(xs, 0.5) == 15.0
    assert quantile(xs, 0.9) == pytest.approx(27.0)


@pytest.mark.parametrize(
    ("slug", "moneyline"),
    [
        ("nba-lal-bos-2026-12-01", True),
        ("epl-ars-che-2026-12-01-ars", True),
        ("epl-ars-che-2026-12-01-draw", False),
        ("epl-ars-che-2026-12-01-btts", False),
        ("nba-lal-bos-2026-12-01-spread-home-5pt5", False),
        ("nfl-sf-sea-2026-01-17-anytime-td-rashid-shaheed", False),
        ("ucl-bay1-ata1-2026-03-18-exact-score-1-0", False),
    ],
)
def test_is_moneyline(slug: str, moneyline: bool) -> None:
    assert is_moneyline(slug) is moneyline


@pytest.mark.parametrize(
    ("slug", "kind"),
    [
        ("nba-lal-bos-2026-12-01", "moneyline"),
        ("epl-ars-che-2026-12-01-draw", "other type"),
        ("uslc-bro-bir-08-08", "unrecognised"),
        ("will-real-madrid-win-the-202526-la-liga", "unrecognised"),
    ],
)
def test_slug_kind_separates_unrecognised_formats(slug: str, kind: str) -> None:
    assert slug_kind(slug) == kind


def test_clustered_se() -> None:
    # Mirror pairs (p and 1 - p of one game) cancel inside their cluster.
    assert clustered_se([1.0, 0.0, 1.0, 0.0], ["g1", "g1", "g2", "g2"]) == 0.0
    # One observation per cluster: the usual standard error of the mean.
    xs = [1.0, 0.0, 0.0, 1.0]
    assert clustered_se(xs, ["a", "b", "c", "d"]) == pytest.approx((1 / 3 / 4) ** 0.5)


def test_short_wallet() -> None:
    assert short_wallet("0x6ac5" + "0" * 32 + "4b6e") == "0x6ac5…4b6e"


def test_bet_date_is_the_first_entry_else_the_game_date() -> None:
    p = pos(1)  # last_event_at is a later redeem time
    entered = datetime(2026, 11, 19, 18, tzinfo=UTC)
    assert bet_date(p.model_copy(update={"first_entry_at": entered})) == entered
    game_day = datetime(2026, 11, 20, tzinfo=UTC)
    assert bet_date(p.model_copy(update={"first_entry_at": None})) == game_day
