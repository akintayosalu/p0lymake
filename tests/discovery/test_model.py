"""D0: discovery domain values (plan docs/plans/phase1-discovery.md section 2.2)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, get_args, get_type_hints
from uuid import UUID

import pytest
from pydantic import BaseModel, ValidationError

from polymake.discovery.model import (
    DiscoveredOut,
    DiscoveryState,
    Final,
    LeagueRef,
    MarketObservation,
    NotClosed,
    Pending,
    Rejected,
    Track,
    TransitionOut,
)
from polymake.events.market import LifecyclePayload, MarketInfo, OutcomeToken
from polymake.events.primitives import LifecycleState, ResolutionKind, Sport

T0 = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
NAIVE = datetime(2026, 12, 1, 18, 0)  # noqa: DTZ001
REASONS = {
    "not_game_market",
    "market_type_excluded",
    "outcome_token_mismatch",
    "missing_field",
    "unparseable",
}


def _info() -> MarketInfo:
    return MarketInfo(
        market_id="m1",
        condition_id="0xc",
        slug=None,
        question="Q?",
        sport=Sport.NBA,
        outcomes=(OutcomeToken(token_id="t1", outcome="Yes"),),
        game_start_at=T0,
        liquidity=None,
        event_slug=None,
        accepting_orders=True,
    )


def _obs(**kw: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "info": _info(),
        "active": True,
        "closed": False,
        "archived": False,
        "outcome_prices": (Decimal("0.4"), Decimal("0.6")),
        "uma_resolution_status": None,
        "kickoff_unparseable": False,
        "raw": "{}",
    }
    data.update(kw)
    return data


def _track(**kw: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "info": _info(),
        "state": LifecycleState.WATCHING,
        "game_start_at": T0,
        "accepting_orders": True,
        "closed_since": None,
        "last_event_id": UUID(int=1),
    }
    data.update(kw)
    return data


def test_league_ref_builds() -> None:
    ref = LeagueRef(code="epl", sport=Sport.SOCCER, tag_id=82)
    assert (ref.code, ref.sport, ref.tag_id) == ("epl", Sport.SOCCER, 82)


def test_observation_builds() -> None:
    obs = MarketObservation(**_obs())
    assert obs.outcome_prices == (Decimal("0.4"), Decimal("0.6"))
    assert obs.active is True


def test_observation_optional_fields_accept_none() -> None:
    obs = MarketObservation(**_obs(active=None, outcome_prices=None))
    assert obs.active is None
    assert obs.outcome_prices is None


def test_observation_rejects_float_prices() -> None:
    with pytest.raises(ValidationError):
        MarketObservation.model_validate(_obs(outcome_prices=(0.4, 0.6)))


def test_observation_accepts_numeric_string_prices() -> None:
    obs = MarketObservation.model_validate(_obs(outcome_prices=("0.4", "0.6")))
    assert obs.outcome_prices == (Decimal("0.4"), Decimal("0.6"))


@pytest.mark.parametrize("reason", sorted(REASONS))
def test_rejected_accepts_each_reason(reason: str) -> None:
    assert Rejected.model_validate({"market_id": None, "reason": reason}).reason == reason


def test_rejected_reason_set_is_exact() -> None:
    hint = get_type_hints(Rejected)["reason"]
    assert set(get_args(hint)) == REASONS


def test_rejected_unknown_reason_raises() -> None:
    with pytest.raises(ValidationError):
        Rejected.model_validate({"market_id": "m1", "reason": "other"})


def test_final_pending_not_closed() -> None:
    final = Final(kind=ResolutionKind.NORMAL, winning_token_id="t1", winning_outcome="Yes")
    assert final.kind is ResolutionKind.NORMAL
    assert final.winning_token_id == "t1"
    assert Final(kind=ResolutionKind.UNKNOWN, winning_token_id=None, winning_outcome=None)
    assert Pending() == Pending()
    assert NotClosed() == NotClosed()
    assert Pending() != NotClosed()


def test_track_builds() -> None:
    t = Track(**_track())
    assert t.state is LifecycleState.WATCHING
    assert t.closed_since is None


def test_track_rejects_naive_datetime() -> None:
    with pytest.raises(ValidationError):
        Track.model_validate(_track(game_start_at=NAIVE))
    with pytest.raises(ValidationError):
        Track.model_validate(_track(closed_since=NAIVE))


def test_track_normalises_to_utc() -> None:
    t = Track.model_validate(_track(game_start_at="2026-12-01T13:00:00-05:00"))
    assert t.game_start_at == T0
    assert t.game_start_at is not None
    assert t.game_start_at.utcoffset() == UTC.utcoffset(None)


def test_discovery_state_maps_market_id_to_track() -> None:
    track = Track(**_track())
    state = DiscoveryState(tracks={"m1": track})
    assert state.tracks["m1"] == track


def test_discovered_out() -> None:
    out = DiscoveredOut(info=_info(), raw="{}")
    assert out.info.market_id == "m1"
    assert out.raw == "{}"


def test_transition_out_builds() -> None:
    out = TransitionOut(
        market_id="m1",
        condition_id="0xc",
        from_state=LifecycleState.WATCHING,
        to_state=LifecycleState.ENTRY_WINDOW,
        reason="time_window",
        from_observation=False,
    )
    assert out.from_observation is False
    assert out.accepting_orders is None


def test_transition_out_fields_are_lifecycle_payload_minus_raw_plus_flag() -> None:
    assert set(TransitionOut.model_fields) == (set(LifecyclePayload.model_fields) - {"raw"}) | {
        "from_observation"
    }


def test_transition_out_requires_from_observation() -> None:
    with pytest.raises(ValidationError):
        TransitionOut.model_validate(
            {"market_id": "m1", "condition_id": "0xc", "to_state": LifecycleState.WATCHING}
        )


def test_transition_out_rejects_naive_datetime() -> None:
    with pytest.raises(ValidationError):
        TransitionOut.model_validate(
            {
                "market_id": "m1",
                "condition_id": "0xc",
                "to_state": LifecycleState.WATCHING,
                "from_state": LifecycleState.WATCHING,
                "new_game_start_at": NAIVE,
                "from_observation": True,
            }
        )


_MODELS: list[tuple[type[BaseModel], dict[str, Any]]] = [
    (LeagueRef, {"code": "epl", "sport": Sport.SOCCER, "tag_id": 1}),
    (MarketObservation, _obs()),
    (Rejected, {"market_id": None, "reason": "unparseable"}),
    (
        Final,
        {"kind": ResolutionKind.UNKNOWN, "winning_token_id": None, "winning_outcome": None},
    ),
    (Pending, {}),
    (NotClosed, {}),
    (Track, _track()),
    (DiscoveryState, {"tracks": {}}),
    (DiscoveredOut, {"info": _info(), "raw": "{}"}),
    (
        TransitionOut,
        {
            "market_id": "m1",
            "condition_id": "0xc",
            "to_state": LifecycleState.WATCHING,
            "from_observation": True,
        },
    ),
]


@pytest.mark.parametrize(("cls", "data"), _MODELS, ids=[c.__name__ for c, _ in _MODELS])
def test_frozen_and_extra_forbidden(cls: type[BaseModel], data: dict[str, Any]) -> None:
    obj = cls.model_validate(data)
    field = next(iter(cls.model_fields), None)
    if field is not None:
        with pytest.raises(ValidationError):
            setattr(obj, field, getattr(obj, field))
    with pytest.raises(ValidationError):
        cls.model_validate({**data, "surprise": 1})
