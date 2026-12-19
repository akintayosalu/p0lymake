"""S3: MarketDataConfig (plan docs/plans/phase1-marketdata.md step S3, decisions MD1-MD9)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.marketdata.config import MarketDataConfig

S = timedelta(seconds=1)


def _bad(**kw: Any) -> None:
    with pytest.raises(ValidationError):
        MarketDataConfig.model_validate(kw)


def test_criterion_1_defaults_table_field_by_field() -> None:
    c = MarketDataConfig()
    assert c.ping_interval == 10 * S
    assert c.pong_timeout == 30 * S
    assert c.backoff_initial == timedelta(milliseconds=500)
    assert c.backoff_max == 30 * S
    assert c.max_tokens_per_connection == 250
    assert c.max_connections == 20
    assert c.max_tokens_per_frame == 100
    assert c.max_frame_bytes == 16 * 1024 * 1024
    assert c.snapshot_timeout == 60 * S
    assert c.max_snapshot_retries == 3
    assert c.inbound_queue_max == 10_000


def test_m1_criterion_1_new_defaults() -> None:
    c = MarketDataConfig()
    assert c.market_types == frozenset({"moneyline"})
    assert c.band_width == Decimal("0.05")
    assert isinstance(c.band_width, Decimal)
    assert c.snapshot_record_interval == timedelta(minutes=10)
    assert c.both_books == "neg_risk"


def test_criterion_1_unknown_field_rejected() -> None:
    for knob in ("ws_url", "backoff_multiplier", "backoff_jitter", "backoff_reset_after"):
        _bad(**{knob: "1"})  # fixed constants since TR18
    _bad(periodic_resync_interval="PT5M")
    _bad(drift_mismatch_deltas=3)
    _bad(**{"drift_" + "backstop": "PT60S"})
    _bad(**{"min_resync_" + "interval": "PT30S"})
    _bad(custom_feature_enabled=False)
    _bad(**{"record_raw_" + "frames": True})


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
            "snapshot_timeout": "PT1M",
        }
    )
    assert c.ping_interval == 5 * S
    assert c.pong_timeout == 20 * S


def test_criterion_8_defaults_round_trip_through_json() -> None:
    c = MarketDataConfig()
    assert MarketDataConfig.model_validate_json(c.model_dump_json()) == c
