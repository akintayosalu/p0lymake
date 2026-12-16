"""S5: trade events (plan section 2.3, O6, O9, O12); the legacy book events went in E2."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.events.marketdata import TradeObserved
from polymake.events.primitives import Side
from tests.conftest import T0


def _trade_payload(**kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xc",
        "price": "0.535",
        "size": "10",
        "side": Side.BUY,
        "origin": "clob_ws",
    }
    d.update(kw)
    return d


def _trade(**kw: Any) -> TradeObserved:
    return TradeObserved.model_validate(
        {"ts": T0, "source": "marketdata", "payload": _trade_payload(**kw)}
    )


# 12 to 14: trade


def test_trade_minimal() -> None:
    p = _trade().payload
    assert p.price == Decimal("0.535")
    assert p.size == Decimal("10")
    assert p.side is Side.BUY
    assert p.origin == "clob_ws"
    for name in (
        "source_ts",
        "trade_id",
        "maker_address",
        "taker_address",
        "tx_hash",
        "raw",
    ):
        assert getattr(p, name) is None


def test_trade_rejections() -> None:
    with pytest.raises(ValidationError):
        _trade(size="0")
    with pytest.raises(ValidationError):
        _trade(origin="other")
    with pytest.raises(ValidationError):
        _trade(price=0.5)


def test_trade_side_none_and_data_api_origin() -> None:
    assert _trade(side=None).payload.side is None
    assert _trade(origin="data_api").payload.origin == "data_api"


def test_trade_source_ts_utc_microseconds() -> None:
    p = _trade(source_ts="2026-11-27T11:59:59.250+00:00").payload
    assert p.source_ts == datetime(2026, 11, 27, 11, 59, 59, 250000, tzinfo=UTC)
    assert p.source_ts is not None
    assert p.source_ts.microsecond == 250000
    assert p.source_ts.utcoffset() is not None


def test_trade_source_ts_naive_rejected() -> None:
    with pytest.raises(ValidationError):
        _trade(source_ts="2026-11-27T11:59:59.250")


def test_trade_raw_verbatim() -> None:
    raw = '{"price": "0.535",  "x":1}'
    assert _trade(raw=raw).payload.raw == raw


# frozen


def test_payloads_frozen() -> None:
    p = _trade().payload
    with pytest.raises(ValidationError):
        p.size = Decimal("1")  # pyright: ignore[reportAttributeAccessIssue]


# fixed-width and strictness additions


@pytest.mark.parametrize("bad", [1795780800, 1795780800.5])
def test_source_ts_rejects_unix_timestamps(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _trade(source_ts=bad)


@pytest.mark.parametrize("flag", [True, False])
def test_bool_rejected_for_price_and_size_fields(flag: bool) -> None:
    with pytest.raises(ValidationError):
        _trade(price=flag)
    with pytest.raises(ValidationError):
        _trade(size=flag)


@pytest.mark.parametrize("zero", ["0", "-0", "-0.00", Decimal("-0")])
def test_positive_size_rejects_any_zero_including_negative_zero(zero: Any) -> None:
    with pytest.raises(ValidationError):
        _trade(size=zero)


@pytest.mark.parametrize("bad", ["1795780800", "1795780800123", "0.10", " 1795780800 "])
def test_trade_source_ts_rejects_numeric_string(bad: str) -> None:
    from polymake.events.marketdata import TradePayload

    base: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xc",
        "price": "0.5",
        "size": "10",
        "side": "BUY",
        "origin": "clob_ws",
    }
    with pytest.raises(ValidationError):
        TradePayload.model_validate({**base, "source_ts": bad})
    ok = TradePayload.model_validate({**base, "source_ts": "2026-11-29T12:00:00Z"})
    assert ok.source_ts == datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


# ---- S1 (market-data plan 2.2, MD6): book.tick_size_changed

TICK_RAW = (
    '{"event_type":"tick_size_change", "asset_id":"tokA","market":"0xcond1",'
    '"old_tick_size":"0.01","new_tick_size":"0.001","timestamp":"1795983603316"}'
)


def _tick_payload(**kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xcond1",
        "old_tick_size": "0.01",
        "new_tick_size": "0.001",
        "exchange_timestamp_ms": 1795983603316,
        "raw": TICK_RAW,
    }
    d.update(kw)
    return d


def _tick(**kw: Any) -> Any:
    from polymake.events.marketdata import TickSizeChanged

    return TickSizeChanged.model_validate(
        {"ts": T0, "source": "marketdata", "payload": _tick_payload(**kw)}
    )


def test_c8_tick_size_changed_builds_and_keeps_raw_verbatim() -> None:
    e = _tick()
    p = e.payload
    assert e.type == "book.tick_size_changed"
    assert e.schema_version == 1
    assert p.old_tick_size == Decimal("0.01")
    assert p.new_tick_size == Decimal("0.001")
    assert str(p.new_tick_size) == "0.001"
    assert p.exchange_timestamp_ms == 1795983603316
    assert p.raw == TICK_RAW  # note the odd space after the first comma: byte-for-byte


def test_c8_tick_size_changed_optionals_default_none() -> None:
    from polymake.events.marketdata import TickSizeChangedPayload

    p = TickSizeChangedPayload.model_validate(
        {
            "token_id": "tokA",
            "condition_id": "0xcond1",
            "old_tick_size": "0.01",
            "new_tick_size": "0.001",
        }
    )
    assert p.exchange_timestamp_ms is None
    assert p.raw is None


@pytest.mark.parametrize("field", ["old_tick_size", "new_tick_size"])
@pytest.mark.parametrize("bad", ["0", "-0", "0.00", "-0.01"])
def test_c8_tick_sizes_must_be_positive(field: str, bad: str) -> None:
    with pytest.raises(ValidationError):
        _tick(**{field: bad})


@pytest.mark.parametrize("field", ["old_tick_size", "new_tick_size"])
@pytest.mark.parametrize("bad", [0.01, 0.001, 1, True])
def test_c8_tick_sizes_reject_float_int_bool(field: str, bad: Any) -> None:
    with pytest.raises(ValidationError):
        _tick(**{field: bad})


@pytest.mark.parametrize("bad", ["1.5", "abc", ""])
def test_c8_tick_size_rejects_garbage_strings(bad: str) -> None:
    with pytest.raises(ValidationError):
        _tick(new_tick_size=bad)


def test_c8_tick_size_changed_requires_ids_and_sizes() -> None:
    for field in ("token_id", "condition_id", "old_tick_size", "new_tick_size"):
        p = _tick_payload()
        del p[field]
        from polymake.events.marketdata import TickSizeChanged

        with pytest.raises(ValidationError):
            TickSizeChanged.model_validate({"ts": T0, "source": "marketdata", "payload": p})


@pytest.mark.parametrize("bad", [-1, True, 5.0, "1795983603316"])
def test_c8_tick_exchange_timestamp_ms_is_strict_non_negative_int(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _tick(exchange_timestamp_ms=bad)


def test_c8_tick_exchange_timestamp_zero_ok() -> None:
    assert _tick(exchange_timestamp_ms=0).payload.exchange_timestamp_ms == 0


def test_c8_tick_size_changed_has_no_local_seq_or_book_fields() -> None:
    from polymake.events.marketdata import TickSizeChangedPayload

    for name in ("local_seq", "hash", "best_bid", "best_ask", "is_snapshot"):
        assert name not in TickSizeChangedPayload.model_fields
    with pytest.raises(ValidationError):
        _tick(local_seq=1)


def test_c8_tick_size_changed_frozen_forbids_extra() -> None:
    from polymake.events.marketdata import TickSizeChangedPayload

    assert TickSizeChangedPayload.model_config.get("extra") == "forbid"
    with pytest.raises(ValidationError):
        _tick().payload.raw = "x"  # pyright: ignore[reportAttributeAccessIssue]


def test_c8_tick_size_changed_naive_ts_rejected() -> None:
    from polymake.events.marketdata import TickSizeChanged

    with pytest.raises(ValidationError):
        TickSizeChanged.model_validate(
            {
                "ts": "2026-11-27T12:00:00",
                "source": "marketdata",
                "payload": _tick_payload(),
            }
        )


def test_c8_tick_size_changed_codec_round_trip_keeps_decimal_exponent() -> None:
    from polymake.events.registry import dump_event, parse_event

    e = _tick(old_tick_size="0.010")
    back = parse_event(dump_event(e))
    assert back == e
    assert str(back.payload.old_tick_size) == "0.010"  # type: ignore[attr-defined]
    assert '"old_tick_size":"0.010"' in dump_event(e)


def test_trade_str_values_validate() -> None:
    assert _trade().payload.price == Decimal("0.535")
    assert _trade().payload.size == Decimal("10")
