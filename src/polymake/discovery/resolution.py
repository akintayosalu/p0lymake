"""Resolution derivation (pure).

Plan: docs/plans/phase1-discovery.md step S6 (decision OD7; facts F-RES, F-50).

- Not closed and not archived: ``NotClosed``.
- Exactly one outcome priced ``1`` (Decimal equality, so ``"1.000"`` counts) and every
  other priced ``0``: ``Final(NORMAL)`` with the token at that index.
- Everything else, including missing or empty prices: ``Pending``.

``FIFTY_FIFTY`` is never returned while F-50 is unsettled: ``["0.5", "0.5"]`` is
``Pending``. ``umaResolutionStatus`` is not consulted (F-RES records no value that
marks a finished-but-unsettled market yet).
"""

from __future__ import annotations

from decimal import Decimal

from polymake.discovery.model import Final, MarketObservation, NotClosed, Pending
from polymake.events.primitives import ResolutionKind

__all__ = ["derive_resolution"]

_ONE = Decimal(1)
_ZERO = Decimal(0)


def derive_resolution(obs: MarketObservation) -> Final | Pending | NotClosed:
    """Derive the resolution of one observed market (OD7)."""
    if not obs.closed and not obs.archived:
        return NotClosed()
    winner = _winner_index(obs.outcome_prices, len(obs.info.outcomes))
    if winner is None:
        return Pending()
    token = obs.info.outcomes[winner]
    return Final(
        kind=ResolutionKind.NORMAL,
        winning_token_id=token.token_id,
        winning_outcome=token.outcome,
    )


def _winner_index(prices: tuple[Decimal, ...] | None, n_outcomes: int) -> int | None:
    """Index of the single price equal to 1 when all others equal 0, else ``None``."""
    if not prices or len(prices) != n_outcomes:
        return None
    ones = [i for i, p in enumerate(prices) if p == _ONE]
    if len(ones) != 1:
        return None
    if any(p != _ZERO for i, p in enumerate(prices) if i != ones[0]):
        return None
    return ones[0]
