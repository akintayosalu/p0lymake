"""Rebuild discovery state from past events.

Plan: docs/plans/phase1-discovery.md step S10 (decision OD10).

Pure: takes any iterable of events (the caller reads them from the store) and
never imports ``polymake.store`` (hard rule 4). Events are folded in input order.
"""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict

from polymake.discovery.lifecycle import CLOSED_PENDING_RESOLUTION, REOPENED
from polymake.discovery.model import DiscoveryState, Track
from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.primitives import LifecycleState

__all__ = ["RehydrateReport", "rehydrate"]


class RehydrateReport(BaseModel):
    """What the fold saw besides the resulting state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    orphans: int = 0
    """Lifecycle events whose market had no earlier ``market.discovered`` in the input."""


def rehydrate(events: Iterable[EventBase]) -> tuple[DiscoveryState, RehydrateReport]:
    """Fold ``market.discovered`` / ``market.lifecycle_changed`` events into state.

    Other event types are skipped. A lifecycle event for a market not yet seen in a
    ``market.discovered`` event is counted in ``RehydrateReport.orphans`` and ignored.
    """
    tracks: dict[str, Track] = {}
    orphans = 0
    for event in events:
        if isinstance(event, MarketDiscovered):
            tracks[event.payload.market.market_id] = _apply_discovered(event)
        elif isinstance(event, MarketLifecycleChanged):
            track = tracks.get(event.payload.market_id)
            if track is None:
                orphans += 1
                continue
            tracks[event.payload.market_id] = _apply_lifecycle(track, event)
    return DiscoveryState(tracks=tracks), RehydrateReport(orphans=orphans)


def _apply_discovered(event: MarketDiscovered) -> Track:
    """Every ``market.discovered`` starts a fresh ``DISCOVERED`` track from its ``info``.

    A repeat for an already tracked market (CF9) replaces the old track entirely, as
    ``step`` does for a new market, so no stale ``closed_since`` or state survives.
    """
    info = event.payload.market
    return Track(
        info=info,
        state=LifecycleState.DISCOVERED,
        game_start_at=info.game_start_at,
        accepting_orders=info.accepting_orders,
        closed_since=None,
        last_event_id=event.event_id,
    )


def _apply_lifecycle(track: Track, event: MarketLifecycleChanged) -> Track:
    p = event.payload
    game_start_at = track.game_start_at
    carries_kickoff = p.new_game_start_at is not None or p.previous_game_start_at is not None
    if carries_kickoff or p.from_state is None:
        game_start_at = p.new_game_start_at
    accepting_orders = track.accepting_orders if p.accepting_orders is None else p.accepting_orders
    closed_since = track.closed_since
    if p.reason == CLOSED_PENDING_RESOLUTION:
        closed_since = event.ts
    elif p.reason == REOPENED:
        closed_since = None
    return Track(
        info=track.info,
        state=p.to_state,
        game_start_at=game_start_at,
        accepting_orders=accepting_orders,
        closed_since=closed_since,
        last_event_id=event.event_id,
    )
