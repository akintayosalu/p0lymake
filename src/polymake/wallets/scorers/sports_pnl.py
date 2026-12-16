"""``sports_pnl@1``: profitable sports bettors by net ROI (plan phase2-wallets, S8, OP3, OP4).

Thresholds are pinned here for version "1" (OP6); changing one means a new version.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from polymake.contracts.plugins import ScoringInput
from polymake.events.wallet import WalletPosition, WalletScore
from polymake.wallets.history import known_at
from polymake.wallets.parse import league_of
from polymake.wallets.scorers.common import MarketMakerRule, cost, is_market_maker, net_pnl

__all__ = ["SportsPnlV1"]

LEAGUES = frozenset({"nba", "nfl", "epl", "lal", "bun", "sea", "fl1", "ucl"})
LOOKBACK = timedelta(days=180)
MARKET_MAKER = MarketMakerRule(Decimal("0.5"), Decimal(100), 5)
MIN_MARKETS = 30
MIN_ROI = Decimal("0.05")
MIN_ROBUST_PNL = Decimal(1000)
_QUANTUM = Decimal("0.0001")


class SportsPnlV1:
    """Selects wallets with >= 30 markets, ROI >= 5% and PnL minus the best market >= $1,000."""

    @property
    def definition_id(self) -> str:
        return "sports_pnl"

    @property
    def version(self) -> str:
        return "1"

    def score(self, data: ScoringInput, *, as_of: datetime) -> Sequence[WalletScore]:
        since = as_of - LOOKBACK
        selected: list[WalletScore] = []
        for wallet, rows in data.positions.items():
            scored = [
                p for p in rows if league_of(p.event_slug) in LEAGUES and known_at(p) >= since
            ]
            result = _score_wallet(wallet, scored)
            if result is not None:
                selected.append(result)
        selected.sort(key=lambda s: (-s.score, s.wallet))
        return selected


def _score_wallet(wallet: str, rows: Sequence[WalletPosition]) -> WalletScore | None:
    pnl_by_market: dict[str, Decimal] = {}
    cost_by_market: dict[str, Decimal] = {}
    for p in rows:
        pnl_by_market[p.condition_id] = pnl_by_market.get(p.condition_id, Decimal(0)) + net_pnl(p)
        cost_by_market[p.condition_id] = cost_by_market.get(p.condition_id, Decimal(0)) + cost(p)
    n = len(pnl_by_market)
    if n < MIN_MARKETS:
        return None
    pnl = sum(pnl_by_market.values(), Decimal(0))
    total_cost = sum(cost_by_market.values(), Decimal(0))
    if total_cost <= 0:
        return None
    roi = pnl / total_cost
    robust = pnl - max(pnl_by_market.values())
    if roi < MIN_ROI or robust < MIN_ROBUST_PNL or is_market_maker(rows, MARKET_MAKER):
        return None
    score = roi.quantize(_QUANTUM, rounding=ROUND_HALF_EVEN)
    return WalletScore(wallet=wallet, score=score, n_markets=n, capped=False)
