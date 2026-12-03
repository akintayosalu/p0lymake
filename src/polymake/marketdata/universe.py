"""Market-data view of the market universe, and subscription eligibility.

Plan: docs/plans/phase1-marketdata.md step S7 (decisions MD3, MD11; carry-forward CF8).
Pure: the universe is folded from ``market.discovered`` and ``market.lifecycle_changed``
events only. Lifecycle ``reason`` strings are never read (CF8); only the fields are.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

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
    "RehydrateReport",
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


@dataclass(frozen=True, slots=True)
class Universe:
    """Every known market by ``market_id``. Immutable; compared by value."""

    markets: Mapping[str, MarketView] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "markets", MappingProxyType(dict(self.markets)))


@dataclass(frozen=True, slots=True)
class RehydrateReport:
    events: int = 0
    """Events seen, of any type."""
    applied: int = 0
    """Market events that changed the universe."""
    orphans: int = 0
    identity_conflicts: int = 0


def eligible(view: MarketView) -> bool:
    """MD3: subscribed while watching, in the entry window or in play, unless not accepting."""
    return view.state in SUBSCRIBED_STATES and view.accepting_orders is not False


def _token_ids(info: MarketInfo) -> tuple[str, ...]:
    return tuple(o.token_id for o in info.outcomes)


def _owned(markets: dict[str, MarketView]) -> Universe:
    """Wrap a dict the caller hands over and never touches again, without copying it.

    ``Universe(markets=...)`` copies its input so outside callers cannot mutate it later;
    internal callers that build a fresh dict skip that second copy.
    """
    universe = object.__new__(Universe)
    object.__setattr__(universe, "markets", MappingProxyType(markets))
    return universe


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


def apply(universe: Universe, event: EventBase) -> tuple[Universe, Sequence[str]]:
    """Fold one event into the universe. Idempotent; non-market events are ignored.

    Returns the same ``Universe`` object when the event changes nothing.
    """
    view, warnings = _step(universe.markets, event)
    if view is None:
        return universe, warnings
    markets = dict(universe.markets)
    markets[view.info.market_id] = view
    return _owned(markets), warnings


def rehydrate_universe(events: Iterable[EventBase]) -> tuple[Universe, RehydrateReport]:
    """MD11: fold past events, in order, into a universe (accepts any iterable).

    Same result as folding ``apply`` event by event, but into one private dict so the
    cost is linear in the number of events rather than events times markets.
    """
    markets: dict[str, MarketView] = {}
    seen = applied = orphans = conflicts = 0
    for event in events:
        seen += 1
        view, warnings = _step(markets, event)
        if view is not None:
            markets[view.info.market_id] = view
            applied += 1
        orphans += warnings.count(ORPHAN)
        conflicts += warnings.count(IDENTITY_CONFLICT)
    report = RehydrateReport(
        events=seen, applied=applied, orphans=orphans, identity_conflicts=conflicts
    )
    return _owned(markets), report
