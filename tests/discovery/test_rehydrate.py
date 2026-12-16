"""S10: rebuild discovery state from past events (plan docs/plans/phase1-discovery.md, S10).

``rehydrate(events) -> (DiscoveryState, RehydrateReport)`` folds in input order (OD10).
Criteria 2 to 4 (restart idempotency) also drive S8's ``step`` and S9's ``build_events``.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.emit import build_events
from polymake.discovery.lifecycle import REOPENED, step
from polymake.discovery.model import (
    DiscoveredOut,
    DiscoveryState,
    MarketObservation,
    Track,
    TransitionOut,
)
from polymake.discovery.rehydrate import rehydrate
from polymake.events import dump_event, parse_event
from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered, MarketInfo, OutcomeToken
from polymake.events.primitives import LifecycleState, ResolutionKind, Sport
from tests.conftest import (
    T0,
    FixedClock,
    StepClock,
    make_band_delta,
    make_band_snapshot,
    make_discovered,
    make_lifecycle,
    make_trade,
    t,
)

SAMPLE_STREAM = Path(__file__).parents[1] / "fixtures" / "events" / "phase1_sample_stream.jsonl"
H = timedelta(hours=1)
R = timedelta(days=7)
CFG = DiscoveryConfig(
    horizon=timedelta(days=7),
    watch_lead=timedelta(hours=48),
    entry_lead=timedelta(hours=12),
    poll_interval=timedelta(hours=1),
    resolution_timeout=timedelta(days=7),
)
KICKOFF = T0 + timedelta(hours=24)
RAW = '{"id":"m1"}'


def _info(kickoff: datetime | None = KICKOFF) -> MarketInfo:
    return MarketInfo.model_validate(
        {
            "market_id": "m1",
            "condition_id": "0xcond1",
            "slug": None,
            "question": "Arsenal vs Chelsea?",
            "sport": Sport.SOCCER,
            "outcomes": (
                OutcomeToken(token_id="tokA", outcome="Arsenal"),
                OutcomeToken(token_id="tokB", outcome="Chelsea"),
            ),
            "game_start_at": kickoff,
            "liquidity": None,
            "event_slug": None,
            "accepting_orders": True,
        }
    )


def _tr(**kw: object) -> TransitionOut:
    data: dict[str, object] = {
        "market_id": "m1",
        "condition_id": "0xcond1",
        "to_state": LifecycleState.DISCOVERED,
        "from_observation": True,
    }
    data.update(kw)
    return TransitionOut.model_validate(data)


def _built(
    outs: tuple[DiscoveredOut | TransitionOut, ...],
    *,
    before: Track | None = None,
    start: int = 0,
) -> tuple[EventBase, ...]:
    obs = MarketObservation(
        info=_info(),
        active=True,
        closed=False,
        archived=False,
        outcome_prices=None,
        uma_resolution_status=None,
        kickoff_unparseable=False,
        raw=RAW,
    )
    clock = StepClock(T0 + timedelta(seconds=start))
    return build_events(outs, track_before=before, obs=obs, clock=clock)


def _first_seen_events() -> tuple[EventBase, ...]:
    """S8 criterion 1 outputs, through S9."""
    return _built(
        (
            DiscoveredOut(info=_info(), raw=RAW),
            _tr(
                from_state=None,
                to_state=LifecycleState.DISCOVERED,
                reason="first_seen",
                accepting_orders=True,
                new_game_start_at=KICKOFF,
            ),
            _tr(
                from_state=LifecycleState.DISCOVERED,
                to_state=LifecycleState.WATCHING,
                reason="time_window",
                accepting_orders=True,
            ),
        )
    )


def _tracks(state: DiscoveryState) -> dict[str, Track]:
    return dict(state.tracks)


# --- fold basics --------------------------------------------------------------------


def test_empty_input_gives_empty_state_and_no_orphans() -> None:
    state, report = rehydrate([])
    assert _tracks(state) == {}
    assert report.orphans == 0


def test_accepts_any_iterable_including_a_one_shot_generator() -> None:
    def gen() -> Iterator[EventBase]:
        yield from _first_seen_events()

    state, _ = rehydrate(gen())
    assert set(state.tracks) == {"m1"}


def test_discovered_event_creates_a_track_from_its_market_info() -> None:
    state, report = rehydrate([make_discovered(1, ts=t(0))])
    track = state.tracks["m1"]
    assert track.info == make_discovered(1).payload.market
    assert track.state is LifecycleState.DISCOVERED
    assert track.closed_since is None
    assert report.orphans == 0


# --- criterion 1: fold equals the track step returned ---------------------------------


def test_fold_of_first_seen_batch_gives_the_expected_watching_track() -> None:
    events = _first_seen_events()
    state, report = rehydrate(events)
    assert _tracks(state) == {
        "m1": Track(
            info=_info(),
            state=LifecycleState.WATCHING,
            game_start_at=KICKOFF,
            accepting_orders=True,
            closed_since=None,
            last_event_id=events[-1].event_id,
        )
    }
    assert report.orphans == 0


def test_fold_of_first_seen_then_kickoff_move_matches_s8_criterion_7() -> None:
    first = _first_seen_events()
    before = rehydrate(first)[0].tracks["m1"]
    moved = KICKOFF + timedelta(hours=2)
    second = _built(
        (
            _tr(
                from_state=LifecycleState.WATCHING,
                to_state=LifecycleState.WATCHING,
                reason="kickoff_changed",
                previous_game_start_at=KICKOFF,
                new_game_start_at=moved,
            ),
        ),
        before=before,
        start=3600,
    )
    state, _ = rehydrate((*first, *second))
    track = state.tracks["m1"]
    assert track.state is LifecycleState.WATCHING
    assert track.game_start_at == moved
    assert track.accepting_orders is True  # None on the event leaves it unchanged
    assert track.last_event_id == second[-1].event_id
    assert second[0].causation_id == before.last_event_id


def test_folding_is_idempotent_for_the_same_input() -> None:
    events = _first_seen_events()
    assert _tracks(rehydrate(events)[0]) == _tracks(rehydrate(events)[0])


def test_round_trip_through_dump_and_parse_gives_the_same_state() -> None:
    events = _first_seen_events()
    parsed = [parse_event(dump_event(e)) for e in events]
    assert _tracks(rehydrate(parsed)[0]) == _tracks(rehydrate(events)[0])


# --- lifecycle field rules ------------------------------------------------------------


def _discovered_then(*lifecycle: EventBase) -> Track:
    state, _ = rehydrate([make_discovered(1, ts=t(0)), *lifecycle])
    return state.tracks["m1"]


def test_first_discovered_event_sets_kickoff_from_new_game_start_at() -> None:
    track = _discovered_then(
        make_lifecycle(2, ts=t(1), to_state="discovered", new_game_start_at=KICKOFF)
    )
    assert track.game_start_at == KICKOFF
    assert track.state is LifecycleState.DISCOVERED


def test_state_follows_to_state() -> None:
    track = _discovered_then(
        make_lifecycle(2, ts=t(1), to_state="discovered", new_game_start_at=KICKOFF),
        make_lifecycle(3, ts=t(2), from_state="discovered", to_state="watching"),
        make_lifecycle(4, ts=t(3), from_state="watching", to_state="entry_window"),
    )
    assert track.state is LifecycleState.ENTRY_WINDOW
    assert track.game_start_at == KICKOFF  # a state change with no kickoff change keeps it
    assert track.last_event_id == UUID(int=4)


def test_kickoff_change_to_none_clears_the_kickoff() -> None:
    track = _discovered_then(
        make_lifecycle(2, ts=t(1), to_state="discovered", new_game_start_at=KICKOFF),
        make_lifecycle(3, ts=t(2), from_state="discovered", to_state="entry_window"),
        make_lifecycle(
            4,
            ts=t(3),
            from_state="entry_window",
            to_state="watching",
            previous_game_start_at=KICKOFF,
            new_game_start_at=None,
            reason="kickoff_unknown",
        ),
    )
    assert track.state is LifecycleState.WATCHING
    assert track.game_start_at is None


def test_accepting_orders_none_leaves_value_and_non_none_updates_it() -> None:
    track = _discovered_then(
        make_lifecycle(2, ts=t(1), to_state="discovered", accepting_orders=True),
        make_lifecycle(3, ts=t(2), from_state="discovered", to_state="watching"),
    )
    assert track.accepting_orders is True
    track = _discovered_then(
        make_lifecycle(2, ts=t(1), to_state="discovered", accepting_orders=True),
        make_lifecycle(
            3,
            ts=t(2),
            from_state="discovered",
            to_state="discovered",
            accepting_orders=False,
            reason="suspended",
        ),
    )
    assert track.accepting_orders is False
    assert track.state is LifecycleState.DISCOVERED


def test_same_state_accepting_change_does_not_touch_the_kickoff() -> None:
    track = _discovered_then(
        make_lifecycle(2, ts=t(1), to_state="discovered", new_game_start_at=KICKOFF),
        make_lifecycle(
            3,
            ts=t(2),
            from_state="discovered",
            to_state="discovered",
            accepting_orders=False,
            reason="suspended",
        ),
    )
    assert track.game_start_at == KICKOFF


# --- criterion 3: closed_since --------------------------------------------------------


def _pending_stream() -> tuple[EventBase, ...]:
    return (
        make_discovered(1, ts=t(0)),
        make_lifecycle(2, ts=t(1), to_state="discovered", new_game_start_at=T0 - 2 * H),
        make_lifecycle(3, ts=t(2), from_state="discovered", to_state="in_play"),
        make_lifecycle(
            4,
            ts=T0 + 5 * H,
            from_state="in_play",
            to_state="in_play",
            accepting_orders=False,
            reason="closed_pending_resolution",
        ),
    )


def test_closed_pending_resolution_event_sets_closed_since_to_its_ts() -> None:
    state, _ = rehydrate(_pending_stream())
    track = state.tracks["m1"]
    assert track.closed_since == T0 + 5 * H
    assert track.accepting_orders is False
    assert track.state is LifecycleState.IN_PLAY


def test_closed_since_is_not_set_by_other_reasons() -> None:
    track = _discovered_then(
        make_lifecycle(
            2,
            ts=t(1),
            from_state="discovered",
            to_state="discovered",
            accepting_orders=False,
            reason="suspended",
        )
    )
    assert track.closed_since is None


# --- criterion 4 (pure part): RESOLVED sticks -----------------------------------------


def _resolved_stream() -> tuple[EventBase, ...]:
    return (
        *_pending_stream(),
        make_lifecycle(
            5,
            ts=T0 + 6 * H,
            from_state="in_play",
            to_state="resolved",
            accepting_orders=False,
            resolution_kind="normal",
            winning_token_id="tokA",
            winning_outcome="Arsenal",
            reason="resolved",
        ),
    )


def test_resolved_event_leaves_a_resolved_track() -> None:
    track = rehydrate(_resolved_stream())[0].tracks["m1"]
    assert track.state is LifecycleState.RESOLVED
    assert track.accepting_orders is False
    assert track.last_event_id == UUID(int=5)


# --- criterion 5: orphans -------------------------------------------------------------


def test_lifecycle_event_without_a_discovered_event_is_an_orphan() -> None:
    state, report = rehydrate(
        [make_lifecycle(1, ts=t(0), from_state="discovered", to_state="watching")]
    )
    assert _tracks(state) == {}
    assert report.orphans == 1


def test_each_orphan_is_counted_and_known_markets_are_unaffected() -> None:
    stranger = make_lifecycle(7, ts=t(5), to_state="discovered")
    stranger = stranger.model_copy(
        update={"payload": stranger.payload.model_copy(update={"market_id": "zzz"})}
    )
    state, report = rehydrate(
        [
            stranger,
            make_discovered(1, ts=t(0)),
            make_lifecycle(2, ts=t(1), to_state="discovered"),
            stranger.model_copy(update={"event_id": UUID(int=8)}),
        ]
    )
    assert set(state.tracks) == {"m1"}
    assert report.orphans == 2


def test_input_order_is_respected_a_lifecycle_event_before_its_discovered_is_an_orphan() -> None:
    state, report = rehydrate(
        [
            make_lifecycle(2, ts=t(1), to_state="discovered"),
            make_discovered(1, ts=t(0)),
        ]
    )
    assert report.orphans == 1
    assert state.tracks["m1"].state is LifecycleState.DISCOVERED
    assert state.tracks["m1"].last_event_id != UUID(int=2)


# --- criterion 6: other event types ---------------------------------------------------


def test_book_and_trade_events_are_ignored() -> None:
    clean = _first_seen_events()
    noisy = (
        make_band_snapshot(ts=t(0)),
        clean[0],
        make_trade(51, ts=t(1)),
        clean[1],
        make_band_delta(ts=t(2)),
        clean[2],
    )
    state, report = rehydrate(noisy)
    assert _tracks(state) == _tracks(rehydrate(clean)[0])
    assert report.orphans == 0


def test_only_other_event_types_give_empty_state() -> None:
    state, report = rehydrate([make_trade(1), make_band_snapshot(), make_band_delta()])
    assert _tracks(state) == {}
    assert report.orphans == 0


def test_markets_are_tracked_independently() -> None:
    other = make_discovered(10, ts=t(0))
    other = other.model_copy(
        update={
            "payload": other.payload.model_copy(
                update={"market": other.payload.market.model_copy(update={"market_id": "m2"})}
            )
        }
    )
    assert isinstance(other, MarketDiscovered)
    state, _ = rehydrate(
        [
            make_discovered(1, ts=t(0)),
            other,
            make_lifecycle(2, ts=t(1), to_state="discovered"),
        ]
    )
    assert set(state.tracks) == {"m1", "m2"}
    assert state.tracks["m1"].last_event_id == UUID(int=2)
    assert state.tracks["m2"].last_event_id != UUID(int=2)


# --- criterion 7: the recorded sample stream ------------------------------------------


def test_sample_stream_folds_to_one_resolved_track() -> None:
    events = [parse_event(line) for line in SAMPLE_STREAM.read_text().splitlines() if line.strip()]
    state, report = rehydrate(events)
    assert set(state.tracks) == {"m1"}
    track = state.tracks["m1"]
    assert track.state is LifecycleState.RESOLVED
    assert track.accepting_orders is False
    assert report.orphans == 0


# --- S8-dependent criteria (2, 3, 4): restart idempotency through ``step`` -------------


def _obs(
    *,
    kickoff: datetime | None = KICKOFF,
    accepting: bool = True,
    closed: bool = False,
    archived: bool = False,
    prices: tuple[str, str] | None = None,
) -> MarketObservation:
    return MarketObservation(
        info=_info(kickoff).model_copy(update={"accepting_orders": accepting}),
        active=True,
        closed=closed,
        archived=archived,
        outcome_prices=None if prices is None else (Decimal(prices[0]), Decimal(prices[1])),
        uma_resolution_status=None,
        kickoff_unparseable=False,
        raw=RAW,
    )


def _drive(
    steps: list[tuple[MarketObservation | None, datetime]],
) -> tuple[list[EventBase], Track | None, MarketObservation | None, datetime]:
    """Run ``step`` + S9 over (obs, now) pairs; return events, final track, last obs/now."""
    track: Track | None = None
    events: list[EventBase] = []
    clock = FixedClock(T0)
    last_obs: MarketObservation | None = None
    last_now: datetime = T0
    for obs, now in steps:
        result = step(track, obs, now=now, cfg=CFG)
        clock.set(now)  # one clock read per tick: events carry the tick's `now`
        built = build_events(result.outputs, track_before=track, obs=obs, clock=clock)
        events.extend(built)
        track = result.track
        last_obs, last_now = obs, now
    return events, track, last_obs, last_now


_SCENARIOS: dict[str, list[tuple[MarketObservation | None, datetime]]] = {
    "s8_1_first_seen_watching": [(_obs(), T0)],
    "s8_3_entry_window": [(_obs(), T0), (_obs(), T0 + 12 * H)],
    "s8_7_kickoff_moved": [
        (_obs(), T0),
        (_obs(kickoff=KICKOFF + 2 * H), T0 + H),
    ],
    "s8_8_entry_window_to_watching": [
        (_obs(kickoff=T0 + 6 * H), T0),
        (_obs(kickoff=T0 + 30 * H), T0 + H),
    ],
    "s8_10_kickoff_unknown": [
        (_obs(kickoff=T0 + 6 * H), T0),
        (_obs(kickoff=None), T0 + H),
    ],
    "s8_13_suspended": [
        (_obs(kickoff=T0 + 6 * H), T0),
        (_obs(kickoff=T0 + 6 * H, accepting=False), T0 + H),
    ],
    "s8_15_clock_only_kickoff": [(_obs(kickoff=T0 + 6 * H), T0), (None, T0 + 6 * H)],
    "s8_16_resolved": [
        (_obs(kickoff=T0 - H), T0),
        (_obs(kickoff=T0 - H, closed=True, accepting=False, prices=("1", "0")), T0 + H),
    ],
    "s8_9_watching_to_in_play": [
        (_obs(), T0),
        (_obs(kickoff=T0), T0 + H),
    ],
    "s8_12_in_play_kickoff_moved": [
        (_obs(kickoff=T0 - H), T0),
        (_obs(kickoff=T0 + 2 * H), T0),
    ],
    "s8_14_kickoff_and_accepting": [
        (_obs(), T0),
        (_obs(kickoff=KICKOFF + 2 * H, accepting=False), T0 + H),
    ],
    "s8_18_timeout": [
        (_obs(kickoff=T0 - H), T0),
        (_obs(kickoff=T0 - H, closed=True, accepting=False, prices=("0.5", "0.5")), T0 + H),
        (_obs(kickoff=T0 - H, closed=True, accepting=False, prices=("0.5", "0.5")), T0 + H + R),
    ],
    "s8_18_timeout_clock_only": [
        (_obs(kickoff=T0 - H), T0),
        (_obs(kickoff=T0 - H, closed=True, accepting=False, prices=("0.5", "0.5")), T0 + H),
        (None, T0 + H + R),
    ],
    "s8_19_watching_closed_then_final": [
        (_obs(), T0),
        (_obs(closed=True, accepting=False, prices=("0.5", "0.5")), T0 + H),
        (_obs(closed=True, accepting=False, prices=("1", "0")), T0 + 2 * H),
    ],
    "s8_20_archived": [
        (_obs(), T0),
        (_obs(archived=True, closed=True, accepting=False, prices=("0.5", "0.5")), T0 + H),
    ],
    "reopened": [
        (_obs(kickoff=T0 - H), T0),
        (_obs(kickoff=T0 - H, closed=True, accepting=False, prices=("0.5", "0.5")), T0 + H),
        (_obs(kickoff=T0 - H, accepting=True), T0 + 3 * H),
    ],
    "s8_17_closed_pending": [
        (_obs(kickoff=T0 - H), T0),
        (_obs(kickoff=T0 - H, closed=True, accepting=False, prices=("0.5", "0.5")), T0 + H),
    ],
}


@pytest.mark.parametrize("name", sorted(_SCENARIOS))
def test_restart_idempotency_after_rehydrate_the_same_obs_gives_no_outputs(name: str) -> None:
    """Criterion 2 (needs S8 ``step``)."""

    events, track, last_obs, last_now = _drive(_SCENARIOS[name])
    assert track is not None
    state, report = rehydrate(events)
    assert report.orphans == 0
    assert state.tracks["m1"].state is track.state
    assert state.tracks["m1"].game_start_at == track.game_start_at
    assert state.tracks["m1"].accepting_orders == track.accepting_orders
    assert state.tracks["m1"].closed_since == track.closed_since
    assert state.tracks["m1"].last_event_id == events[-1].event_id
    again = step(state.tracks["m1"], last_obs, now=last_now, cfg=CFG)
    assert again.outputs == ()


def test_closed_since_survives_restart_so_the_resolution_timeout_still_fires() -> None:
    """Criterion 3 (needs S8 ``step``): pending at T1, rehydrate, timeout at T1 + 7d."""

    t1 = T0 + H
    pending = _obs(kickoff=T0 - H, closed=True, accepting=False, prices=("0.5", "0.5"))
    events, _, _, _ = _drive([(_obs(kickoff=T0 - H), T0), (pending, t1)])
    state, _ = rehydrate(events)
    track = state.tracks["m1"]
    assert track.closed_since == t1
    early = step(track, pending, now=t1 + timedelta(days=7) - timedelta(microseconds=1), cfg=CFG)
    assert early.outputs == ()
    late = step(track, pending, now=t1 + timedelta(days=7), cfg=CFG)
    (out,) = late.outputs
    assert isinstance(out, TransitionOut)
    assert out.to_state is LifecycleState.RESOLVED
    assert out.resolution_kind is ResolutionKind.UNKNOWN
    assert out.reason == "resolution_timeout"


def test_resolved_track_stays_resolved_and_later_steps_give_nothing() -> None:
    """Criterion 4 (needs S8 ``step``)."""

    state, _ = rehydrate(_resolved_stream())
    track = state.tracks["m1"]
    assert track.state is LifecycleState.RESOLVED
    later = T0 + timedelta(days=30)
    assert step(track, _obs(), now=later, cfg=CFG).outputs == ()
    assert step(track, None, now=later, cfg=CFG).outputs == ()


# --- reopened clears closed_since ------------------------------------------------------


def test_reopened_event_clears_closed_since_and_sets_accepting_orders() -> None:
    track = rehydrate(
        (
            *_pending_stream(),
            make_lifecycle(
                5,
                ts=T0 + 7 * H,
                from_state="in_play",
                to_state="in_play",
                accepting_orders=True,
                reason=REOPENED,
            ),
        )
    )[0].tracks["m1"]
    assert track.closed_since is None
    assert track.accepting_orders is True
    assert track.state is LifecycleState.IN_PLAY
    assert track.last_event_id == UUID(int=5)


def test_reopened_market_is_not_resolved_unknown_after_restart_past_the_timeout() -> None:
    """Regression: a reopened market restarted after closed_since + R must not time out."""
    t1 = T0 + H
    pending = _obs(kickoff=T0 - H, closed=True, accepting=False, prices=("0.5", "0.5"))
    reopened = _obs(kickoff=T0 - H, accepting=True)
    events, _, _, _ = _drive([(_obs(kickoff=T0 - H), T0), (pending, t1), (reopened, t1 + 2 * H)])
    state, _ = rehydrate(events)
    track = state.tracks["m1"]
    assert track.closed_since is None
    result = step(track, None, now=t1 + CFG.resolution_timeout + H, cfg=CFG)
    assert result.outputs == ()


# --- a repeat MarketDiscovered starts a fresh track (CF9, R4) ----------------------------


def test_repeat_discovered_event_gives_a_fresh_track() -> None:
    first = _pending_stream()  # discovered ... closed_pending_resolution at T0+5h
    again = make_discovered(10, ts=T0 + 6 * H)
    new_info = again.payload.market.model_copy(
        update={"question": "Arsenal v Chelsea (re-listed)?"}
    )
    again = again.model_copy(
        update={"payload": again.payload.model_copy(update={"market": new_info})}
    )
    fresh = make_lifecycle(
        11,
        ts=T0 + 6 * H + timedelta(seconds=1),
        to_state="discovered",
        reason="first_seen",
        accepting_orders=True,
        new_game_start_at=KICKOFF,
    )
    state, report = rehydrate((*first, again, fresh))
    track = state.tracks["m1"]
    assert report.orphans == 0
    assert track.closed_since is None
    assert track.state is LifecycleState.DISCOVERED
    assert track.info == new_info
    assert track.game_start_at == KICKOFF
    assert track.last_event_id == UUID(int=11)
    result = step(track, _obs(), now=T0 + 7 * H, cfg=CFG)
    reasons = [o.reason for o in result.outputs if isinstance(o, TransitionOut)]
    assert REOPENED not in reasons
