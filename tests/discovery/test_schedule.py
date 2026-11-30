"""S13: ``next_boundary`` (plan docs/plans/phase1-discovery.md, criteria 1 and 2).

Interface under test (``polymake.discovery.schedule``):
``next_boundary(state: DiscoveryState, *, now: datetime, cfg: DiscoveryConfig) -> datetime | None``

Reading of "overdue" assumed here: a boundary counts as ``now`` only when the track has not yet
applied it (its state is behind what the clock says). A boundary the track already passed (a
``WATCHING`` track whose ``kickoff - W`` is in the past) is not overdue and not a boundary.

W = 48h, E = 12h, R = 7d (``make_cfg``). ``now`` is ``T0`` unless stated.
"""

from __future__ import annotations

from datetime import timedelta, timezone

import pytest

from polymake.discovery.model import DiscoveryState, Track
from polymake.discovery.schedule import next_boundary
from polymake.events import LifecycleState
from tests.conftest import T0
from tests.discovery.lifecycle_helpers import CFG, E, R, W
from tests.discovery.service_helpers import state_of, synthetic_track

S = LifecycleState
H = timedelta(hours=1)
M = timedelta(minutes=1)


def _track(
    mid: str,
    state: LifecycleState,
    kickoff_in: timedelta | None,
    closed_ago: timedelta | None = None,
) -> Track:
    return synthetic_track(
        mid,
        state=state,
        kickoff=None if kickoff_in is None else T0 + kickoff_in,
        closed_since=None if closed_ago is None else T0 - closed_ago,
    )


def _next(*tracks: Track) -> object:
    return next_boundary(state_of(*tracks), now=T0, cfg=CFG)


def test_s13_c1_no_tracks_gives_none() -> None:
    assert next_boundary(DiscoveryState(tracks={}), now=T0, cfg=CFG) is None


def test_s13_c2_watching_track_gives_its_entry_window_boundary() -> None:
    assert _next(_track("a", S.WATCHING, E + 10 * M)) == T0 + 10 * M


def test_s13_c2_discovered_track_gives_its_watching_boundary() -> None:
    assert _next(_track("a", S.DISCOVERED, W + 12 * H)) == T0 + 12 * H


def test_s13_c2_entry_window_track_gives_its_kickoff() -> None:
    assert _next(_track("a", S.ENTRY_WINDOW, 6 * H)) == T0 + 6 * H


def test_s13_c2_a_boundary_the_track_already_applied_is_not_a_boundary() -> None:
    # kickoff - W and kickoff - E are in the past for a WATCHING track 30h out
    assert _next(_track("a", S.WATCHING, 30 * H)) == T0 + 30 * H - E
    # kickoff - E is exactly now and the track is already ENTRY_WINDOW: the next one is kickoff
    assert _next(_track("a", S.ENTRY_WINDOW, E)) == T0 + E


@pytest.mark.parametrize(
    "state, kickoff_in",
    [
        (S.WATCHING, 6 * H),  # kickoff - E passed, not applied
        (S.DISCOVERED, 40 * H),  # kickoff - W passed, not applied
        (S.DISCOVERED, W),  # kickoff - W is exactly now (inclusive), not applied
        (S.ENTRY_WINDOW, -1 * M),  # kickoff passed, not applied
        (S.WATCHING, E),  # kickoff - E is exactly now, not applied
    ],
)
def test_s13_c2_an_overdue_boundary_gives_now(state: LifecycleState, kickoff_in: timedelta) -> None:
    assert _next(_track("a", state, kickoff_in)) == T0


def test_s13_c2_a_resolved_track_contributes_nothing() -> None:
    assert _next(_track("a", S.RESOLVED, 6 * H, closed_ago=1 * H)) is None
    assert _next(_track("a", S.RESOLVED, 6 * H), _track("b", S.WATCHING, E + 5 * M)) == T0 + 5 * M


def test_s13_c2_closed_since_plus_resolution_timeout_is_a_boundary() -> None:
    track = _track("a", S.IN_PLAY, -3 * H, closed_ago=1 * H)
    assert _next(track) == T0 - 1 * H + R


def test_s13_c2_an_overdue_resolution_timeout_gives_now() -> None:
    assert _next(_track("a", S.IN_PLAY, -3 * H, closed_ago=R + 1 * H)) == T0
    assert _next(_track("a", S.IN_PLAY, -3 * H, closed_ago=R)) == T0


def test_s13_in_play_track_with_nothing_pending_contributes_nothing() -> None:
    assert _next(_track("a", S.IN_PLAY, -3 * H)) is None


def test_s13_a_track_without_a_kickoff_and_not_closed_contributes_nothing() -> None:
    assert _next(_track("a", S.WATCHING, None)) is None
    assert _next(_track("a", S.DISCOVERED, None)) is None


def test_s13_a_track_without_a_kickoff_still_times_out_when_closed() -> None:
    assert _next(_track("a", S.WATCHING, None, closed_ago=1 * H)) == T0 - 1 * H + R


def test_s13_the_earliest_of_several_boundaries_wins() -> None:
    tracks = [
        _track("a", S.WATCHING, E + 50 * M),
        _track("b", S.WATCHING, E + 20 * M),
        _track("c", S.ENTRY_WINDOW, 3 * H),
        _track("d", S.IN_PLAY, -2 * H, closed_ago=1 * H),
    ]
    assert _next(*tracks) == T0 + 20 * M


def test_s13_a_track_with_both_a_kickoff_and_a_close_gives_the_earlier() -> None:
    assert _next(_track("a", S.WATCHING, 30 * H, closed_ago=0 * H)) == T0 + 30 * H - E
    assert _next(_track("a", S.WATCHING, 30 * H, closed_ago=R - 1 * H)) == T0 + 1 * H


@pytest.mark.parametrize(
    "kickoff_in", [-5 * H, 0 * H, 1 * M, 6 * H, 12 * H, 30 * H, 48 * H, 90 * H]
)
@pytest.mark.parametrize("state", list(S))
def test_s13_the_result_is_never_before_now(state: LifecycleState, kickoff_in: timedelta) -> None:
    result = next_boundary(state_of(_track("a", state, kickoff_in)), now=T0, cfg=CFG)
    assert result is None or result >= T0


def test_s13_next_boundary_is_pure() -> None:
    state = state_of(_track("a", S.WATCHING, E + 10 * M), _track("b", S.DISCOVERED, 60 * H))
    before = state.model_dump()
    first = next_boundary(state, now=T0, cfg=CFG)
    second = next_boundary(state, now=T0, cfg=CFG)
    assert first == second == T0 + 10 * M
    assert state.model_dump() == before


def test_s13_a_non_utc_now_gives_the_same_instant() -> None:
    state = state_of(_track("a", S.WATCHING, E + 10 * M))
    plus5 = timezone(timedelta(hours=5))
    result = next_boundary(state, now=T0.astimezone(plus5), cfg=CFG)
    assert result == T0 + 10 * M


def test_s13_the_boundary_moves_with_now_not_with_a_hidden_clock() -> None:
    state = state_of(_track("a", S.WATCHING, E + 10 * M))
    assert next_boundary(state, now=T0 + 5 * M, cfg=CFG) == T0 + 10 * M
    assert next_boundary(state, now=T0 + 10 * M, cfg=CFG) == T0 + 10 * M
    assert next_boundary(state, now=T0 + 11 * M, cfg=CFG) == T0 + 11 * M
