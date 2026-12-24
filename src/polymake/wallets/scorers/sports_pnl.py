"""``sports_pnl``: profitable sports bettors (plan phase2-wallets S8; phase3-signals W1).

Thresholds are pinned here for every version (OP6); changing one means a new version.
@1 scores by net ROI and @2 by robust PnL; both select the same wallets.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from polymake.contracts.plugins import Description, ScoreUnit, ScoringInput
from polymake.events.wallet import WalletPosition, WalletScore
from polymake.wallets.history import known_at
from polymake.wallets.parse import league_of
from polymake.wallets.scorers.common import (
    MarketMakerRule,
    cost,
    is_market_maker,
    leagues_text,
    net_pnl,
)

__all__ = ["DESCRIPTIONS", "SportsPnlV1", "SportsPnlV2"]

LEAGUES = frozenset({"nba", "nfl", "epl", "lal", "bun", "sea", "fl1", "ucl"})
LOOKBACK = timedelta(days=180)
MARKET_MAKER = MarketMakerRule(Decimal("0.5"), Decimal(100), 5)
MIN_MARKETS = 30
MIN_ROI = Decimal("0.05")
MIN_ROBUST_PNL = Decimal(1000)


class SportsPnlV1:
    """Selects wallets with >= 30 markets, ROI >= 5% and PnL minus the best market >= $1,000."""

    _VERSION = "1"

    @property
    def definition_id(self) -> str:
        return "sports_pnl"

    @property
    def version(self) -> str:
        return self._VERSION

    def _score(self, roi: Decimal, robust: Decimal) -> Decimal:
        return roi.quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)

    def score(self, data: ScoringInput, *, as_of: datetime) -> Sequence[WalletScore]:
        since = as_of - LOOKBACK
        selected: list[WalletScore] = []
        for wallet, rows in data.positions.items():
            scored = [
                p for p in rows if league_of(p.event_slug) in LEAGUES and known_at(p) >= since
            ]
            result = _select(scored)
            if result is not None:
                n, roi, robust = result
                score = self._score(roi, robust)
                selected.append(WalletScore(wallet=wallet, score=score, n_markets=n, capped=False))
        selected.sort(key=lambda s: (-s.score, s.wallet))
        return selected


class SportsPnlV2(SportsPnlV1):
    """@1's selection, scored by robust PnL (total minus the single best market)."""

    _VERSION = "2"

    def _score(self, roi: Decimal, robust: Decimal) -> Decimal:
        return robust.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


def _select(rows: Sequence[WalletPosition]) -> tuple[int, Decimal, Decimal] | None:
    """``(n_markets, roi, robust)`` of a selected wallet, else ``None``."""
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
    return n, roi, robust


def _describe(ranked_by: str, ranking: str, unit: ScoreUnit) -> Description:
    text = (
        f"Wallets with at least {MIN_MARKETS} markets in the last {LOOKBACK.days} days across "
        f"{leagues_text(LEAGUES)}, ROI of at least {MIN_ROI:.0%}, profit minus their best "
        f"market of at least ${MIN_ROBUST_PNL:,.0f}, and not a market maker "
        f"({MARKET_MAKER.text()}). Ranked by {ranking}."
    )
    points = (
        f"At least {MIN_MARKETS} markets in the last {LOOKBACK.days} days across "
        f"{leagues_text(LEAGUES)}",
        f"ROI of at least {MIN_ROI:.0%}",
        f"Profit minus their best market of at least ${MIN_ROBUST_PNL:,.0f}",
        f"Not a market maker ({MARKET_MAKER.text()})",
        f"Ranked by {ranking}",
    )
    short = f"profitable sports wallets, ranked by {ranked_by}"
    return Description(short=short, text=text, points=points, unit=unit)


DESCRIPTIONS: Mapping[tuple[str, str], Description] = {
    ("sports_pnl", "1"): _describe("ROI", "ROI (net return per dollar staked)", "roi"),
    ("sports_pnl", "2"): _describe(
        "profit minus their best market", "profit minus their single best market", "usd"
    ),
}
