"""Which markets and tokens market data subscribes to.

Plan: docs/plans/phase1-marketdata.md step S8 (decisions MD1, MD2; carry-forward CF17).
Pure: every function takes the universe and config and returns a new value.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from polymake.marketdata.config import MarketDataConfig, ScopeConfig
from polymake.marketdata.universe import MarketView, Universe, eligible

__all__ = ["TokenRef", "select_markets", "tokens_for"]


@dataclass(frozen=True, slots=True, kw_only=True)
class TokenRef:
    """One subscribable outcome token. Structurally satisfies S9's ``ShardToken``."""

    token_id: str
    condition_id: str
    market_id: str
    game_id: str | None


def _is_candidate(view: MarketView, scope: ScopeConfig) -> bool:
    smt = view.info.sports_market_type
    return smt is not None and smt in scope.market_types and eligible(view)


def _rank_key(view: MarketView) -> tuple[bool, Decimal, str]:
    """Liquidity descending, ``None`` last, ties by ``market_id`` ascending."""
    liq = view.info.liquidity
    return (liq is None, Decimal(0) if liq is None else -liq, view.info.market_id)


def _top_lines(lines: Iterable[MarketView], scope: ScopeConfig) -> list[str]:
    floor = scope.min_liquidity
    if floor is not None:
        lines = [v for v in lines if v.info.liquidity is not None and v.info.liquidity >= floor]
    ranked = sorted(lines, key=_rank_key)
    return [v.info.market_id for v in ranked[: scope.top_n_per_game]]


def select_markets(
    universe: Universe, cfg: MarketDataConfig, *, sticky: frozenset[str]
) -> frozenset[str]:
    """MD1: every moneyline plus the top N other lines per game, plus still-eligible sticky."""
    scope = cfg.scope
    candidates = {mid: view for mid, view in universe.markets.items() if _is_candidate(view, scope)}
    groups: dict[str, list[MarketView]] = {}
    for mid, view in candidates.items():
        # A market with no game id is its own group; prefix keys so they cannot collide.
        key = f"g:{view.info.game_id}" if view.info.game_id is not None else f"m:{mid}"
        groups.setdefault(key, []).append(view)

    selected: set[str] = set()
    for views in groups.values():
        lines: list[MarketView] = []
        for view in views:
            if view.info.sports_market_type in scope.moneyline_types:
                selected.add(view.info.market_id)
            else:
                lines.append(view)
        selected.update(_top_lines(lines, scope))
    selected.update(mid for mid in sticky if mid in candidates)
    return frozenset(selected)


def tokens_for(
    markets: frozenset[str], universe: Universe, cfg: MarketDataConfig
) -> frozenset[TokenRef]:
    """MD2: both outcome tokens of each market, or only ``outcomes[0]`` under ``"first"``."""
    refs: set[TokenRef] = set()
    for mid in markets:
        view = universe.markets.get(mid)
        if view is None:
            continue
        info = view.info
        outcomes = info.outcomes if cfg.tokens_per_market == "both" else info.outcomes[:1]
        refs.update(
            TokenRef(
                token_id=o.token_id,
                condition_id=info.condition_id,
                market_id=info.market_id,
                game_id=info.game_id,
            )
            for o in outcomes
        )
    return frozenset(refs)
