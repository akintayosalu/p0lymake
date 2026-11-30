"""S9: discovery event builder (plan docs/plans/phase1-discovery.md, step S9).

``build_events(outputs, *, track_before, obs, clock)`` is pure apart from the clock.
Inputs are built directly (``DiscoveredOut`` / ``TransitionOut``); no S8 code is used.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from polymake.contracts.clock import Clock
from polymake.discovery.emit import build_events
from polymake.discovery.model import (
    DiscoveredOut,
    MarketObservation,
    Track,
    TransitionOut,
)
from polymake.events import dump_event, parse_event
from polymake.events.base import EventBase
from polymake.events.market import (
    MarketDiscovered,
    MarketInfo,
    MarketLifecycleChanged,
    OutcomeToken,
)
from polymake.events.primitives import Component, LifecycleState, ResolutionKind, Sport
from tests.conftest import T0, FixedClock, StepClock

KICKOFF = T0 + timedelta(hours=24)
RAW = '{"id":"m1","question":"Arsenal vs Chelsea?"}'
U = UUID(int=0xABC)


def _info() -> MarketInfo:
    return MarketInfo(
        market_id="m1",
        condition_id="0xcond1",
        slug="epl-ars-che-2026-11-28",
        question="Arsenal vs Chelsea?",
        sport=Sport.SOCCER,
        outcomes=(
            OutcomeToken(token_id="tokA", outcome="Arsenal"),
            OutcomeToken(token_id="tokB", outcome="Chelsea"),
        ),
        game_start_at=KICKOFF,
        liquidity=None,
        event_slug="epl-ars-che",
        accepting_orders=True,
        league="epl",
    )


def _obs(raw: str = RAW) -> MarketObservation:
    return MarketObservation(
        info=_info(),
        active=True,
        closed=False,
        archived=False,
        outcome_prices=None,
        uma_resolution_status=None,
        kickoff_unparseable=False,
        raw=raw,
    )


def _track(last_event_id: UUID | None = None) -> Track:
    return Track(
        info=_info(),
        state=LifecycleState.WATCHING,
        game_start_at=KICKOFF,
        accepting_orders=True,
        closed_since=None,
        last_event_id=last_event_id,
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


def _first_seen_outputs() -> tuple[DiscoveredOut | TransitionOut, ...]:
    """The three outputs of S8 criterion 1."""
    return (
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


def _lifecycle(e: EventBase) -> MarketLifecycleChanged:
    assert isinstance(e, MarketLifecycleChanged)
    return e


def _build_first_seen(
    *, track_before: Track | None = None, clock: Clock | None = None
) -> tuple[EventBase, ...]:
    return build_events(
        _first_seen_outputs(),
        track_before=track_before,
        obs=_obs(),
        clock=clock if clock is not None else StepClock(T0),
    )


# --- criterion 1 ---------------------------------------------------------------------


def test_first_seen_outputs_give_discovered_then_two_lifecycle_events_with_stepped_ts() -> None:
    events = _build_first_seen()
    assert [type(e) for e in events] == [
        MarketDiscovered,
        MarketLifecycleChanged,
        MarketLifecycleChanged,
    ]
    assert [e.ts for e in events] == [
        T0,
        T0 + timedelta(microseconds=1),
        T0 + timedelta(microseconds=2),
    ]
    assert all(e.source is Component.DISCOVERY for e in events)


def test_ts_comes_from_the_injected_clock_and_is_utc_aware() -> None:
    other = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    events = _build_first_seen(clock=FixedClock(other))
    assert [e.ts for e in events] == [other, other, other]
    assert all(e.ts.utcoffset() == timedelta(0) for e in events)


def test_lifecycle_payload_carries_the_transition_fields() -> None:
    events = _build_first_seen()
    first, second = _lifecycle(events[1]), _lifecycle(events[2])
    assert first.payload.market_id == "m1"
    assert first.payload.condition_id == "0xcond1"
    assert first.payload.from_state is None
    assert first.payload.to_state is LifecycleState.DISCOVERED
    assert first.payload.reason == "first_seen"
    assert first.payload.accepting_orders is True
    assert first.payload.new_game_start_at == KICKOFF
    assert second.payload.from_state is LifecycleState.DISCOVERED
    assert second.payload.to_state is LifecycleState.WATCHING
    assert second.payload.reason == "time_window"


def test_resolution_fields_are_carried_into_the_payload() -> None:
    out = _tr(
        from_state=LifecycleState.IN_PLAY,
        to_state=LifecycleState.RESOLVED,
        reason="resolved",
        accepting_orders=False,
        resolution_kind=ResolutionKind.NORMAL,
        winning_token_id="tokA",
        winning_outcome="Arsenal",
    )
    (event,) = build_events((out,), track_before=_track(U), obs=_obs(), clock=StepClock(T0))
    payload = _lifecycle(event).payload
    assert payload.to_state is LifecycleState.RESOLVED
    assert payload.resolution_kind is ResolutionKind.NORMAL
    assert payload.winning_token_id == "tokA"
    assert payload.winning_outcome == "Arsenal"
    assert payload.accepting_orders is False


def test_no_outputs_give_no_events_and_do_not_read_the_clock() -> None:
    clock = StepClock(T0)
    assert build_events((), track_before=None, obs=_obs(), clock=clock) == ()
    assert clock.now() == T0


# --- criterion 2 ---------------------------------------------------------------------


def test_causation_chains_within_the_batch() -> None:
    e1, e2, e3 = _build_first_seen()
    assert e2.causation_id == e1.event_id
    assert e3.causation_id == e2.event_id


def test_first_event_causation_is_track_before_last_event_id() -> None:
    e1, e2, e3 = _build_first_seen(track_before=_track(U))
    assert e1.causation_id == U
    assert e2.causation_id == e1.event_id
    assert e3.causation_id == e2.event_id


def test_first_event_causation_is_none_without_a_previous_event() -> None:
    assert _build_first_seen(track_before=None)[0].causation_id is None
    assert _build_first_seen(track_before=_track(None))[0].causation_id is None


def test_correlation_id_is_not_set() -> None:
    assert all(e.correlation_id is None for e in _build_first_seen())


# --- criterion 3 ---------------------------------------------------------------------


def test_discovered_payload_raw_and_market() -> None:
    discovered = _build_first_seen()[0]
    assert isinstance(discovered, MarketDiscovered)
    assert discovered.payload.raw == _obs().raw
    assert discovered.payload.market == _info()


# --- criterion 4 ---------------------------------------------------------------------


def test_clock_driven_transition_has_raw_none() -> None:
    out = _tr(
        from_state=LifecycleState.ENTRY_WINDOW,
        to_state=LifecycleState.IN_PLAY,
        reason="kickoff_time",
        from_observation=False,
    )
    (event,) = build_events((out,), track_before=_track(U), obs=None, clock=StepClock(T0))
    assert _lifecycle(event).payload.raw is None


def test_clock_driven_transition_ignores_an_obs_when_not_from_observation() -> None:
    out = _tr(
        from_state=LifecycleState.ENTRY_WINDOW,
        to_state=LifecycleState.IN_PLAY,
        reason="kickoff_time",
        from_observation=False,
    )
    (event,) = build_events((out,), track_before=_track(U), obs=_obs(), clock=StepClock(T0))
    assert _lifecycle(event).payload.raw is None


def test_observation_driven_transition_has_raw_equal_to_obs_raw() -> None:
    events = _build_first_seen()
    assert _lifecycle(events[1]).payload.raw == RAW
    assert _lifecycle(events[2]).payload.raw == RAW


def test_mixed_batch_raw_follows_each_outputs_from_observation_flag() -> None:
    outs = (
        _tr(
            from_state=LifecycleState.WATCHING,
            to_state=LifecycleState.WATCHING,
            reason="suspended",
            accepting_orders=False,
            from_observation=True,
        ),
        _tr(
            from_state=LifecycleState.WATCHING,
            to_state=LifecycleState.ENTRY_WINDOW,
            reason="time_window",
            from_observation=False,
        ),
    )
    obs_event, clock_event = build_events(
        outs, track_before=_track(U), obs=_obs(), clock=StepClock(T0)
    )
    assert _lifecycle(obs_event).payload.raw == RAW
    assert _lifecycle(clock_event).payload.raw is None


# --- criterion 5 ---------------------------------------------------------------------


def test_every_built_event_round_trips_through_dump_and_parse() -> None:
    for e in _build_first_seen():
        assert parse_event(dump_event(e)) == e


def test_kickoff_unknown_transition_round_trips() -> None:
    out = _tr(
        from_state=LifecycleState.ENTRY_WINDOW,
        to_state=LifecycleState.WATCHING,
        reason="kickoff_unknown",
        previous_game_start_at=KICKOFF,
        new_game_start_at=None,
    )
    (event,) = build_events((out,), track_before=_track(U), obs=_obs(), clock=StepClock(T0))
    assert parse_event(dump_event(event)) == event


# --- criterion 6 ---------------------------------------------------------------------


def test_identical_inputs_give_distinct_event_ids() -> None:
    first = _build_first_seen()
    second = _build_first_seen()
    ids = [e.event_id for e in (*first, *second)]
    assert len(set(ids)) == 6
    assert first != second


# --- L1 to L7 enforcement (plan 2.2: S9 is where the rules run) ------------------------


def _build_one(out: TransitionOut) -> tuple[EventBase, ...]:
    return build_events((out,), track_before=_track(U), obs=_obs(), clock=StepClock(T0))


def test_l1_none_from_state_with_non_discovered_target_raises() -> None:
    with pytest.raises(ValueError, match="L1"):
        _build_one(_tr(from_state=None, to_state=LifecycleState.WATCHING))


def test_l2_from_resolved_raises() -> None:
    with pytest.raises(ValueError, match="L2"):
        _build_one(
            _tr(
                from_state=LifecycleState.RESOLVED,
                to_state=LifecycleState.WATCHING,
            )
        )


def test_l3_same_state_without_any_change_raises() -> None:
    with pytest.raises(ValueError, match="L3"):
        _build_one(
            _tr(
                from_state=LifecycleState.WATCHING,
                to_state=LifecycleState.WATCHING,
                accepting_orders=None,
            )
        )


def test_l5_resolved_without_resolution_kind_raises() -> None:
    with pytest.raises(ValueError, match="L5"):
        _build_one(
            _tr(
                from_state=LifecycleState.IN_PLAY,
                to_state=LifecycleState.RESOLVED,
                accepting_orders=False,
            )
        )


def test_l6_normal_resolution_without_winner_raises() -> None:
    with pytest.raises(ValueError, match="L6"):
        _build_one(
            _tr(
                from_state=LifecycleState.IN_PLAY,
                to_state=LifecycleState.RESOLVED,
                accepting_orders=False,
                resolution_kind=ResolutionKind.NORMAL,
            )
        )


def test_l7_resolved_with_accepting_orders_true_raises() -> None:
    with pytest.raises(ValueError, match="L7"):
        _build_one(
            _tr(
                from_state=LifecycleState.IN_PLAY,
                to_state=LifecycleState.RESOLVED,
                accepting_orders=True,
                resolution_kind=ResolutionKind.UNKNOWN,
            )
        )


def test_a_rule_breaking_output_in_a_batch_raises_rather_than_dropping_it() -> None:
    outs = (
        DiscoveredOut(info=_info(), raw=RAW),
        _tr(from_state=None, to_state=LifecycleState.WATCHING),
    )
    with pytest.raises(ValueError, match="L1"):
        build_events(outs, track_before=None, obs=_obs(), clock=StepClock(T0))


def test_observation_driven_transition_without_an_obs_raises() -> None:
    out = _tr(
        from_state=LifecycleState.WATCHING,
        to_state=LifecycleState.WATCHING,
        reason="suspended",
        accepting_orders=False,
        from_observation=True,
    )
    with pytest.raises(ValueError):
        build_events((out,), track_before=_track(U), obs=None, clock=StepClock(T0))
