"""S1: events primitives (plan section 2.1, O8, O9, O11)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from polymake.events.primitives import (
    Component,
    ExactDecimal,
    LifecycleState,
    Price,
    ResolutionKind,
    Side,
    Size,
    Sport,
    UtcDatetime,
    utc_now,
)


class _D(BaseModel):
    d: UtcDatetime


class _P(BaseModel):
    p: Price


class _S(BaseModel):
    s: Size


def test_utc_datetime_unchanged() -> None:
    dt = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    m = _D(d=dt)
    assert m.d == dt
    assert m.d.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-27T14:00:00+02:00",
        datetime(2026, 11, 27, 14, 0, tzinfo=timezone(timedelta(hours=2))),
    ],
)
def test_utc_datetime_converts_non_utc(value: Any) -> None:
    m = _D.model_validate({"d": value})
    assert m.d == datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    assert m.d.utcoffset() == timedelta(0)
    assert m.d.isoformat() == "2026-11-27T12:00:00+00:00"


@pytest.mark.parametrize(
    "value",
    [datetime(2026, 11, 27, 12, 0), "2026-11-27T12:00:00"],  # noqa: DTZ001
)
def test_utc_datetime_rejects_naive(value: Any) -> None:
    with pytest.raises(ValidationError):
        _D.model_validate({"d": value})


def test_utc_datetime_microseconds_roundtrip_json() -> None:
    dt = datetime(2026, 11, 27, 12, 0, 0, 123456, tzinfo=UTC)
    js = _D(d=dt).model_dump_json()
    assert "2026-11-27T12:00:00.123456" in js
    assert _D.model_validate_json(js).d == dt


@pytest.mark.parametrize("value", [Decimal("0"), Decimal("1"), "0.535"])
def test_price_accepts(value: Any) -> None:
    assert _P.model_validate({"p": value}).p == Decimal(str(value))


def test_price_string_stays_exact() -> None:
    p = _P.model_validate({"p": "0.535"}).p
    assert isinstance(p, Decimal)
    assert p == Decimal("0.535")
    assert str(p) == "0.535"


@pytest.mark.parametrize("value", [Decimal("-0.01"), Decimal("1.0001"), "NaN", "Infinity", 0.5, 1])
def test_price_rejects(value: Any) -> None:
    with pytest.raises(ValidationError):
        _P.model_validate({"p": value})


def test_price_rejects_json_number() -> None:
    with pytest.raises(ValidationError):
        _P.model_validate_json('{"p":0.5}')


def test_price_accepts_json_string() -> None:
    assert _P.model_validate_json('{"p":"0.5"}').p == Decimal("0.5")


@pytest.mark.parametrize("value", ["0", "12345.678901"])
def test_size_accepts(value: str) -> None:
    assert _S.model_validate({"s": value}).s == Decimal(value)


@pytest.mark.parametrize("value", ["-1", "NaN", "Infinity", 1.0, 5])
def test_size_rejects(value: Any) -> None:
    with pytest.raises(ValidationError):
        _S.model_validate({"s": value})


def test_decimal_dumps_as_json_string_preserving_zeros() -> None:
    assert _P(p=Decimal("0.50")).model_dump_json() == '{"p":"0.50"}'
    assert _S(s=Decimal("12.500")).model_dump_json() == '{"s":"12.500"}'


def test_utc_now_is_aware_utc() -> None:
    now = utc_now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_enums_resolve_and_reject_unknown() -> None:
    assert Side("BUY") is Side.BUY
    assert Sport("nba") is Sport.NBA
    assert LifecycleState("entry_window") is LifecycleState.ENTRY_WINDOW
    assert ResolutionKind("fifty_fifty") is ResolutionKind.FIFTY_FIFTY
    for enum_cls in (Side, Sport, LifecycleState, ResolutionKind):
        with pytest.raises(ValueError):
            enum_cls("nope")


def test_side_and_sport_members() -> None:
    assert {m.name for m in Side} == {"BUY", "SELL"}
    assert {m.name for m in Sport} == {"SOCCER", "NBA", "NFL", "OTHER"}


def test_lifecycle_state_members_in_order() -> None:
    assert [m.value for m in LifecycleState] == [
        "discovered",
        "watching",
        "entry_window",
        "in_play",
        "resolved",
    ]
    names = {m.name.lower() for m in LifecycleState}
    assert "voided" not in names
    assert "cancelled" not in names


def test_resolution_kind_members() -> None:
    assert {m.value for m in ResolutionKind} == {"normal", "fifty_fifty", "unknown"}


def test_component_values() -> None:
    assert {m.value for m in Component} == {
        "discovery",
        "wallets",
        "marketdata",
        "signals",
        "strategy",
        "risk",
        "execution",
        "watchers",
        "store",
        "backtest",
        "api",
    }
    assert len(list(Component)) == 11


@pytest.mark.parametrize("value", [True, False])
def test_price_and_size_reject_bool(value: Any) -> None:
    with pytest.raises(ValidationError):
        _P.model_validate({"p": value})
    with pytest.raises(ValidationError):
        _S.model_validate({"s": value})


@pytest.mark.parametrize(
    ("raw", "dumped"),
    [
        (Decimal("-0"), "0"),
        ("-0", "0"),
        ("-0.00", "0.00"),
        ("0.00", "0.00"),
        (Decimal("-0.0"), "0.0"),
    ],
)
def test_negative_zero_normalised_for_price_and_size(raw: Any, dumped: str) -> None:
    for model, key in ((_S, "s"), (_P, "p")):
        m = model.model_validate({key: raw})
        assert not getattr(m, key).is_signed()
        assert m.model_dump_json() == f'{{"{key}":"{dumped}"}}'


def test_negative_zero_constructor_and_same_canonical_string_as_positive_zero() -> None:
    assert _S(s=Decimal("-0")).model_dump_json() == '{"s":"0"}'
    assert _P(p=Decimal("-0")).model_dump_json() == '{"p":"0"}'
    assert (
        _S.model_validate({"s": "-0.00"}).model_dump_json()
        == _S.model_validate({"s": "0.00"}).model_dump_json()
    )


@pytest.mark.parametrize(
    "value",
    [
        1795780800,
        1795780800.5,
        True,
        "1795780800",
        "1795780800123",
        "1795780800.5",
        "0.10",
        "-0",
        " 1795780800 ",
        "2026-11-29T12:00:00",
        "+1795780800",
        "1e9",
        "NaN",
        "Infinity",
        "1_000",
        "\t1795780800\n",
        "１２３",  # noqa: RUF001  fullwidth digits
    ],
)
def test_utc_datetime_rejects_unix_timestamps(value: Any) -> None:
    with pytest.raises(ValidationError):
        _D.model_validate({"d": value})


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-29T12:00:00+00:00",
        "2026-11-29T12:00:00Z",
        "2026-11-29 12:00:00+00:00",
    ],
)
def test_utc_datetime_accepts_aware_iso_strings(value: str) -> None:
    assert _D.model_validate({"d": value}).d == datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def test_utc_datetime_accepts_iso_str_and_aware_datetime() -> None:
    expected = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    assert _D.model_validate({"d": "2026-11-27T12:00:00+00:00"}).d == expected
    assert _D.model_validate({"d": expected}).d == expected


def test_utc_datetime_json_is_fixed_width_microseconds() -> None:
    dt = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    assert _D(d=dt).model_dump_json() == '{"d":"2026-11-27T12:00:00.000000+00:00"}'


class _E(BaseModel):
    x: ExactDecimal


@pytest.mark.parametrize(
    "value",
    [Decimal("-5.25"), Decimal("1000000"), Decimal("0"), "-5.25", "1E+3", "123456789.123456789"],
)
def test_exact_decimal_accepts_decimal_and_str_without_range_limits(value: Any) -> None:
    assert _E(x=value).x == Decimal(value)


@pytest.mark.parametrize("bad", [0.5, 1, 0, True, False])
def test_exact_decimal_rejects_float_int_bool(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _E(x=bad)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(Decimal("-0"), "0"), (Decimal("-0.00"), "0.00"), ("-0.000", "0.000")],
)
def test_exact_decimal_normalises_negative_zero_keeping_exponent(value: Any, expected: str) -> None:
    out = _E(x=value).x
    assert not out.is_signed()
    assert str(out) == expected


def test_exact_decimal_keeps_exponent_for_nonzero() -> None:
    assert str(_E.model_validate({"x": "1.500"}).x) == "1.500"
