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


# ---- Discovery plan S1 (OD8, OD9): new optional MarketInfo fields ----

_NEW_FIELDS = ("league", "game_id", "sports_market_type", "protocol_version", "neg_risk")


def test_s1_c1_new_fields_default_none() -> None:
    m = _build().payload.market
    for name in _NEW_FIELDS:
        assert getattr(m, name) is None, name


def test_s1_c1_factory_built_market_info_has_none_fields() -> None:
    from tests.conftest import make_discovered

    m = make_discovered().payload.market
    for name in _NEW_FIELDS:
        assert getattr(m, name) is None, name


def test_s1_c2_league_game_id_type_kept() -> None:
    m = _build(league="epl", game_id="90001", sports_market_type="moneyline").payload.market
    assert m.league == "epl"
    assert m.game_id == "90001"
    assert m.sports_market_type == "moneyline"


def test_s1_c3_protocol_version_kept_and_default_none() -> None:
    assert _build(protocol_version="v2").payload.market.protocol_version == "v2"
    assert _build().payload.market.protocol_version is None


def test_s1_new_fields_not_constrained_to_enum() -> None:
    m = _build(sports_market_type="some_new_v2_type", protocol_version="v9").payload.market
    assert m.sports_market_type == "some_new_v2_type"
    assert m.protocol_version == "v9"


def test_s1_new_fields_dumped_as_null() -> None:
    import json

    from polymake.events.registry import dump_event

    market = json.loads(dump_event(_build()))["payload"]["market"]
    for name in _NEW_FIELDS:
        assert name in market
        assert market[name] is None
    assert list(market) == sorted(market)


def test_s1_c11_schema_version_is_one() -> None:
    assert _build().schema_version == 1


# ---- book-storage plan E1 (BS24, criterion 7): MarketInfo.neg_risk ----


def test_e1_neg_risk_defaults_to_none() -> None:
    assert _build().payload.market.neg_risk is None


@pytest.mark.parametrize("value", [True, False, None])
def test_e1_neg_risk_kept(value: bool | None) -> None:
    assert _build(neg_risk=value).payload.market.neg_risk is value


def test_e1_neg_risk_rejects_non_bool_text() -> None:
    with pytest.raises(ValidationError):
        _build(neg_risk="maybe")


def test_e1_factory_neg_risk() -> None:
    from tests.conftest import make_discovered

    assert make_discovered().payload.market.neg_risk is None
    assert make_discovered(neg_risk=True).payload.market.neg_risk is True
    assert make_discovered(neg_risk=False).payload.market.neg_risk is False


def test_e1_neg_risk_dumped_between_market_id_and_outcomes() -> None:
    import json

    from polymake.events.registry import dump_event

    text = dump_event(_build(neg_risk=False))
    market = json.loads(text)["payload"]["market"]
    assert market["neg_risk"] is False
    assert list(market) == sorted(market)
    assert '"neg_risk":false' in text


def test_e1_updated_golden_round_trips_with_neg_risk() -> None:
    from pathlib import Path

    from polymake.events.registry import dump_event, parse_event

    path = Path(__file__).resolve().parent.parent / "fixtures" / "events" / "golden"
    text = (path / "market.discovered.json").read_text().rstrip("\n")
    e = parse_event(text)
    assert isinstance(e, MarketDiscovered)
    assert e.payload.market.neg_risk is True
    assert dump_event(e) == text


def test_pre_e1_body_without_neg_risk_key_parses_to_none() -> None:
    import json

    from polymake.events.registry import dump_event, parse_event

    data = json.loads(dump_event(_build()))
    del data["payload"]["market"]["neg_risk"]
    e = parse_event(json.dumps(data))
    assert isinstance(e, MarketDiscovered)
    assert e.payload.market.neg_risk is None
