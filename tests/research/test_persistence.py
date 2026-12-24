from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from research.persistence import Bet, Period, consistency, pairs

T0 = datetime(2026, 12, 1, tzinfo=UTC)
A = Period("A", T0, T0 + timedelta(days=10))
B = Period("B", T0 + timedelta(days=10), T0 + timedelta(days=20))


def bets(day: int, n: int, pnl: int) -> list[Bet]:
    at = T0 + timedelta(days=day)
    return [Bet(at, Decimal(100), Decimal(pnl), "moneyline")] * n


def test_pairs_need_enough_bets_in_both_periods() -> None:
    by_wallet = {
        "both": bets(1, 3, 5) + bets(11, 3, -5),
        "thin_later": bets(1, 3, 5) + bets(11, 2, -5),
    }
    assert [p.wallet for p in pairs(by_wallet, A, B, min_bets=3)] == ["both"]


def test_consistency_compares_with_independent_periods() -> None:
    by_wallet = {
        "always": bets(1, 2, 5) + bets(11, 2, 5),
        "first": bets(1, 2, 5) + bets(11, 2, -5),
        "second": bets(1, 2, -5) + bets(11, 2, 5),
        "never": bets(1, 2, -5) + bets(11, 2, -5),
    }
    c = consistency(by_wallet, (A, B), min_bets=2)
    assert (c.eligible, c.share_profitable, c.in_all) == (4, [0.5, 0.5], 1)
    assert c.expected == pytest.approx(1.0)
