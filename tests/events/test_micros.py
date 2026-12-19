"""E1 criteria 1 and 2: micros helpers, `MicroPrice`, `MicroSize`.

Plan: docs/plans/phase1-book-storage.md sections 2.1 and E1 (BS4, F12).
"""

from __future__ import annotations

import random
import subprocess
import sys
from decimal import Decimal
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from polymake.events.primitives import MICROS, MicroPrice, MicroSize, from_micros, to_micros

_PRICE = TypeAdapter(MicroPrice)
_SIZE = TypeAdapter(MicroSize)


def test_micros_constant() -> None:
    assert MICROS == 10**6


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0.48", 480000),
        ("0.480", 480000),
        ("0.0025", 2500),
        ("219.217767", 219217767),
        ("0", 0),
        ("1", 1_000_000),
        ("0.000001", 1),
        ("1E+2", 100_000_000),
        ("1E-1", 100_000),
        ("100", 100_000_000),
    ],
)
def test_to_micros_exact(text: str, expected: int) -> None:
    result = to_micros(Decimal(text))
    assert result == expected
    assert type(result) is int


@pytest.mark.parametrize(
    "text", ["0.0000001", "0.4800001", "219.2177671", "NaN", "Infinity", "-Infinity"]
)
def test_to_micros_rejects_more_than_six_dp_and_non_finite(text: str) -> None:
    with pytest.raises(ValueError):
        to_micros(Decimal(text))


def test_from_micros_named_values() -> None:
    assert str(from_micros(480000)) == "0.48"
    assert str(from_micros(100_000_000)) == "100"
    assert str(from_micros(0)) == "0"
    assert str(from_micros(1_000_000)) == "1"
    assert str(from_micros(1)) == "0.000001"
    assert str(from_micros(2500)) == "0.0025"
    assert str(from_micros(219217767)) == "219.217767"
    assert from_micros(480000) == Decimal("0.48")


def test_from_micros_negative_raises() -> None:
    with pytest.raises(ValueError):
        from_micros(-1)


def test_from_micros_round_trips_10000_seeded_values_without_exponent() -> None:
    rng = random.Random(20261213)
    values: list[int] = []
    for _ in range(10_000):
        # Mix magnitudes and trailing-zero multiples: the exponent form is the usual trap.
        base = rng.randrange(0, 10 ** rng.randrange(1, 13))
        values.append(base * 10 ** rng.randrange(0, 7) if rng.random() < 0.5 else base)
    for n in values:
        d = from_micros(n)
        text = str(d)
        assert "e" not in text.lower(), (n, text)
        assert to_micros(d) == n
        # shortest plain form: no trailing zero after the decimal point
        if "." in text:
            assert not text.endswith("0"), (n, text)
            assert not text.endswith("."), (n, text)


# --- MicroPrice / MicroSize (criterion 2) -----------------------------------------------------


@pytest.mark.parametrize("text", ["0.0001", "0.0025", "0.005", "0.000001", "1", "0", "0.48"])
def test_micro_price_accepts(text: str) -> None:
    assert _PRICE.validate_python(text) == Decimal(text)
    assert _PRICE.validate_python(Decimal(text)) == Decimal(text)


def test_micro_price_preserves_the_decimal_value() -> None:
    assert isinstance(_PRICE.validate_python("0.0025"), Decimal)


@pytest.mark.parametrize(
    "bad", ["0.0000005", "0.0000001", "1.5", "-0.1", "1.000001", "NaN", "Infinity"]
)
def test_micro_price_rejects_strings(bad: str) -> None:
    with pytest.raises(ValidationError):
        _PRICE.validate_python(bad)


@pytest.mark.parametrize("bad", [0.5, 1, 0, True])
def test_micro_price_rejects_float_and_int(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _PRICE.validate_python(bad)


@pytest.mark.parametrize(
    ("adapter", "text"), [(_PRICE, "-0"), (_PRICE, "-0.00"), (_SIZE, "-0"), (_SIZE, "-0.00")]
)
def test_micro_negative_zero_is_unsigned_zero(adapter: TypeAdapter[Decimal], text: str) -> None:
    out = adapter.validate_python(text)
    assert not out.is_signed()
    assert out == 0
    assert adapter.dump_json(out) == b'"0"'


@pytest.mark.parametrize("text", ["0", "100", "0.000001", "219.217767", "250.5"])
def test_micro_size_accepts(text: str) -> None:
    assert _SIZE.validate_python(text) == Decimal(text)


@pytest.mark.parametrize("bad", ["0.0000001", "-1", "NaN", "Infinity", "1.1234567"])
def test_micro_size_rejects_strings(bad: str) -> None:
    with pytest.raises(ValidationError):
        _SIZE.validate_python(bad)


@pytest.mark.parametrize("bad", [1.5, 1, True])
def test_micro_size_rejects_float_and_int(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _SIZE.validate_python(bad)


def test_prices_are_not_assumed_to_sit_on_a_tick() -> None:
    # F12: any value of at most 6 dp is a valid price, not only multiples of 0.001.
    assert _PRICE.validate_python("0.123457") == Decimal("0.123457")


# --- review S1: hostile exponents and SQLite INTEGER range ---------------------------------
#
# A hostile exponent can make a naive implementation compute 10**999999999, which holds the
# GIL for minutes. Each hostile case therefore runs in a child interpreter with a hard
# timeout, so a regression fails the test instead of hanging the suite.

_HOSTILE = ["1E-999999999", "1E+999999999", "-1E+999999999"]

_CHILD = """
import sys
from decimal import Decimal
from pydantic import TypeAdapter, ValidationError
from polymake.events.primitives import MicroPrice, MicroSize, to_micros

text = sys.argv[1]
out = []
try:
    to_micros(Decimal(text))
    out.append("to_micros:accepted")
except ValueError:
    out.append("to_micros:rejected")
for name, tp in (("price", MicroPrice), ("size", MicroSize)):
    for value in (text, Decimal(text)):
        try:
            TypeAdapter(tp).validate_python(value)
            out.append(name + ":accepted")
        except ValidationError:
            out.append(name + ":rejected")
print(",".join(out))
"""


@pytest.mark.parametrize("text", _HOSTILE)
def test_hostile_exponents_are_rejected_quickly(text: str) -> None:
    try:
        r = subprocess.run(
            [sys.executable, "-I", "-c", _CHILD, text],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"{text!r} did not finish within 5 s (huge power computed?)")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == (
        "to_micros:rejected,price:rejected,price:rejected,size:rejected,size:rejected"
    )


def test_zero_with_a_huge_negative_exponent_is_zero() -> None:
    try:
        r = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "from decimal import Decimal\n"
                "from polymake.events.primitives import to_micros\n"
                "print(to_micros(Decimal('0E-999999999')))",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("0E-999999999 did not finish within 5 s")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "0"
    assert _SIZE.validate_python("0E-999999999") == 0
    assert _PRICE.validate_python("0E-999999999") == 0


def test_size_micros_must_fit_a_sqlite_integer() -> None:
    max_micros = 2**63 - 1
    ok = from_micros(max_micros)
    assert _SIZE.validate_python(str(ok)) == ok
    too_big = from_micros(max_micros + 1)
    with pytest.raises(ValidationError):
        _SIZE.validate_python(str(too_big))
    with pytest.raises(ValidationError):
        _SIZE.validate_python("9223372036854.775808")
    with pytest.raises(ValueError):
        to_micros(too_big)
