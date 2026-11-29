"""S4: MarketLifecycleChanged and rules L1 to L6 (plan section 2.3, O11)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.events.market import LifecyclePayload, MarketLifecycleChanged
from polymake.events.primitives import LifecycleState, ResolutionKind
from tests.conftest import T0

S = LifecycleState


def _p(**kw: Any) -> LifecyclePayload:
    data: dict[str, Any] = {"market_id": "m1", "condition_id": "0xc"}
    data.update(kw)
    return LifecyclePayload.model_validate(data)


def _bad(**kw: Any) -> None:
    with pytest.raises(ValidationError):
        _p(**kw)


def test_l1_first_event_discovered() -> None:
    p = _p(from_state=None, to_state=S.DISCOVERED)
    assert p.from_state is None


def test_l1_none_from_state_other_target_rejected() -> None:
    _bad(from_state=None, to_state=S.WATCHING)


def test_kickoff_transition_builds() -> None:
    p = _p(from_state=S.ENTRY_WINDOW, to_state=S.IN_PLAY, reason="kickoff")
    assert p.reason == "kickoff"


def test_non_adjacent_jump_builds() -> None:
    _p(from_state=S.WATCHING, to_state=S.IN_PLAY)


def test_l2_resolved_is_terminal() -> None:
    _bad(
        from_state=S.RESOLVED,
        to_state=S.RESOLVED,
        accepting_orders=False,
        resolution_kind=ResolutionKind.UNKNOWN,
    )


def test_l2_resolved_to_other_rejected() -> None:
    _bad(from_state=S.RESOLVED, to_state=S.IN_PLAY)


def test_l3_kickoff_change_builds() -> None:
    p = _p(
        from_state=S.WATCHING,
        to_state=S.WATCHING,
        previous_game_start_at=T0,
        new_game_start_at=T0 + timedelta(hours=2),
    )
    assert p.new_game_start_at == T0 + timedelta(hours=2)


def test_l3_same_start_no_other_change_rejected() -> None:
    _bad(
        from_state=S.WATCHING,
        to_state=S.WATCHING,
        previous_game_start_at=T0,
        new_game_start_at=T0,
        accepting_orders=None,
    )


def test_l3_same_state_nothing_rejected() -> None:
    _bad(from_state=S.WATCHING, to_state=S.WATCHING, accepting_orders=None)


def test_l3_suspension_builds() -> None:
    p = _p(from_state=S.ENTRY_WINDOW, to_state=S.ENTRY_WINDOW, accepting_orders=False)
    assert p.accepting_orders is False


def test_l3_same_state_with_accepting_true_builds() -> None:
    _p(from_state=S.ENTRY_WINDOW, to_state=S.ENTRY_WINDOW, accepting_orders=True)


def test_l4_first_known_start_builds() -> None:
    p = _p(
        from_state=S.WATCHING,
        to_state=S.WATCHING,
        previous_game_start_at=None,
        new_game_start_at=T0,
    )
    assert p.previous_game_start_at is None


def test_l4_previous_without_new_builds_as_kickoff_unknown() -> None:
    p = _p(
        from_state=S.WATCHING,
        to_state=S.WATCHING,
        previous_game_start_at=T0,
        new_game_start_at=None,
    )
    assert p.new_game_start_at is None


def test_l4_removed_state_change_with_unknown_kickoff_builds() -> None:
    p = _p(from_state=S.WATCHING, to_state=S.ENTRY_WINDOW, previous_game_start_at=T0)
    assert p.previous_game_start_at == T0
    assert p.new_game_start_at is None


def test_game_start_converted_to_utc() -> None:
    p = _p(
        from_state=S.WATCHING,
        to_state=S.WATCHING,
        previous_game_start_at=None,
        new_game_start_at="2026-11-27T21:00:00+01:00",
    )
    assert p.new_game_start_at is not None
    assert p.new_game_start_at.isoformat() == "2026-11-27T20:00:00+00:00"


def test_game_start_naive_rejected() -> None:
    _bad(
        from_state=S.WATCHING,
        to_state=S.WATCHING,
        new_game_start_at="2026-11-27T21:00:00",
    )


def test_l5_resolved_requires_kind() -> None:
    _bad(from_state=S.IN_PLAY, to_state=S.RESOLVED)


def test_l5_non_resolved_with_kind_rejected() -> None:
    _bad(from_state=S.ENTRY_WINDOW, to_state=S.IN_PLAY, resolution_kind=ResolutionKind.UNKNOWN)


def test_l6_normal_with_winner_builds() -> None:
    p = _p(
        from_state=S.IN_PLAY,
        to_state=S.RESOLVED,
        resolution_kind=ResolutionKind.NORMAL,
        winning_token_id="tokA",
        winning_outcome="Home",
    )
    assert p.winning_token_id == "tokA"


def test_l6_normal_without_winner_token_rejected() -> None:
    _bad(from_state=S.IN_PLAY, to_state=S.RESOLVED, resolution_kind=ResolutionKind.NORMAL)


def test_l6_normal_winner_token_without_outcome_name_builds() -> None:
    _p(
        from_state=S.IN_PLAY,
        to_state=S.RESOLVED,
        resolution_kind=ResolutionKind.NORMAL,
        winning_token_id="tokA",
    )


def test_l6_fifty_fifty_with_winner_rejected() -> None:
    _bad(
        from_state=S.IN_PLAY,
        to_state=S.RESOLVED,
        resolution_kind=ResolutionKind.FIFTY_FIFTY,
        winning_token_id="tokA",
    )


def test_l6_fifty_fifty_without_winner_builds() -> None:
    p = _p(from_state=S.IN_PLAY, to_state=S.RESOLVED, resolution_kind=ResolutionKind.FIFTY_FIFTY)
    assert p.winning_token_id is None


def test_l6_unknown_with_outcome_rejected() -> None:
    _bad(
        from_state=S.IN_PLAY,
        to_state=S.RESOLVED,
        resolution_kind=ResolutionKind.UNKNOWN,
        winning_outcome="Home",
    )


def test_l6_non_resolved_with_winner_rejected() -> None:
    _bad(from_state=S.ENTRY_WINDOW, to_state=S.IN_PLAY, winning_token_id="tokA")


def test_raw_optional_and_verbatim() -> None:
    raw = '{"closed":true,  "acceptingOrders":false}'
    assert _p(from_state=None, to_state=S.DISCOVERED).raw is None
    assert _p(from_state=None, to_state=S.DISCOVERED, raw=raw).raw == raw


def test_type_default_and_envelope() -> None:
    e = MarketLifecycleChanged.model_validate(
        {
            "ts": T0,
            "source": "discovery",
            "payload": {"market_id": "m1", "condition_id": "0xc", "to_state": "discovered"},
        }
    )
    assert e.type == "market.lifecycle_changed"
    assert e.payload.from_state is None
    assert e.payload.accepting_orders is None
    assert e.payload.resolution_kind is None


def test_rules_enforced_through_event_envelope() -> None:
    with pytest.raises(ValidationError):
        MarketLifecycleChanged.model_validate(
            {
                "ts": T0,
                "source": "discovery",
                "payload": {"market_id": "m1", "condition_id": "0xc", "to_state": "watching"},
            }
        )


# ---- Discovery plan S1 (OD8): L3 amended, L4 removed, L7 added ----


def test_s1_c4_watching_kickoff_now_unknown_builds() -> None:
    p = _p(
        from_state=S.WATCHING,
        to_state=S.WATCHING,
        previous_game_start_at=T0,
        new_game_start_at=None,
    )
    assert p.previous_game_start_at == T0
    assert p.new_game_start_at is None


def test_s1_c5_entry_window_demoted_to_watching_kickoff_unknown_builds() -> None:
    p = _p(
        from_state=S.ENTRY_WINDOW,
        to_state=S.WATCHING,
        previous_game_start_at=T0,
        new_game_start_at=None,
    )
    assert p.to_state is S.WATCHING


def test_s1_c6_same_state_both_starts_none_no_accepting_rejected() -> None:
    _bad(
        from_state=S.WATCHING,
        to_state=S.WATCHING,
        previous_game_start_at=None,
        new_game_start_at=None,
        accepting_orders=None,
    )


def test_s1_c7_same_state_same_start_no_accepting_rejected() -> None:
    _bad(
        from_state=S.WATCHING,
        to_state=S.WATCHING,
        previous_game_start_at=T0,
        new_game_start_at=T0,
        accepting_orders=None,
    )


def test_s1_l7_resolved_accepting_true_rejected() -> None:
    _bad(
        from_state=S.IN_PLAY,
        to_state=S.RESOLVED,
        resolution_kind=ResolutionKind.UNKNOWN,
        accepting_orders=True,
    )


@pytest.mark.parametrize("accepting", [False, None])
def test_s1_l7_resolved_accepting_false_or_none_builds(accepting: bool | None) -> None:
    p = _p(
        from_state=S.IN_PLAY,
        to_state=S.RESOLVED,
        resolution_kind=ResolutionKind.UNKNOWN,
        accepting_orders=accepting,
    )
    assert p.accepting_orders is accepting


def test_s1_l7_applies_to_normal_resolution_too() -> None:
    _bad(
        from_state=S.IN_PLAY,
        to_state=S.RESOLVED,
        resolution_kind=ResolutionKind.NORMAL,
        winning_token_id="tokA",
        accepting_orders=True,
    )


def test_s1_l7_not_applied_to_non_resolved_states() -> None:
    _p(from_state=S.ENTRY_WINDOW, to_state=S.IN_PLAY, accepting_orders=True)


def test_s1_c11_schema_version_is_one() -> None:
    e = MarketLifecycleChanged.model_validate(
        {
            "ts": T0,
            "source": "discovery",
            "payload": {"market_id": "m1", "condition_id": "0xc", "to_state": "discovered"},
        }
    )
    assert e.schema_version == 1
