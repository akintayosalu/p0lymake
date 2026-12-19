"""Market-data view of the market universe, and subscription eligibility.

Plan: docs/plans/phase1-marketdata.md step S7 (decisions MD3, MD11; carry-forward CF8).
Pure: the universe is folded from ``market.discovered`` and ``market.lifecycle_changed``
events only. Lifecycle ``reason`` strings are never read (CF8); only the fields are.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from polymake.events import (
    EventBase,
    LifecycleState,
    MarketDiscovered,
    MarketInfo,
    MarketLifecycleChanged,
)

__all__ = [
    "IDENTITY_CONFLICT",
    "ORPHAN",
    "SUBSCRIBED_STATES",
    "MarketView",
    "Universe",
    "apply",
    "eligible",
    "rehydrate_universe",
]

ORPHAN = "orphan"
"""Warning: a lifecycle event for a market that was never discovered."""
IDENTITY_CONFLICT = "identity_conflict"
"""Warning: a repeat discovery whose outcome token ids differ from the known ones."""

SUBSCRIBED_STATES: frozenset[LifecycleState] = frozenset(
    {LifecycleState.WATCHING, LifecycleState.ENTRY_WINDOW, LifecycleState.IN_PLAY}
)
"""MD3: fixed rule, not config."""


@dataclass(frozen=True, slots=True)
class MarketView:
    info: MarketInfo
    state: LifecycleState | None
    """``None`` until the first lifecycle event for the market."""
    accepting_orders: bool | None


@dataclass(slots=True)
class Universe:
    """Every known market by ``market_id``. Mutable: ``apply`` updates it in place."""

    markets: dict[str, MarketView] = field(default_factory=dict[str, MarketView])


def eligible(view: MarketView) -> bool:
    """MD3: subscribed while watching, in the entry window or in play, unless not accepting."""
    return view.state in SUBSCRIBED_STATES and view.accepting_orders is not False


def _token_ids(info: MarketInfo) -> tuple[str, ...]:
    return tuple(o.token_id for o in info.outcomes)


def _discovered_view(
    markets: Mapping[str, MarketView], event: MarketDiscovered
) -> tuple[MarketView | None, tuple[str, ...]]:
    info = event.payload.market
    old = markets.get(info.market_id)
    if old is None:
        # Seeded from discovery's own field; lifecycle events override it.
        return MarketView(info, None, info.accepting_orders), ()
    if old.state is LifecycleState.RESOLVED:
        return None, ()
    if _token_ids(old.info) != _token_ids(info):
        return None, (IDENTITY_CONFLICT,)
    if old.info == info:
        return None, ()
    return MarketView(info, old.state, old.accepting_orders), ()


def _lifecycle_view(
    markets: Mapping[str, MarketView], event: MarketLifecycleChanged
) -> tuple[MarketView | None, tuple[str, ...]]:
    p = event.payload
    old = markets.get(p.market_id)
    if old is None:
        return None, (ORPHAN,)
    if old.state is LifecycleState.RESOLVED:
        return None, ()
    accepting = old.accepting_orders if p.accepting_orders is None else p.accepting_orders
    new = MarketView(old.info, p.to_state, accepting)
    if new == old:
        return None, ()
    return new, ()


def _step(
    markets: Mapping[str, MarketView], event: EventBase
) -> tuple[MarketView | None, tuple[str, ...]]:
    """The per-event rule shared by ``apply`` and ``rehydrate_universe``.

    Returns the market's new view (``None`` when the event changes nothing) and any
    warnings. Reads ``markets`` only; the caller decides how to store the new view.
    """
    if isinstance(event, MarketDiscovered):
        return _discovered_view(markets, event)
    if isinstance(event, MarketLifecycleChanged):
        return _lifecycle_view(markets, event)
    return None, ()


def apply(universe: Universe, event: EventBase) -> Sequence[str]:
    """Fold one event into ``universe`` in place and return its warnings.

    Idempotent; non-market events are ignored.
    """
    view, warnings = _step(universe.markets, event)
    if view is not None:
        universe.markets[view.info.market_id] = view
    return warnings


def rehydrate_universe(events: Iterable[EventBase]) -> Universe:
    """MD11: fold past events, in order, into a new universe (accepts any iterable)."""
    universe = Universe()
    for event in events:
        apply(universe, event)
    return universe
