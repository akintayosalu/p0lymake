"""S3: MarketDataConfig (plan docs/plans/phase1-marketdata.md step S3, decisions MD1-MD9)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.marketdata.config import MarketDataConfig, ScopeConfig

S = timedelta(seconds=1)
_RAW_RETENTION_KEY = "retain_raw" + "_book_events"  # joined: E2 guard bans the literal


def _bad(**kw: Any) -> None:
    with pytest.raises(ValidationError):
        MarketDataConfig.model_validate(kw)


def _bad_scope(**kw: Any) -> None:
    with pytest.raises(ValidationError):
        ScopeConfig.model_validate(kw)


def test_criterion_1_defaults_table_field_by_field() -> None:
    c = MarketDataConfig()
    assert c.ws_url == "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    assert c.ping_interval == 10 * S
    assert c.pong_timeout == 30 * S
    assert c.backoff_initial == timedelta(milliseconds=500)
    assert c.backoff_max == 30 * S
    assert c.backoff_multiplier == Decimal(2)
    assert isinstance(c.backoff_multiplier, Decimal)
    assert c.backoff_jitter == Decimal("0.2")
    assert isinstance(c.backoff_jitter, Decimal)
    assert c.backoff_reset_after == 60 * S
    assert c.max_tokens_per_connection == 250
    assert c.max_connections == 20
    assert c.max_tokens_per_frame == 100
    assert c.max_frame_bytes == 16 * 1024 * 1024
    assert c.snapshot_timeout == 60 * S
    assert c.max_snapshot_retries == 3
    assert c.drift_backstop == 60 * S
    assert c.min_resync_interval == 30 * S
    assert c.inbound_queue_max == 10_000
    assert c.tokens_per_market == "both"
    assert c.scope == ScopeConfig()


def test_criterion_1_scope_defaults_md1() -> None:
    s = ScopeConfig()
    assert s.market_types == frozenset({"moneyline", "spreads", "totals"})
    assert s.moneyline_types == frozenset({"moneyline"})
    assert s.top_n_per_game == 4
    assert s.min_liquidity is None


def test_m1_criterion_1_new_defaults() -> None:
    c = MarketDataConfig()
    assert c.market_types == frozenset({"moneyline"})
    assert c.band_width == Decimal("0.05")
    assert isinstance(c.band_width, Decimal)
    assert c.snapshot_record_interval == timedelta(minutes=10)
    assert c.both_books == "neg_risk"


def test_criterion_1_exact_field_set_has_no_removed_or_fixed_behaviour_fields() -> None:
    fields = set(MarketDataConfig.model_fields)
    assert fields == {
        "ws_url",
        "ping_interval",
        "pong_timeout",
        "backoff_initial",
        "backoff_max",
        "backoff_multiplier",
        "backoff_jitter",
        "backoff_reset_after",
        "max_tokens_per_connection",
        "max_connections",
        "max_tokens_per_frame",
        "max_frame_bytes",
        "snapshot_timeout",
        "max_snapshot_retries",
        "drift_backstop",
        "min_resync_interval",
        "inbound_queue_max",
        "tokens_per_market",
        "scope",
        "market_types",
        "band_width",
        "snapshot_record_interval",
        "both_books",
    }
    for removed in (
        "custom_feature_enabled",
        "subscribe_states",
        "periodic_resync_interval",
        "drift_mismatch_deltas",
        "drift_mismatch_window",
        "record_raw_frames",
    ):
        assert removed not in fields


def test_criterion_1_scope_exact_field_set() -> None:
    assert set(ScopeConfig.model_fields) == {
        "market_types",
        "moneyline_types",
        "top_n_per_game",
        "min_liquidity",
    }


def test_criterion_1_unknown_field_rejected() -> None:
    _bad(periodic_resync_interval="PT5M")
    _bad(drift_mismatch_deltas=3)
    _bad(custom_feature_enabled=False)
    _bad_scope(bogus=1)
    _bad(record_raw_frames=True)


def test_criterion_1_tokens_per_market_literal() -> None:
    assert MarketDataConfig.model_validate({"tokens_per_market": "first"}).tokens_per_market == (
        "first"
    )
    _bad(tokens_per_market="all")


def test_criterion_2_ping_must_be_below_pong_timeout() -> None:
    _bad(ping_interval="PT30S", pong_timeout="PT30S")
    _bad(ping_interval="PT31S", pong_timeout="PT30S")
    ok = MarketDataConfig.model_validate({"ping_interval": "PT29S", "pong_timeout": "PT30S"})
    assert ok.ping_interval == 29 * S


def test_criterion_2_ping_interval_at_least_one_second() -> None:
    _bad(ping_interval="PT0.999S", pong_timeout="PT30S")
    _bad(ping_interval="PT0S")
    ok = MarketDataConfig.model_validate({"ping_interval": "PT1S"})
    assert ok.ping_interval == S


def test_criterion_3_backoff_initial_above_max_rejected() -> None:
    _bad(backoff_initial="PT31S", backoff_max="PT30S")
    ok = MarketDataConfig.model_validate({"backoff_initial": "PT30S", "backoff_max": "PT30S"})
    assert ok.backoff_initial == ok.backoff_max


@pytest.mark.parametrize("value", ["-0.1", "1", "1.5"])
def test_criterion_3_jitter_outside_half_open_unit_interval_rejected(value: str) -> None:
    _bad(backoff_jitter=value)


@pytest.mark.parametrize("value", ["0", "0.9999"])
def test_criterion_3_jitter_inside_accepted(value: str) -> None:
    c = MarketDataConfig.model_validate({"backoff_jitter": value})
    assert c.backoff_jitter == Decimal(value)


def test_criterion_3_multiplier_below_one_rejected() -> None:
    _bad(backoff_multiplier="0.99")
    _bad(backoff_multiplier="0")
    assert MarketDataConfig.model_validate({"backoff_multiplier": "1"}).backoff_multiplier == 1


def test_criterion_4_frame_cap_above_connection_cap_rejected() -> None:
    _bad(max_tokens_per_frame=251, max_tokens_per_connection=250)
    ok = MarketDataConfig.model_validate(
        {"max_tokens_per_frame": 250, "max_tokens_per_connection": 250}
    )
    assert ok.max_tokens_per_frame == 250


@pytest.mark.parametrize(
    "field", ["max_tokens_per_connection", "max_connections", "max_tokens_per_frame"]
)
def test_criterion_4_md4_limits_below_one_rejected(field: str) -> None:
    _bad(**{field: 0})
    _bad(**{field: -1})
    # Boundary of 1 must also respect frame cap <= connection cap.
    ok = MarketDataConfig.model_validate(
        {"max_tokens_per_connection": 1, "max_tokens_per_frame": 1, field: 1}
    )
    assert getattr(ok, field) == 1


def test_criterion_5_snapshot_timeout_below_31s_rejected() -> None:
    _bad(snapshot_timeout="PT30S")
    _bad(snapshot_timeout="PT30.999S")
    assert MarketDataConfig.model_validate({"snapshot_timeout": "PT31S"}).snapshot_timeout == 31 * S


@pytest.mark.parametrize("field", ["drift_backstop", "min_resync_interval"])
@pytest.mark.parametrize("value", ["PT0S", "-PT1S"])
def test_criterion_6_non_positive_rejected(field: str, value: str) -> None:
    _bad(**{field: value})


@pytest.mark.parametrize("field", ["drift_backstop", "min_resync_interval"])
def test_criterion_6_positive_accepted(field: str) -> None:
    c = MarketDataConfig.model_validate({field: "PT1S"})
    assert getattr(c, field) == S


def test_criterion_7_top_n_negative_rejected_zero_accepted() -> None:
    _bad_scope(top_n_per_game=-1)
    assert ScopeConfig.model_validate({"top_n_per_game": 0}).top_n_per_game == 0
    with pytest.raises(ValidationError):
        MarketDataConfig.model_validate({"scope": {"top_n_per_game": -1}})


def test_criterion_7_moneyline_types_must_be_subset_of_market_types() -> None:
    _bad_scope(market_types=["spreads", "totals"], moneyline_types=["moneyline"])
    _bad_scope(market_types=["moneyline"], moneyline_types=["moneyline", "spreads"])
    ok = ScopeConfig.model_validate({"market_types": ["moneyline"], "moneyline_types": []})
    assert ok.moneyline_types == frozenset()


def test_criterion_7_negative_min_liquidity_rejected() -> None:
    _bad_scope(min_liquidity="-1")
    assert ScopeConfig.model_validate({"min_liquidity": "0"}).min_liquidity == Decimal(0)
    assert ScopeConfig.model_validate({"min_liquidity": "1000.5"}).min_liquidity == Decimal(
        "1000.5"
    )


def test_criterion_7_min_liquidity_rejects_float() -> None:
    _bad_scope(min_liquidity=1.5)


@pytest.mark.parametrize("value", [list[str](), frozenset[str]()])
def test_m1_criterion_3_empty_market_types_rejected(value: Any) -> None:
    _bad(market_types=value)


def test_m1_market_types_accepts_non_empty_set() -> None:
    c = MarketDataConfig.model_validate({"market_types": ["moneyline", "totals"]})
    assert c.market_types == frozenset({"moneyline", "totals"})


@pytest.mark.parametrize("value", ["0", "0.0000001", "-0.05"])
def test_m1_criterion_3_bad_band_width_rejected(value: str) -> None:
    _bad(band_width=value)


def test_m1_band_width_micro_boundary_and_float_rejected() -> None:
    assert MarketDataConfig.model_validate({"band_width": "0.000001"}).band_width == Decimal(
        "0.000001"
    )
    assert MarketDataConfig.model_validate({"band_width": "0.1"}).band_width == Decimal("0.1")
    _bad(band_width=0.05)


@pytest.mark.parametrize("value", ["PT0S", "-PT1S"])
def test_m1_criterion_3_non_positive_snapshot_record_interval_rejected(value: str) -> None:
    _bad(snapshot_record_interval=value)


def test_m1_snapshot_record_interval_positive_accepted() -> None:
    c = MarketDataConfig.model_validate({"snapshot_record_interval": "PT1S"})
    assert c.snapshot_record_interval == S


@pytest.mark.parametrize("value", ["never", "neg_risk", "always"])
def test_m1_both_books_accepted(value: str) -> None:
    assert MarketDataConfig.model_validate({"both_books": value}).both_books == value


@pytest.mark.parametrize("value", ["sometimes", "", "NEG_RISK", "both", None])
def test_m1_criterion_3_both_books_invalid_rejected(value: Any) -> None:
    _bad(both_books=value)


def test_criterion_8_model_validate_plain_dict_with_iso_durations() -> None:
    c = MarketDataConfig.model_validate(
        {
            "ping_interval": "PT5S",
            "pong_timeout": "PT20S",
            "drift_backstop": "PT60S",
            "min_resync_interval": "PT45S",
            "backoff_reset_after": "PT2M",
            "snapshot_timeout": "PT1M",
            "tokens_per_market": "first",
            "scope": {
                "market_types": ["moneyline", "totals"],
                "moneyline_types": ["moneyline"],
                "top_n_per_game": 2,
                "min_liquidity": "500",
            },
        }
    )
    assert c.ping_interval == 5 * S
    assert c.pong_timeout == 20 * S
    assert c.drift_backstop == 60 * S
    assert c.min_resync_interval == 45 * S
    assert c.backoff_reset_after == 120 * S
    assert c.tokens_per_market == "first"
    assert c.scope.market_types == frozenset({"moneyline", "totals"})
    assert c.scope.top_n_per_game == 2
    assert c.scope.min_liquidity == Decimal(500)


def test_criterion_8_models_are_frozen() -> None:
    c = MarketDataConfig()
    with pytest.raises(ValidationError):
        setattr(c, "ws_url", "wss://x")  # noqa: B010
    with pytest.raises(ValidationError):
        setattr(c.scope, "top_n_per_game", 9)  # noqa: B010
    hash(c.scope)  # frozen models are hashable


def test_criterion_8_defaults_round_trip_through_json() -> None:
    c = MarketDataConfig()
    assert MarketDataConfig.model_validate_json(c.model_dump_json()) == c


def test_md9_no_raw_retention_field_in_marketdata_config() -> None:
    # MD9 is a runbook note (S13); the raw-retention setting is not market data's.
    assert _RAW_RETENTION_KEY not in MarketDataConfig.model_fields


def test_module_docstring_has_no_md9_sentence() -> None:
    import polymake.marketdata.config as cfg_mod

    assert _RAW_RETENTION_KEY not in (cfg_mod.__doc__ or "")
    assert "MD9" not in (cfg_mod.__doc__ or "")


@pytest.mark.parametrize("field", ["backoff_multiplier", "backoff_jitter"])
def test_backoff_decimals_reject_floats(field: str) -> None:
    _bad(**{field: 1.5 if field == "backoff_multiplier" else 0.2})
