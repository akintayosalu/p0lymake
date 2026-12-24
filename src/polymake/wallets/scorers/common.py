"""Pure helpers shared by wallet scorers (plan phase2-wallets, S8, C2, OP10).

Thresholds are arguments; each scorer version pins its own constants (OP6).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from statistics import median

from polymake.events.wallet import WalletPosition
from polymake.wallets.parse import game_of

__all__ = ["MarketMakerRule", "cost", "is_market_maker", "leagues_text", "net_pnl"]


def net_pnl(p: WalletPosition) -> Decimal:
    """``total_pnl`` as-is: net of fees on every row (C2, RQ11)."""
    return p.total_pnl


def cost(p: WalletPosition) -> Decimal:
    """Fee-inclusive stake. CLOSED ``avg_price`` already holds the fee; unredeemed does not."""
    stake = p.avg_price * p.total_size
    return stake if p.run == "CLOSED" else stake + p.entry_fees_usdc


@dataclass(frozen=True, slots=True)
class MarketMakerRule:
    two_sided_share: Decimal
    """Exclude when the share of two-sided markets is strictly above this."""
    small_median_size: Decimal
    """... or when the median ``total_size`` is below this ..."""
    markets_per_game: int
    """... and the median distinct markets per game is at least this."""

    def text(self) -> str:
        return (
            f"two-sided in more than {self.two_sided_share:.0%} of markets, or a median "
            f"position under {self.small_median_size:,.0f} shares spread over "
            f"{self.markets_per_game}+ markets per game"
        )


def leagues_text(leagues: frozenset[str]) -> str:
    return f"{len(leagues)} leagues ({', '.join(sorted(leagues))})"


def is_market_maker(rows: Sequence[WalletPosition], rule: MarketMakerRule) -> bool:
    """OP10: two-sided in most markets, or small positions spread over many markets per game."""
    if not rows:
        return False
    sides: dict[str, set[int]] = {}
    for p in rows:
        sides.setdefault(p.condition_id, set()).add(p.outcome_index)
    two_sided = sum(1 for s in sides.values() if len(s) >= 2)
    if Decimal(two_sided) / Decimal(len(sides)) > rule.two_sided_share:
        return True
    if median(p.total_size for p in rows) >= rule.small_median_size:
        return False
    per_game = _markets_per_game(rows)
    return bool(per_game) and median(per_game) >= rule.markets_per_game


def _markets_per_game(rows: Iterable[WalletPosition]) -> list[int]:
    games: dict[str, set[str]] = {}
    for p in rows:
        game = game_of(p.event_slug)
        if game is not None:
            games.setdefault(game, set()).add(p.condition_id)
    return [len(markets) for markets in games.values()]
