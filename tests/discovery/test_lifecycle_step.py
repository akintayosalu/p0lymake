"""S8: lifecycle step (plan docs/plans/phase1-discovery.md step S8).

W = 48h, E = 12h, H = 7d, R = 7d, T0 = 2026-11-27T12:00Z. Every call goes through
``run`` (tests/discovery/lifecycle_helpers.py), which builds each ``TransitionOut``
into a real ``LifecyclePayload`` (criterion 24: rules L1 to L7).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from polymake.discovery import lifecycle
from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.lifecycle import (
    ARCHIVED,
    CLOSED_PENDING_RESOLUTION,
    FIRST_SEEN,
    KICKOFF_CHANGED,
    KICKOFF_TIME,
    KICKOFF_UNKNOWN,
    RESOLUTION_TIMEOUT,
    RESUMED,
    SUSPENDED,
    TIME_WINDOW,
    step,
)
from polymake.discovery.model import DiscoveredOut, Track, TransitionOut
from polymake.events.primitives import LifecycleState as S
from polymake.events.primitives import ResolutionKind
from tests.discovery.lifecycle_helpers import (
    CFG,
    T0,
    THREE_TOKENS,
    TOKENS,
    H,
    R,
    edges,
    make_cfg,
    make_obs,
    make_track,
    only_transition,
    run,
    to_payload,
    transitions,
)

# Literal on purpose: a missing constant must fail one test, not the whole module.
REOPENED = "reopened"
HR = timedelta(hours=1)
US = timedelta(microseconds=1)
K = T0 + 24 * HR


# --- new markets (criteria 1 to 6) -------------------------------------------


def test_c1_new_market_outputs_in_order() -> None:
    res = run(None, make_obs(kickoff=K, accepting=True), T0)
    assert edges(res) == [
        ("discovered", None, None),
        ("transition", None, S.DISCOVERED),
        ("transition", S.DISCOVERED, S.WATCHING),
    ]
    disc, first, move = res.outputs
    assert isinstance(disc, DiscoveredOut)
    assert disc.info.market_id == "m1"
    assert disc.raw == "{}"
    assert isinstance(first, TransitionOut)
    assert isinstance(move, TransitionOut)
    assert first.reason == FIRST_SEEN
    assert first.accepting_orders is True
    assert first.new_game_start_at == K
    assert first.previous_game_start_at is None
    assert first.from_observation is True
    assert move.reason == TIME_WINDOW
    assert move.accepting_orders is True
    assert move.previous_game_start_at is None
    assert move.new_game_start_at is None
    assert res.track is not None
    assert res.track.state is S.WATCHING
    assert res.track.game_start_at == K
    assert res.warnings == ()


def test_c1_first_seen_carries_accepting_orders_value_none() -> None:
    res = run(None, make_obs(kickoff=K, accepting=None), T0)
    first = transitions(res)[0]
    assert first.accepting_orders is None


def test_c2_same_observation_same_now_is_idempotent() -> None:
    obs = make_obs(kickoff=K)
    first = run(None, obs, T0)
    again = run(first.track, obs, T0)
    assert again.outputs == ()
    assert again.track == first.track
    assert again.warnings == ()


def test_c3_time_advance_gives_entry_window_then_nothing() -> None:
    obs = make_obs(kickoff=K)
    track = run(None, obs, T0).track
    res = run(track, obs, T0 + 12 * HR)
    assert edges(res) == [("transition", S.WATCHING, S.ENTRY_WINDOW)]
    out = only_transition(res)
    assert out.reason == TIME_WINDOW
    assert out.accepting_orders is True
    assert out.previous_game_start_at is None
    assert out.new_game_start_at is None
    assert res.track is not None
    assert res.track.state is S.ENTRY_WINDOW
    again = run(res.track, obs, T0 + 12 * HR)
    assert again.outputs == ()
    assert again.track == res.track


def test_c3_just_before_entry_boundary_gives_nothing() -> None:
    obs = make_obs(kickoff=K)
    track = run(None, obs, T0).track
    assert run(track, obs, T0 + 12 * HR - US).outputs == ()


def test_c4_kickoff_beyond_horizon_is_not_discovered() -> None:
    res = run(None, make_obs(kickoff=T0 + H + timedelta(seconds=1)), T0)
    assert res.outputs == ()
    assert res.track is None


def test_c4_kickoff_exactly_at_horizon_is_discovered() -> None:
    res = run(None, make_obs(kickoff=T0 + H), T0)
    assert edges(res) == [("discovered", None, None), ("transition", None, S.DISCOVERED)]
    assert res.track is not None
    assert res.track.state is S.DISCOVERED


def test_c4_unknown_kickoff_is_discovered_and_stays_discovered() -> None:
    obs = make_obs(kickoff=None)
    res = run(None, obs, T0)
    assert edges(res) == [("discovered", None, None), ("transition", None, S.DISCOVERED)]
    first = transitions(res)[0]
    assert first.new_game_start_at is None
    assert first.accepting_orders is True
    track = res.track
    for hours in (1, 24, 24 * 30):
        nxt = run(track, obs, T0 + hours * HR)
        assert nxt.outputs == ()
        assert nxt.track is not None
        assert nxt.track.state is S.DISCOVERED
        track = nxt.track


def test_c4_kickoff_appearing_later_moves_the_market() -> None:
    track = run(None, make_obs(kickoff=None), T0).track
    res = run(track, make_obs(kickoff=K), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.DISCOVERED, S.WATCHING)
    assert out.previous_game_start_at is None
    assert out.new_game_start_at == K


def test_c4_kickoff_appearing_far_out_is_a_same_state_event() -> None:
    track = run(None, make_obs(kickoff=None), T0).track
    far = T0 + 100 * HR
    out = only_transition(run(track, make_obs(kickoff=far), T0))
    assert (out.from_state, out.to_state) == (S.DISCOVERED, S.DISCOVERED)
    assert out.new_game_start_at == far
    assert out.reason == KICKOFF_CHANGED


def test_c5_new_closed_market_is_not_discovered() -> None:
    res = run(None, make_obs(kickoff=K, closed=True, prices=("1", "0")), T0)
    assert res.outputs == ()
    assert res.track is None


def test_c5_new_archived_market_is_not_discovered() -> None:
    res = run(None, make_obs(kickoff=K, archived=True), T0)
    assert res.outputs == ()
    assert res.track is None


def test_c6_new_market_already_past_kickoff() -> None:
    res = run(None, make_obs(kickoff=T0 - 10 * timedelta(minutes=1)), T0)
    assert edges(res) == [
        ("discovered", None, None),
        ("transition", None, S.DISCOVERED),
        ("transition", S.DISCOVERED, S.IN_PLAY),
    ]
    assert transitions(res)[1].reason == KICKOFF_TIME
    assert res.track is not None
    assert res.track.state is S.IN_PLAY


def test_new_market_inside_entry_window_goes_straight_to_entry_window() -> None:
    res = run(None, make_obs(kickoff=T0 + 6 * HR), T0)
    assert edges(res)[1:] == [
        ("transition", None, S.DISCOVERED),
        ("transition", S.DISCOVERED, S.ENTRY_WINDOW),
    ]


def test_entry_lead_equal_to_watch_lead_skips_watching() -> None:
    cfg = make_cfg(watch=24 * HR, entry=24 * HR)
    res = run(None, make_obs(kickoff=T0 + 20 * HR), T0, cfg)
    assert edges(res) == [
        ("discovered", None, None),
        ("transition", None, S.DISCOVERED),
        ("transition", S.DISCOVERED, S.ENTRY_WINDOW),
    ]
    assert all(o.to_state is not S.WATCHING for o in transitions(res))
    # and a tracked DISCOVERED market crossing the boundary also skips WATCHING
    track = run(None, make_obs(kickoff=T0 + 30 * HR), T0, cfg).track
    assert track is not None
    assert track.state is S.DISCOVERED
    res2 = run(track, make_obs(kickoff=T0 + 30 * HR), T0 + 6 * HR, cfg)
    assert edges(res2) == [("transition", S.DISCOVERED, S.ENTRY_WINDOW)]


# --- tracked market, kickoff changes (criteria 7 to 12) -----------------------


def test_c7_kickoff_change_same_state() -> None:
    track = make_track(state=S.WATCHING, kickoff=K)
    res = run(track, make_obs(kickoff=K + 2 * HR), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.WATCHING, S.WATCHING)
    assert out.previous_game_start_at == K
    assert out.new_game_start_at == K + 2 * HR
    assert out.accepting_orders is None
    assert out.reason == KICKOFF_CHANGED
    assert out.from_observation is True
    assert res.track is not None
    assert res.track.game_start_at == K + 2 * HR
    assert res.track.state is S.WATCHING


def test_c7_same_instant_in_another_timezone_is_no_change() -> None:
    track = make_track(state=S.WATCHING, kickoff=K)
    local = K.astimezone(timezone(timedelta(hours=-5)))
    res = run(track, make_obs(kickoff=local), T0)
    assert res.outputs == ()
    assert res.track == track


def test_c8_entry_window_kickoff_moves_out_demotes() -> None:
    track = make_track(state=S.ENTRY_WINDOW, kickoff=T0 + 6 * HR)
    res = run(track, make_obs(kickoff=T0 + 30 * HR), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.ENTRY_WINDOW, S.WATCHING)
    assert out.previous_game_start_at == T0 + 6 * HR
    assert out.new_game_start_at == T0 + 30 * HR
    assert out.accepting_orders is True
    assert res.track is not None
    assert res.track.state is S.WATCHING


def test_c9_kickoff_moves_into_the_past_goes_in_play() -> None:
    track = make_track(state=S.WATCHING, kickoff=K)
    new = T0 - timedelta(minutes=1)
    res = run(track, make_obs(kickoff=new), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.WATCHING, S.IN_PLAY)
    assert out.previous_game_start_at == K
    assert out.new_game_start_at == new


def test_c10_entry_window_kickoff_unknown_demotes_to_watching() -> None:
    kickoff = T0 + 6 * HR
    track = make_track(state=S.ENTRY_WINDOW, kickoff=kickoff)
    res = run(track, make_obs(kickoff=None), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.ENTRY_WINDOW, S.WATCHING)
    assert out.previous_game_start_at == kickoff
    assert out.new_game_start_at is None
    assert out.reason == KICKOFF_UNKNOWN
    assert res.track is not None
    assert res.track.state is S.WATCHING
    assert res.track.game_start_at is None


def test_c10_watching_kickoff_unknown_is_a_same_state_event() -> None:
    track = make_track(state=S.WATCHING, kickoff=K)
    res = run(track, make_obs(kickoff=None), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.WATCHING, S.WATCHING)
    assert out.previous_game_start_at == K
    assert out.new_game_start_at is None
    assert res.track is not None
    assert res.track.game_start_at is None


def test_c10_while_kickoff_unknown_nothing_reaches_entry_window() -> None:
    track = run(
        make_track(state=S.ENTRY_WINDOW, kickoff=T0 + 6 * HR), make_obs(kickoff=None), T0
    ).track
    assert track is not None
    for hours in (0, 1, 6, 7, 30, 24 * 30):
        res = run(track, make_obs(kickoff=None), T0 + hours * HR)
        assert res.outputs == ()
        assert res.track is not None
        assert res.track.state is S.WATCHING
        track = res.track
    # and the clock alone (no observation) does not promote it either
    assert run(track, None, T0 + 1000 * HR).outputs == ()


def test_c11_unparseable_kickoff_keeps_the_known_kickoff() -> None:
    kickoff = T0 + 6 * HR
    track = make_track(state=S.ENTRY_WINDOW, kickoff=kickoff)
    obs = make_obs(kickoff=None, unparseable=True)
    res = run(track, obs, T0)
    assert res.outputs == ()
    assert res.warnings == ()  # the mapper counts it (TR14)
    assert res.track is not None
    assert res.track.game_start_at == kickoff
    assert res.track.state is S.ENTRY_WINDOW


def test_c11_unparseable_kickoff_does_not_stop_the_clock() -> None:
    kickoff = T0 + 6 * HR
    track = make_track(state=S.ENTRY_WINDOW, kickoff=kickoff)
    obs = make_obs(kickoff=None, unparseable=True)
    res = run(track, obs, kickoff)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.ENTRY_WINDOW, S.IN_PLAY)
    assert out.previous_game_start_at is None
    assert out.new_game_start_at is None


def test_c12_in_play_kickoff_moved_later_stays_in_play() -> None:
    kickoff = T0 - HR
    track = make_track(state=S.IN_PLAY, kickoff=kickoff)
    res = run(track, make_obs(kickoff=T0 + 2 * HR), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.IN_PLAY, S.IN_PLAY)
    assert out.previous_game_start_at == kickoff
    assert out.new_game_start_at == T0 + 2 * HR
    assert res.track is not None
    assert res.track.state is S.IN_PLAY


def test_in_play_kickoff_unknown_stays_in_play() -> None:
    track = make_track(state=S.IN_PLAY, kickoff=T0 - HR)
    res = run(track, make_obs(kickoff=None), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.IN_PLAY, S.IN_PLAY)
    assert out.new_game_start_at is None
    assert out.previous_game_start_at == T0 - HR


# --- accepting_orders (criteria 13 and 14) ------------------------------------


def test_c13_suspended_then_resumed() -> None:
    track = make_track(state=S.ENTRY_WINDOW, kickoff=T0 + 6 * HR, accepting=True)
    res = run(track, make_obs(kickoff=T0 + 6 * HR, accepting=False), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.ENTRY_WINDOW, S.ENTRY_WINDOW)
    assert out.accepting_orders is False
    assert out.reason == SUSPENDED
    assert out.previous_game_start_at is None
    assert out.new_game_start_at is None
    assert res.track is not None
    assert res.track.accepting_orders is False
    back = run(res.track, make_obs(kickoff=T0 + 6 * HR, accepting=True), T0)
    out2 = only_transition(back)
    assert out2.accepting_orders is True
    assert out2.reason == RESUMED
    assert (out2.from_state, out2.to_state) == (S.ENTRY_WINDOW, S.ENTRY_WINDOW)


def test_c13_unchanged_accepting_orders_gives_nothing() -> None:
    track = make_track(state=S.ENTRY_WINDOW, kickoff=T0 + 6 * HR, accepting=False)
    assert run(track, make_obs(kickoff=T0 + 6 * HR, accepting=False), T0).outputs == ()


def test_c14_kickoff_and_accepting_orders_change_together() -> None:
    track = make_track(state=S.WATCHING, kickoff=K, accepting=True)
    res = run(track, make_obs(kickoff=K + HR, accepting=False), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.WATCHING, S.WATCHING)
    assert out.accepting_orders is False
    assert out.previous_game_start_at == K
    assert out.new_game_start_at == K + HR


# --- obs=None (criterion 15) --------------------------------------------------


def test_c15_clock_only_kickoff_time() -> None:
    track = make_track(state=S.ENTRY_WINDOW, kickoff=T0)
    res = run(track, None, T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.ENTRY_WINDOW, S.IN_PLAY)
    assert out.reason == KICKOFF_TIME
    assert out.previous_game_start_at is None
    assert out.new_game_start_at is None
    assert out.from_observation is False
    # Plan behaviour text: a state change carries the track's current accepting_orders.
    assert out.accepting_orders is True
    assert res.track is not None
    assert res.track.state is S.IN_PLAY
    assert res.track.game_start_at == T0


def test_c15_clock_only_window_crossing() -> None:
    track = make_track(state=S.WATCHING, kickoff=K)
    res = run(track, None, T0 + 12 * HR)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.WATCHING, S.ENTRY_WINDOW)
    assert out.from_observation is False


def test_c15_no_boundary_crossed_gives_nothing() -> None:
    track = make_track(state=S.ENTRY_WINDOW, kickoff=T0 + 6 * HR)
    res = run(track, None, T0)
    assert res.outputs == ()
    assert res.track == track
    assert res.warnings == ()


def test_c15_absence_never_infers_kickoff_or_accepting_orders() -> None:
    track = make_track(state=S.WATCHING, kickoff=K, accepting=True)
    res = run(track, None, T0)
    assert res.outputs == ()
    assert res.track is not None
    assert res.track.game_start_at == K
    assert res.track.accepting_orders is True


def test_c15_clock_only_never_promotes_unknown_kickoff() -> None:
    track = make_track(state=S.DISCOVERED, kickoff=None)
    assert run(track, None, T0 + 24 * 30 * HR).outputs == ()


# --- resolution (criteria 16 to 21, OD7) ---------------------------------------


def test_c16_in_play_final_prices_resolve_normal() -> None:
    track = make_track(state=S.IN_PLAY, kickoff=T0 - 3 * HR)
    obs = make_obs(kickoff=T0 - 3 * HR, closed=True, prices=("1", "0"))
    res = run(track, obs, T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.IN_PLAY, S.RESOLVED)
    assert out.resolution_kind is ResolutionKind.NORMAL
    assert out.winning_token_id == TOKENS[0].token_id
    assert out.accepting_orders is False
    assert res.track is not None
    assert res.track.state is S.RESOLVED


def test_c16_second_outcome_and_three_outcomes() -> None:
    track = make_track(state=S.IN_PLAY, kickoff=T0 - 3 * HR)
    obs = make_obs(kickoff=T0 - 3 * HR, closed=True, prices=("0", "1"))
    assert only_transition(run(track, obs, T0)).winning_token_id == TOKENS[1].token_id
    track3 = make_track(state=S.IN_PLAY, kickoff=T0 - 3 * HR, outcomes=THREE_TOKENS)
    obs3 = make_obs(kickoff=T0 - 3 * HR, closed=True, prices=("0", "0", "1"), outcomes=THREE_TOKENS)
    assert only_transition(run(track3, obs3, T0)).winning_token_id == "tok-c"


def test_c17_pending_then_final() -> None:
    kickoff = T0 - 3 * HR
    track = make_track(state=S.IN_PLAY, kickoff=kickoff)
    t1, t2, t3 = T0, T0 + HR, T0 + 2 * HR
    pending = make_obs(kickoff=kickoff, closed=True, prices=("0.97", "0.03"), accepting=False)
    r1 = run(track, pending, t1)
    out = only_transition(r1)
    assert (out.from_state, out.to_state) == (S.IN_PLAY, S.IN_PLAY)
    assert out.accepting_orders is False
    assert out.reason == CLOSED_PENDING_RESOLUTION
    assert out.resolution_kind is None
    assert r1.track is not None
    assert r1.track.closed_since == t1
    assert r1.track.state is S.IN_PLAY
    r2 = run(r1.track, pending, t2)
    assert r2.outputs == ()
    assert r2.track is not None
    assert r2.track.closed_since == t1
    final = make_obs(kickoff=kickoff, closed=True, prices=("1", "0"), accepting=False)
    r3 = run(r2.track, final, t3)
    out3 = only_transition(r3)
    assert (out3.from_state, out3.to_state) == (S.IN_PLAY, S.RESOLVED)
    assert out3.resolution_kind is ResolutionKind.NORMAL


def test_c17_pending_observation_claiming_accepting_orders_is_not_a_resume() -> None:
    """OD7: while closed, an observation saying accepting_orders=True is not a resume."""
    kickoff = T0 - 3 * HR
    pending = make_obs(kickoff=kickoff, closed=True, prices=("0.97", "0.03"), accepting=True)
    track = make_track(state=S.IN_PLAY, kickoff=kickoff, accepting=False, closed_since=T0 - HR)
    res = run(track, pending, T0)
    assert res.outputs == ()
    assert res.track is not None
    assert res.track.accepting_orders is False
    assert res.track.state is S.IN_PLAY
    assert res.track.closed_since == T0 - HR
    # the same through the first-closed path: no suspended/resumed reason ever appears
    first = run(make_track(state=S.IN_PLAY, kickoff=kickoff), pending, T0)
    out = only_transition(first)
    assert out.reason == CLOSED_PENDING_RESOLUTION
    assert out.accepting_orders is False
    again = run(first.track, pending, T0 + HR)
    assert again.outputs == ()


def test_c18_pending_times_out_as_unknown() -> None:
    kickoff = T0 - 3 * HR
    t1 = T0
    pending = make_obs(kickoff=kickoff, closed=True, prices=("0.97", "0.03"), accepting=False)
    track = run(make_track(state=S.IN_PLAY, kickoff=kickoff), pending, t1).track
    assert track is not None
    assert run(track, pending, t1 + R - US).outputs == ()
    res = run(track, pending, t1 + R)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.IN_PLAY, S.RESOLVED)
    assert out.resolution_kind is ResolutionKind.UNKNOWN
    assert out.reason == RESOLUTION_TIMEOUT
    assert out.accepting_orders is False
    assert out.winning_token_id is None
    assert out.winning_outcome is None


def test_c18_timeout_fires_without_an_observation() -> None:
    kickoff = T0 - 3 * HR
    pending = make_obs(kickoff=kickoff, closed=True, prices=("0.97", "0.03"), accepting=False)
    track = run(make_track(state=S.IN_PLAY, kickoff=kickoff), pending, T0).track
    assert track is not None
    assert run(track, None, T0 + R - US).outputs == ()
    out = only_transition(run(track, None, T0 + R))
    assert (out.to_state, out.resolution_kind, out.reason) == (
        S.RESOLVED,
        ResolutionKind.UNKNOWN,
        RESOLUTION_TIMEOUT,
    )
    assert out.from_observation is False


def test_c18_timeout_honours_configured_value() -> None:
    cfg = make_cfg(timeout=timedelta(days=3))
    kickoff = T0 - 3 * HR
    pending = make_obs(kickoff=kickoff, closed=True, prices=("0.97", "0.03"), accepting=False)
    track = run(make_track(state=S.IN_PLAY, kickoff=kickoff), pending, T0, cfg).track
    assert track is not None
    assert run(track, None, T0 + timedelta(days=3) - US, cfg).outputs == ()
    assert only_transition(run(track, None, T0 + timedelta(days=3), cfg)).to_state is S.RESOLVED


def test_c19_watching_closed_pending_then_final() -> None:
    track = make_track(state=S.WATCHING, kickoff=K)
    pending = make_obs(kickoff=K, closed=True, prices=("0.97", "0.03"), accepting=True)
    r1 = run(track, pending, T0)
    out = only_transition(r1)
    assert (out.from_state, out.to_state) == (S.WATCHING, S.WATCHING)
    assert out.accepting_orders is False
    assert out.reason == CLOSED_PENDING_RESOLUTION
    assert r1.track is not None
    final = make_obs(kickoff=K, closed=True, prices=("0", "1"), accepting=False)
    out2 = only_transition(run(r1.track, final, T0 + HR))
    assert (out2.from_state, out2.to_state) == (S.WATCHING, S.RESOLVED)
    assert out2.resolution_kind is ResolutionKind.NORMAL
    assert out2.winning_token_id == TOKENS[1].token_id


def test_c19_closed_market_with_final_prices_on_first_sight_resolves_directly() -> None:
    track = make_track(state=S.WATCHING, kickoff=K)
    obs = make_obs(kickoff=K, closed=True, prices=("1", "0"), accepting=True)
    res = run(track, obs, T0)
    assert edges(res) == [("transition", S.WATCHING, S.RESOLVED)]
    assert only_transition(res).accepting_orders is False


@pytest.mark.parametrize("state", [S.DISCOVERED, S.WATCHING, S.ENTRY_WINDOW, S.IN_PLAY])
@pytest.mark.parametrize("closed", [False, True])
def test_c20_archived_without_final_prices_resolves_unknown(state: S, closed: bool) -> None:
    track = make_track(state=state, kickoff=K if state is not S.IN_PLAY else T0 - HR)
    obs = make_obs(
        kickoff=track.game_start_at, archived=True, closed=closed, prices=("0.97", "0.03")
    )
    out = only_transition(run(track, obs, T0))
    assert (out.from_state, out.to_state) == (state, S.RESOLVED)
    assert out.resolution_kind is ResolutionKind.UNKNOWN
    assert out.reason == ARCHIVED
    assert out.accepting_orders is False


def test_c20_archived_with_missing_prices_resolves_unknown() -> None:
    track = make_track(state=S.WATCHING, kickoff=K)
    obs = make_obs(kickoff=K, archived=True, closed=True, prices=None)
    out = only_transition(run(track, obs, T0))
    assert out.resolution_kind is ResolutionKind.UNKNOWN
    assert out.reason == ARCHIVED


def test_c20_archived_with_final_prices_resolves_normal_not_unknown() -> None:
    track = make_track(state=S.IN_PLAY, kickoff=T0 - HR)
    obs = make_obs(kickoff=T0 - HR, archived=True, closed=True, prices=("1", "0"))
    out = only_transition(run(track, obs, T0))
    assert out.resolution_kind is ResolutionKind.NORMAL
    assert out.winning_token_id == TOKENS[0].token_id


def test_c21_every_resolved_output_has_accepting_orders_false() -> None:
    kickoff = T0 - HR
    results = [
        # final prices, obs claims it still accepts orders
        run(
            make_track(state=S.IN_PLAY, kickoff=kickoff),
            make_obs(kickoff=kickoff, closed=True, prices=("1", "0"), accepting=True),
            T0,
        ),
        # archived, obs claims it still accepts orders
        run(
            make_track(state=S.IN_PLAY, kickoff=kickoff),
            make_obs(kickoff=kickoff, archived=True, prices=("0.97", "0.03"), accepting=True),
            T0,
        ),
        # clock-only timeout of a track whose last accepting_orders was True
        run(
            make_track(state=S.IN_PLAY, kickoff=kickoff, accepting=True, closed_since=T0 - R),
            None,
            T0,
        ),
        # final prices and obs accepting_orders None
        run(
            make_track(state=S.IN_PLAY, kickoff=kickoff),
            make_obs(kickoff=kickoff, closed=True, prices=("0", "1"), accepting=None),
            T0,
        ),
    ]
    for res in results:
        out = only_transition(res)
        assert out.to_state is S.RESOLVED
        assert out.accepting_orders is False


# --- RESOLVED is terminal (criterion 22) ---------------------------------------


@pytest.mark.parametrize(
    "obs",
    [
        None,
        make_obs(kickoff=T0 + 5 * HR),
        make_obs(kickoff=None, accepting=False),
        make_obs(kickoff=T0 + 5 * HR, closed=True, prices=("1", "0")),
        make_obs(kickoff=T0 + 5 * HR, archived=True),
        make_obs(kickoff=None, unparseable=True),
    ],
)
def test_c22_resolved_track_never_produces_outputs(obs: object) -> None:
    track = make_track(state=S.RESOLVED, kickoff=T0 - 3 * HR, accepting=False)
    for now in (T0, T0 + R, T0 + 365 * 24 * HR):
        res = run(track, obs, now)  # type: ignore[arg-type]
        assert res.outputs == ()
        assert res.track == track


# --- identity conflict (criterion 23) -------------------------------------------


def test_c23_different_token_ids_is_an_identity_conflict() -> None:
    track = make_track(state=S.WATCHING, kickoff=K)
    other = (
        TOKENS[0].model_copy(update={"token_id": "tok-z"}),
        TOKENS[1],
    )
    res = run(track, make_obs(kickoff=K + 2 * HR, accepting=False, outcomes=other), T0)
    assert res.outputs == ()
    assert res.track == track
    assert res.warnings == ("identity_conflict",)


# --- criterion 24 and cross-cutting rules --------------------------------------


def test_c24_a_sweep_of_scenarios_all_build_valid_payloads() -> None:
    kickoff = T0 + 6 * HR
    scenarios = [
        (None, make_obs(kickoff=K), T0),
        (None, make_obs(kickoff=None, accepting=None), T0),
        (None, make_obs(kickoff=T0 - HR), T0),
        (make_track(state=S.WATCHING, kickoff=K), make_obs(kickoff=K + HR), T0),
        (make_track(state=S.ENTRY_WINDOW, kickoff=kickoff), make_obs(kickoff=None), T0),
        (make_track(state=S.WATCHING, kickoff=K), make_obs(kickoff=None), T0),
        (make_track(state=S.IN_PLAY, kickoff=T0 - HR), make_obs(kickoff=T0 + 2 * HR), T0),
        (
            make_track(state=S.ENTRY_WINDOW, kickoff=kickoff),
            make_obs(kickoff=kickoff, accepting=False),
            T0,
        ),
        (make_track(state=S.ENTRY_WINDOW, kickoff=T0), None, T0),
        (
            make_track(state=S.IN_PLAY, kickoff=T0 - HR),
            make_obs(kickoff=T0 - HR, closed=True, prices=("1", "0")),
            T0,
        ),
        (
            make_track(state=S.IN_PLAY, kickoff=T0 - HR),
            make_obs(kickoff=T0 - HR, closed=True, prices=("0.97", "0.03")),
            T0,
        ),
        (
            make_track(state=S.IN_PLAY, kickoff=T0 - HR),
            make_obs(kickoff=T0 - HR, archived=True, prices=("0.97", "0.03")),
            T0,
        ),
    ]
    built = 0
    for track, obs, now in scenarios:
        res = run(track, obs, now)  # run() builds every payload
        for out in transitions(res):
            payload = to_payload(out)
            assert payload.market_id == "m1"
            assert payload.condition_id == "0xcond1"
            built += 1
    assert built >= len(scenarios)


def test_at_most_one_transition_for_a_tracked_market() -> None:
    # kickoff change + accepting change + window change + closed all at once
    track = make_track(state=S.WATCHING, kickoff=K, accepting=True)
    obs = make_obs(kickoff=T0 - HR, accepting=False, closed=True, prices=("1", "0"))
    res = run(track, obs, T0)
    assert len(res.outputs) == 1
    out = only_transition(res)
    assert out.to_state is S.RESOLVED
    assert out.accepting_orders is False


@pytest.mark.parametrize("state", [S.IN_PLAY, S.RESOLVED])
def test_nothing_moves_backwards_from_in_play_or_resolved(state: S) -> None:
    track = make_track(state=state, kickoff=T0 - HR)
    for kickoff in (None, T0 + HR, T0 + 6 * HR, T0 + 30 * HR, T0 + 100 * HR):
        res = run(track, make_obs(kickoff=kickoff), T0)
        for out in transitions(res):
            assert out.to_state in (S.IN_PLAY, S.RESOLVED)
            assert out.to_state is state or state is S.IN_PLAY
        assert res.track is not None
        assert res.track.state is state


def test_step_is_idempotent_across_a_scripted_sequence() -> None:
    obs = make_obs(kickoff=K)
    track = None
    for now in (T0, T0 + 12 * HR, K, K + 3 * HR):
        res = run(track, obs, now)
        again = run(res.track, obs, now)
        assert again.outputs == ()
        assert again.track == res.track
        track = res.track
    assert track is not None
    assert track.state is S.IN_PLAY


def test_non_utc_now_gives_same_outputs() -> None:
    obs = make_obs(kickoff=K)
    local = (T0 + 12 * HR).astimezone(timezone(timedelta(hours=5, minutes=30)))
    base = run(None, obs, T0).track
    assert run(base, obs, local).outputs == run(base, obs, T0 + 12 * HR).outputs
    assert isinstance(local, datetime)


# --- reopen (plan 2.4 "Exceptions", added after the S8 review) -----------------


def _closed_track(state: S = S.WATCHING, kickoff: datetime = K) -> Track:
    return make_track(state=state, kickoff=kickoff, accepting=False, closed_since=T0 - HR)


def test_reopen_with_accepting_orders_true() -> None:
    res = run(_closed_track(), make_obs(kickoff=K, accepting=True), T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.WATCHING, S.WATCHING)
    assert out.reason == REOPENED
    assert out.accepting_orders is True
    assert out.from_observation is True
    assert res.track is not None
    assert res.track.closed_since is None
    assert res.track.accepting_orders is True
    assert res.track.state is S.WATCHING


def test_reopen_with_accepting_orders_none_carries_the_tracks_value() -> None:
    res = run(_closed_track(), make_obs(kickoff=K, accepting=None), T0)
    out = only_transition(res)  # run() already built the payload, so L3 holds
    assert out.reason == REOPENED
    assert out.accepting_orders is False
    assert (out.from_state, out.to_state) == (S.WATCHING, S.WATCHING)
    assert res.track is not None
    assert res.track.closed_since is None
    assert to_payload(out).accepting_orders is False


def test_reopen_plus_clock_move_is_one_event_to_the_clock_target() -> None:
    res = run(_closed_track(), make_obs(kickoff=K, accepting=True), T0 + 12 * HR)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.WATCHING, S.ENTRY_WINDOW)
    assert out.reason == REOPENED
    assert res.track is not None
    assert res.track.state is S.ENTRY_WINDOW
    assert res.track.closed_since is None


def test_reopen_is_idempotent() -> None:
    obs = make_obs(kickoff=K, accepting=True)
    first = run(_closed_track(), obs, T0)
    again = run(first.track, obs, T0)
    assert again.outputs == ()
    assert again.track == first.track
    assert run(first.track, obs, T0 + HR).outputs == ()


def test_first_close_plus_window_move_keeps_closed_pending_reason() -> None:
    track = make_track(state=S.WATCHING, kickoff=K, accepting=True)
    pending = make_obs(kickoff=K, closed=True, prices=("0.97", "0.03"), accepting=True)
    now = T0 + 12 * HR
    res = run(track, pending, now)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.WATCHING, S.ENTRY_WINDOW)
    assert out.reason == CLOSED_PENDING_RESOLUTION
    assert out.accepting_orders is False
    assert res.track is not None
    assert res.track.closed_since == now
    assert res.track.state is S.ENTRY_WINDOW


def test_first_close_plus_kickoff_move_keeps_closed_pending_reason() -> None:
    track = make_track(state=S.ENTRY_WINDOW, kickoff=T0, accepting=True)
    pending = make_obs(kickoff=T0, closed=True, prices=("0.97", "0.03"), accepting=False)
    res = run(track, pending, T0)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.ENTRY_WINDOW, S.IN_PLAY)
    assert out.reason == CLOSED_PENDING_RESOLUTION
    assert out.accepting_orders is False
    assert res.track is not None
    assert res.track.closed_since == T0


def test_naive_now_raises_value_error() -> None:
    naive = datetime(2026, 11, 27, 12, 0)  # noqa: DTZ001
    with pytest.raises(ValueError):
        step(None, make_obs(kickoff=K), now=naive, cfg=CFG)
    with pytest.raises(ValueError):
        step(make_track(state=S.WATCHING, kickoff=K), None, now=naive, cfg=CFG)


def test_unparseable_kickoff_when_kickoff_already_unknown_is_silent() -> None:
    track = make_track(state=S.WATCHING, kickoff=None)
    res = run(track, make_obs(kickoff=None, unparseable=True), T0)
    assert res.outputs == ()
    assert res.warnings == ()
    assert res.track == track


def test_reopened_constant_exists() -> None:
    assert lifecycle.REOPENED == "reopened"


# --- OD18: staleness timeout. step(..., unobservable=True) is the service's signal -------------
# Interface: ``step(track, obs, *, now, cfg, unobservable: bool = False)``; ``stale_after`` is a
# ``DiscoveryConfig`` field (default 24h); ``lifecycle.STALE_UNOBSERVED == "stale_unobserved"``.

STALE = timedelta(hours=24)


def _stale_step(
    track: Track | None, now: datetime, cfg: DiscoveryConfig = CFG, *, unobservable: bool = True
) -> lifecycle.StepResult:
    return step(track, None, now=now, cfg=cfg, unobservable=unobservable)


def test_od18_constant_value() -> None:
    assert lifecycle.STALE_UNOBSERVED == "stale_unobserved"
    assert "STALE_UNOBSERVED" in lifecycle.__all__


def test_od18_in_play_unobservable_resolves_unknown_at_exactly_stale_after() -> None:
    track = make_track(state=S.IN_PLAY, kickoff=K)
    res = _stale_step(track, K + STALE)
    out = only_transition(res)
    assert (out.from_state, out.to_state) == (S.IN_PLAY, S.RESOLVED)
    assert out.resolution_kind is ResolutionKind.UNKNOWN
    assert out.reason == lifecycle.STALE_UNOBSERVED
    assert out.accepting_orders is False
    assert out.winning_token_id is None and out.winning_outcome is None
    assert out.from_observation is False
    to_payload(out)  # rules L1 to L7 hold
    assert res.track is not None and res.track.state is S.RESOLVED


def test_od18_one_microsecond_before_stale_after_nothing_happens() -> None:
    track = make_track(state=S.IN_PLAY, kickoff=K)
    assert _stale_step(track, K + STALE - US).outputs == ()


def test_od18_without_the_flag_the_step_never_goes_stale() -> None:
    track = make_track(state=S.IN_PLAY, kickoff=K)
    assert _stale_step(track, K + 10 * STALE, unobservable=False).outputs == ()


def test_od18_a_track_without_a_kickoff_is_never_stale() -> None:
    track = make_track(state=S.IN_PLAY, kickoff=None)
    assert _stale_step(track, K + 10 * STALE).outputs == ()


@pytest.mark.parametrize("state", [S.DISCOVERED, S.WATCHING, S.ENTRY_WINDOW])
def test_od18_a_track_not_in_play_is_never_stale_resolved(state: S) -> None:
    track = make_track(state=state, kickoff=K)
    res = _stale_step(track, K - 2 * HR)
    assert not [o for o in res.outputs if getattr(o, "to_state", None) is S.RESOLVED]


def test_od18_a_resolved_track_stays_quiet() -> None:
    track = make_track(state=S.RESOLVED, kickoff=K)
    assert _stale_step(track, K + 10 * STALE).outputs == ()


def test_od18_stale_after_honours_configuration() -> None:
    cfg = CFG.model_copy(update={"stale_after": timedelta(hours=6)})
    track = make_track(state=S.IN_PLAY, kickoff=K)
    assert _stale_step(track, K + 6 * HR - US, cfg).outputs == ()
    assert only_transition(_stale_step(track, K + 6 * HR, cfg)).to_state is S.RESOLVED


def test_od18_an_unobservable_new_market_is_not_tracked() -> None:
    assert _stale_step(None, K + STALE).track is None


# --- OD18c: closed-pending markets are exempt from staleness; default timeout is 24h -----------


def _pending_track(closed_at: datetime) -> Track:
    return make_track(state=S.IN_PLAY, kickoff=K, accepting=False, closed_since=closed_at)


def test_od18c_a_closed_pending_track_is_not_stale_resolved() -> None:
    track = _pending_track(K + HR)  # CFG has resolution_timeout = 7d: not yet passed
    res = _stale_step(track, K + 48 * HR)
    assert res.outputs == ()


def test_od18c_a_closed_pending_track_past_the_timeout_resolves_as_resolution_timeout() -> None:
    cfg = CFG.model_copy(update={"resolution_timeout": timedelta(hours=24)})
    track = _pending_track(K + HR)
    assert _stale_step(track, K + 25 * HR - US, cfg).outputs == ()
    out = only_transition(_stale_step(track, K + 25 * HR, cfg))
    assert (out.from_state, out.to_state) == (S.IN_PLAY, S.RESOLVED)
    assert out.resolution_kind is ResolutionKind.UNKNOWN
    assert out.reason == RESOLUTION_TIMEOUT


def test_od18c_default_resolution_timeout_is_24h_end_to_end() -> None:
    cfg = DiscoveryConfig()
    assert cfg.resolution_timeout == timedelta(hours=24)
    kickoff = T0 - 3 * HR
    pending = make_obs(kickoff=kickoff, closed=True, prices=("0.97", "0.03"), accepting=False)
    track = run(make_track(state=S.IN_PLAY, kickoff=kickoff), pending, T0, cfg).track
    assert track is not None
    assert run(track, pending, T0 + 24 * HR - US, cfg).outputs == ()
    out = only_transition(run(track, pending, T0 + 24 * HR, cfg))
    assert out.to_state is S.RESOLVED
    assert out.resolution_kind is ResolutionKind.UNKNOWN
    assert out.reason == RESOLUTION_TIMEOUT
    assert out.accepting_orders is False
