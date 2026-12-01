"""Discovery lifecycle.

Plan: docs/plans/phase1-discovery.md section 2.4 (reasons), S7 (``target_state``)
and S8 (``step``); decisions OD3, OD5 to OD8, OD18.

Reasons are informational (CF8): consumers must not branch on them, and the
vocabulary may change. When one event has several causes, the reason is the one
for the state change, or ``KICKOFF_CHANGED`` for a same-state event.

Everything here is pure: no I/O and no clock reads (``now`` is passed in).
"""

from __future__ import annotations

import typing
from dataclasses import dataclass
from datetime import UTC, datetime

from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.model import (
    DiscoveredOut,
    Final,
    MarketObservation,
    NotClosed,
    Pending,
    Track,
    TransitionOut,
)
from polymake.discovery.resolution import derive_resolution
from polymake.events.primitives import LifecycleState, ResolutionKind

__all__ = [
    "ARCHIVED",
    "CLOSED_PENDING_RESOLUTION",
    "FIRST_SEEN",
    "KICKOFF_CHANGED",
    "KICKOFF_TIME",
    "KICKOFF_UNKNOWN",
    "REOPENED",
    "RESOLUTION_TIMEOUT",
    "RESOLVED",
    "RESUMED",
    "STALE_UNOBSERVED",
    "SUSPENDED",
    "TIME_WINDOW",
    "WARN_IDENTITY_CONFLICT",
    "WARN_UNPARSEABLE_KICKOFF",
    "StepOutput",
    "StepResult",
    "step",
    "target_state",
]

FIRST_SEEN: typing.Final = "first_seen"
TIME_WINDOW: typing.Final = "time_window"
KICKOFF_TIME: typing.Final = "kickoff_time"
KICKOFF_CHANGED: typing.Final = "kickoff_changed"
KICKOFF_UNKNOWN: typing.Final = "kickoff_unknown"
SUSPENDED: typing.Final = "suspended"
RESUMED: typing.Final = "resumed"
CLOSED_PENDING_RESOLUTION: typing.Final = "closed_pending_resolution"
RESOLVED: typing.Final = "resolved"
RESOLUTION_TIMEOUT: typing.Final = "resolution_timeout"
ARCHIVED: typing.Final = "archived"
STALE_UNOBSERVED: typing.Final = "stale_unobserved"
"""OD18: an ``IN_PLAY`` market nobody could observe for ``stale_after`` past kickoff."""
REOPENED: typing.Final = "reopened"
"""A tracked market with ``closed_since`` set is seen not closed (plan 2.4 "Exceptions")."""

WARN_UNPARSEABLE_KICKOFF: typing.Final = "unparseable_kickoff"
WARN_IDENTITY_CONFLICT: typing.Final = "identity_conflict"

_S = LifecycleState

StepOutput = DiscoveredOut | TransitionOut


@dataclass(frozen=True)
class StepResult:
    """The outcome of one ``step``: the new track (``None`` if untracked), outputs, warnings."""

    track: Track | None
    outputs: tuple[StepOutput, ...] = ()
    warnings: tuple[str, ...] = ()


# --- S7 ----------------------------------------------------------------------


def target_state(
    *,
    current: LifecycleState | None,
    kickoff: datetime | None,
    now: datetime,
    cfg: DiscoveryConfig,
) -> LifecycleState:
    """The state the clock says a market should be in (OD5, OD6, OD8).

    ``IN_PLAY`` and ``RESOLVED`` never move back. With an unknown kickoff,
    ``ENTRY_WINDOW`` is demoted to ``WATCHING`` and other states stay put.
    Datetimes are compared by instant, so any aware timezone works.
    """
    if current is _S.RESOLVED or current is _S.IN_PLAY:
        return current
    if kickoff is None:
        if current is None:
            return _S.DISCOVERED
        if current is _S.ENTRY_WINDOW:
            return _S.WATCHING
        return current
    if now >= kickoff:
        return _S.IN_PLAY
    if now >= kickoff - cfg.entry_lead:
        return _S.ENTRY_WINDOW
    if now >= kickoff - cfg.watch_lead:
        return _S.WATCHING
    return _S.DISCOVERED


# --- S8 ----------------------------------------------------------------------


def step(
    track: Track | None,
    obs: MarketObservation | None,
    *,
    now: datetime,
    cfg: DiscoveryConfig,
    unobservable: bool = False,
) -> StepResult:
    """Advance one market's lifecycle by one observation (or by the clock if ``obs`` is None).

    ``unobservable`` (OD18) is set by a poll for a tracked market it could not observe at all
    (pass ``obs=None`` with it). An ``IN_PLAY`` track with a known kickoff then resolves
    ``UNKNOWN`` with reason ``STALE_UNOBSERVED`` once ``now >= game_start_at + stale_after``.
    A closed-pending track (``closed_since`` set) is exempt (OD18c) and takes the normal
    path, where ``resolution_timeout`` applies. In every other case the flag has no effect.

    Never touches ``Track.last_event_id`` and never replaces ``Track.info`` on a
    tracked market; the publisher (S9, S10) owns those.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(UTC)
    if track is None:
        return _step_new(obs, now=now, cfg=cfg)
    if (
        unobservable
        and obs is None
        and track.state is _S.IN_PLAY
        and track.closed_since is None
        and track.game_start_at is not None
        and now >= track.game_start_at + cfg.stale_after
    ):
        return _stale_resolve(track)
    return _step_tracked(track, obs, now=now, cfg=cfg)


def _stale_resolve(track: Track) -> StepResult:
    """OD18: exactly one clock-caused ``IN_PLAY -> RESOLVED`` with an unknown outcome."""
    ctx = _Ctx(
        track=track,
        kickoff=track.game_start_at,
        kickoff_changed=False,
        from_observation=False,
        warnings=(),
    )
    return ctx.resolve(kind=ResolutionKind.UNKNOWN, reason=STALE_UNOBSERVED, clock_only=True)


def _step_new(obs: MarketObservation | None, *, now: datetime, cfg: DiscoveryConfig) -> StepResult:
    if obs is None or obs.closed or obs.archived:
        return StepResult(track=None)
    info = obs.info
    kickoff = info.game_start_at
    if kickoff is not None and kickoff > now + cfg.horizon:
        return StepResult(track=None)
    target = target_state(current=_S.DISCOVERED, kickoff=kickoff, now=now, cfg=cfg)
    outputs: list[StepOutput] = [
        DiscoveredOut(info=info, raw=obs.raw),
        TransitionOut(
            market_id=info.market_id,
            condition_id=info.condition_id,
            from_state=None,
            to_state=_S.DISCOVERED,
            reason=FIRST_SEEN,
            accepting_orders=info.accepting_orders,
            new_game_start_at=kickoff,
            from_observation=True,
        ),
    ]
    if target is not _S.DISCOVERED:
        outputs.append(
            TransitionOut(
                market_id=info.market_id,
                condition_id=info.condition_id,
                from_state=_S.DISCOVERED,
                to_state=target,
                reason=KICKOFF_TIME if target is _S.IN_PLAY else TIME_WINDOW,
                accepting_orders=info.accepting_orders,
                from_observation=True,
            )
        )
    new_track = Track(
        info=info,
        state=target,
        game_start_at=kickoff,
        accepting_orders=info.accepting_orders,
        closed_since=None,
        last_event_id=None,
    )
    return StepResult(track=new_track, outputs=tuple(outputs))


def _step_tracked(
    track: Track, obs: MarketObservation | None, *, now: datetime, cfg: DiscoveryConfig
) -> StepResult:
    if track.state is _S.RESOLVED:
        return StepResult(track=track)
    if obs is not None and _token_ids(obs) != tuple(o.token_id for o in track.info.outcomes):
        return StepResult(track=track, warnings=(WARN_IDENTITY_CONFLICT,))

    warnings: list[str] = []

    # Kickoff (compared by instant). Absence and unparseable values never clear it (R10).
    kickoff = track.game_start_at
    if obs is not None:
        if obs.kickoff_unparseable and obs.info.game_start_at is None:
            if track.game_start_at is not None:
                warnings.append(WARN_UNPARSEABLE_KICKOFF)
        else:
            kickoff = obs.info.game_start_at
    kickoff_changed = kickoff != track.game_start_at
    if not kickoff_changed:
        kickoff = track.game_start_at  # keep the stored value (same instant)

    # Resolution: an absent observation keeps the closed status the track already knows.
    if obs is not None:
        resolution = derive_resolution(obs)
    elif track.closed_since is not None:
        resolution = Pending()
    else:
        resolution = NotClosed()

    ctx = _Ctx(
        track=track,
        kickoff=kickoff,
        kickoff_changed=kickoff_changed,
        from_observation=obs is not None,
        warnings=tuple(warnings),
    )

    if isinstance(resolution, Final):
        return ctx.resolve(
            kind=resolution.kind,
            reason=RESOLVED,
            winning_token_id=resolution.winning_token_id,
            winning_outcome=resolution.winning_outcome,
        )
    if isinstance(resolution, Pending):
        if obs is not None and obs.archived:
            return ctx.resolve(kind=ResolutionKind.UNKNOWN, reason=ARCHIVED)
        if track.closed_since is None:
            # First closed observation (OD7): accepting_orders goes False and the
            # timeout starts. Any clock state change rides on this one event, and the
            # reason stays CLOSED_PENDING_RESOLUTION so a rehydrate restores
            # closed_since (S10).
            target = target_state(current=track.state, kickoff=kickoff, now=now, cfg=cfg)
            return ctx.emit(
                to_state=target,
                reason=CLOSED_PENDING_RESOLUTION,
                accepting=False,
                accepting_changed=True,
                closed_since=now,
            )
        if now >= track.closed_since + cfg.resolution_timeout:
            # Clock-caused, even when an observation confirmed it is still pending.
            return ctx.resolve(
                kind=ResolutionKind.UNKNOWN, reason=RESOLUTION_TIMEOUT, clock_only=True
            )
        # Still closed and pending: the observed accepting_orders is ignored (OD7).
        accepting = track.accepting_orders
        accepting_changed = False
        closed_since = track.closed_since
    else:
        accepting = track.accepting_orders
        if obs is not None and obs.info.accepting_orders is not None:
            accepting = obs.info.accepting_orders
        accepting_changed = accepting != track.accepting_orders
        closed_since = None
        if track.closed_since is not None:
            # Reopened (plan 2.4 "Exceptions"): always exactly one event, so S10 clears
            # closed_since on restart. ``accepting`` falls back to the track's value,
            # which is False after the close, so L3 holds even on a same-state event.
            target = target_state(current=track.state, kickoff=kickoff, now=now, cfg=cfg)
            return ctx.emit(
                to_state=target,
                reason=REOPENED,
                accepting=accepting,
                accepting_changed=True,
                closed_since=None,
            )

    target = target_state(current=track.state, kickoff=kickoff, now=now, cfg=cfg)
    if target is not track.state:
        reason = _state_change_reason(track.game_start_at, kickoff, target)
    elif kickoff_changed:
        reason = KICKOFF_UNKNOWN if kickoff is None else KICKOFF_CHANGED
    elif accepting_changed:
        reason = RESUMED if accepting else SUSPENDED
    else:
        reason = None
    if reason is None:
        return StepResult(track=track, warnings=ctx.warnings)
    return ctx.emit(
        to_state=target,
        reason=reason,
        accepting=accepting,
        accepting_changed=accepting_changed,
        closed_since=closed_since,
        clock_only=not kickoff_changed and not accepting_changed,
    )


def _token_ids(obs: MarketObservation) -> tuple[str, ...]:
    return tuple(o.token_id for o in obs.info.outcomes)


def _state_change_reason(
    previous: datetime | None, kickoff: datetime | None, target: LifecycleState
) -> str:
    if previous is not None and kickoff is None:
        return KICKOFF_UNKNOWN
    if target is _S.IN_PLAY:
        return KICKOFF_TIME
    return TIME_WINDOW


def _updated(track: Track, **changes: object) -> Track:
    """``track`` with ``changes`` applied, or ``track`` itself when nothing differs."""
    if all(getattr(track, k) == v for k, v in changes.items()):
        return track
    return track.model_copy(update=changes)


@dataclass(frozen=True)
class _Ctx:
    """What a tracked step has worked out before choosing its single output."""

    track: Track
    kickoff: datetime | None
    kickoff_changed: bool
    from_observation: bool
    warnings: tuple[str, ...]

    def _kickoff_fields(self) -> tuple[datetime | None, datetime | None]:
        if self.kickoff_changed:
            return self.track.game_start_at, self.kickoff
        return None, None

    def resolve(
        self,
        *,
        kind: ResolutionKind,
        reason: str,
        winning_token_id: str | None = None,
        winning_outcome: str | None = None,
        clock_only: bool = False,
    ) -> StepResult:
        previous, new = self._kickoff_fields()
        track = self.track
        out = TransitionOut(
            market_id=track.info.market_id,
            condition_id=track.info.condition_id,
            from_state=track.state,
            to_state=_S.RESOLVED,
            reason=reason,
            accepting_orders=False,  # L7
            previous_game_start_at=previous,
            new_game_start_at=new,
            resolution_kind=kind,
            winning_token_id=winning_token_id,
            winning_outcome=winning_outcome,
            from_observation=self.from_observation and not clock_only,
        )
        new_track = _updated(
            track, state=_S.RESOLVED, game_start_at=self.kickoff, accepting_orders=False
        )
        return StepResult(track=new_track, outputs=(out,), warnings=self.warnings)

    def emit(
        self,
        *,
        to_state: LifecycleState,
        reason: str,
        accepting: bool | None,
        accepting_changed: bool,
        closed_since: datetime | None,
        clock_only: bool = False,
    ) -> StepResult:
        track = self.track
        previous, new = self._kickoff_fields()
        state_changed = to_state is not track.state
        # A state change carries the current accepting_orders; a same-state event
        # carries it only when it changed (S8).
        carried = accepting if state_changed or accepting_changed else None
        out = TransitionOut(
            market_id=track.info.market_id,
            condition_id=track.info.condition_id,
            from_state=track.state,
            to_state=to_state,
            reason=reason,
            accepting_orders=carried,
            previous_game_start_at=previous,
            new_game_start_at=new,
            from_observation=self.from_observation and not clock_only,
        )
        new_track = _updated(
            track,
            state=to_state,
            game_start_at=self.kickoff,
            accepting_orders=accepting,
            closed_since=closed_since,
        )
        return StepResult(track=new_track, outputs=(out,), warnings=self.warnings)
