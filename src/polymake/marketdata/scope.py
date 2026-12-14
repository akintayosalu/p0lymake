"""Which markets and tokens market data subscribes to.

Plan: docs/plans/phase1-book-storage.md step M2 (BS14, BS15; OQ1, OQ1b, OQ1c).
Every eligible market whose ``sports_market_type`` is in ``MarketDataConfig.market_types`` is
selected (moneylines by default), and every outcome token is subscribed. Each token
carries ``records_book``: ``outcomes[0]`` always records its band book; the other outcomes do
under ``both_books = "always"``, or ``"neg_risk"`` unless the market is known not to be negRisk.
Pure: every function takes the universe and config and returns a new value.
"""

from __future__ import annotations

from dataclasses import dataclass

from polymake.events import MarketInfo
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.universe import MarketView, Universe, eligible

__all__ = ["TokenRef", "select_markets", "tokens_for"]


@dataclass(frozen=True, slots=True, kw_only=True)
class TokenRef:
    """One subscribable outcome token. Structurally satisfies S9's ``ShardToken``."""

    token_id: str
    condition_id: str
    market_id: str
    game_id: str | None
    records_book: bool
    """Whether this token's band book is published (BS15). Trades are recorded either way."""


def _is_selected(view: MarketView, cfg: MarketDataConfig) -> bool:
    smt = view.info.sports_market_type
    return smt is not None and smt in cfg.market_types and eligible(view)


def select_markets(universe: Universe, cfg: MarketDataConfig) -> frozenset[str]:
    """Every eligible market whose type is in ``cfg.market_types`` (BS14)."""
    return frozenset(mid for mid, view in universe.markets.items() if _is_selected(view, cfg))


def _others_record_book(info: MarketInfo, cfg: MarketDataConfig) -> bool:
    """BS15: whether the outcomes after ``outcomes[0]`` record their band book too."""
    match cfg.both_books:
        case "never":
            return False
        case "always":
            return True
        case "neg_risk":
            return info.neg_risk is not False


def tokens_for(
    markets: frozenset[str], universe: Universe, cfg: MarketDataConfig
) -> frozenset[TokenRef]:
    """Every outcome token of each known market, with its ``records_book`` flag (OQ1 = B)."""
    refs: set[TokenRef] = set()
    for mid in markets:
        view = universe.markets.get(mid)
        if view is None:
            continue
        info = view.info
        others = _others_record_book(info, cfg)
        refs.update(
            TokenRef(
                token_id=o.token_id,
                condition_id=info.condition_id,
                market_id=info.market_id,
                game_id=info.game_id,
                records_book=i == 0 or others,
            )
            for i, o in enumerate(info.outcomes)
        )
    return frozenset(refs)
