"""S3: MarketDiscovered (plan section 2.3, O6)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.events.market import MarketDiscovered
from tests.conftest import T0

RAW = '{"id":"123","gameStartTime":"2026-11-27 20:00:00+00"}'


def _data(**market_overrides: Any) -> dict[str, Any]:
    market: dict[str, Any] = {
        "market_id": "m1",
        "condition_id": "0xcond1",
        "slug": "s",
        "question": "Arsenal vs Chelsea?",
        "sport": "soccer",
        "outcomes": [
            {"token_id": "tokA", "outcome": "Arsenal"},
            {"token_id": "tokB", "outcome": "Chelsea"},
        ],
        "game_start_at": T0,
        "liquidity": Decimal("1500.25"),
        "event_slug": "e",
        "accepting_orders": False,
    }
    market.update(market_overrides)
    return {"ts": T0, "source": "discovery", "payload": {"market": market}}


def _build(**market_overrides: Any) -> MarketDiscovered:
    return MarketDiscovered.model_validate(_data(**market_overrides))


def test_valid_event_builds() -> None:
    e = _build()
    m = e.payload.market
    assert m.outcomes[1].token_id == "tokB"
    assert m.sport.value == "soccer"
    assert m.game_start_at == T0
    assert m.liquidity == Decimal("1500.25")
    assert m.accepting_orders is False


def test_outcomes_tuple() -> None:
    assert isinstance(_build().payload.market.outcomes, tuple)


def test_empty_outcomes_rejected() -> None:
    with pytest.raises(ValidationError):
        _build(outcomes=[])


def test_optionals_accepted() -> None:
    m = _build(game_start_at=None, liquidity=None, accepting_orders=None).payload.market
    assert m.game_start_at is None
    assert m.liquidity is None
    assert m.accepting_orders is None


def test_negative_liquidity_rejected() -> None:
    with pytest.raises(ValidationError):
        _build(liquidity=Decimal("-1"))


def test_raw_kept_byte_for_byte() -> None:
    data = _data()
    data["payload"]["raw"] = RAW
    e = MarketDiscovered.model_validate(data)
    assert e.payload.raw == RAW


def test_raw_defaults_none() -> None:
    assert _build().payload.raw is None


def test_type_default() -> None:
    assert _build().type == "market.discovered"


def test_payload_is_frozen_and_forbids_extra() -> None:
    data = _data()
    data["payload"]["bogus"] = 1
    with pytest.raises(ValidationError):
        MarketDiscovered.model_validate(data)
    e = _build()
    with pytest.raises(ValidationError):
        e.payload.raw = "x"  # type: ignore[misc]  # pyright: ignore[reportAttributeAccessIssue]


def test_liquidity_str_validates_and_float_rejected() -> None:
    assert _build(liquidity="1500.25").payload.market.liquidity == Decimal("1500.25")
    with pytest.raises(ValidationError):
        _build(liquidity=1500.25)
    with pytest.raises(ValidationError):
        _build(liquidity=True)


@pytest.mark.parametrize("bad", [1795780800, 1795780800.5])
def test_game_start_at_rejects_unix_timestamps(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _build(game_start_at=bad)


def test_game_start_at_accepts_iso_str() -> None:
    assert _build(game_start_at="2026-11-27T12:00:00+00:00").payload.market.game_start_at == T0
