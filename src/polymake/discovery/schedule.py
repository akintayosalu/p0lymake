"""Wake-up scheduling for the discovery run loop.

Plan: docs/plans/phase1-discovery.md step S13 (decisions OD4, OD5, OD7).

Pure: no I/O and no clock reads (``now`` is passed in).
"""

from __future__ import annotations

from datetime import UTC, datetime

from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.lifecycle import target_state
from polymake.discovery.model import DiscoveryState, Track
from polymake.events.primitives import LifecycleState

__all__ = ["next_boundary"]

_S = LifecycleState


def next_boundary(state: DiscoveryState, *, now: datetime, cfg: DiscoveryConfig) -> datetime | None:
    """The earliest time at which a clock-only ``step`` would change some track.

    Boundaries of a non-resolved track are ``kickoff - watch_lead``,
    ``kickoff - entry_lead``, ``kickoff`` and ``closed_since + resolution_timeout``.

    A boundary is *overdue* when the track has not applied it yet (its state is
    behind what ``target_state`` says at ``now``, or its resolution timeout has
    passed); an overdue boundary counts as ``now``. A boundary the track already
    applied is not a boundary. ``None`` means no track has a pending boundary.
    The result is never earlier than ``now`` and is in UTC.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(UTC)
    best: datetime | None = None
    for track in state.tracks.values():
        boundary = _track_boundary(track, now=now, cfg=cfg)
        if boundary is not None and (best is None or boundary < best):
            best = boundary
            if best == now:
                break  # nothing can be earlier
    return best


def _track_boundary(track: Track, *, now: datetime, cfg: DiscoveryConfig) -> datetime | None:
    if track.state is _S.RESOLVED:
        return None
    kickoff = track.game_start_at
    if target_state(current=track.state, kickoff=kickoff, now=now, cfg=cfg) is not track.state:
        return now  # overdue: the clock already moved this track and it has not caught up
    candidates: list[datetime] = []
    if track.closed_since is not None:
        candidates.append(max(track.closed_since + cfg.resolution_timeout, now))
    if kickoff is not None and track.state is not _S.IN_PLAY:
        # target_state == state here, so every boundary at or before now is applied.
        candidates.extend(
            b for b in (kickoff - cfg.watch_lead, kickoff - cfg.entry_lead, kickoff) if b > now
        )
    return min(candidates, default=None)
