"""Shared primitive types: UTC datetimes, exact prices and sizes, and enums.

Plan: docs/plans/phase1-foundation.md section 2.1 (decisions O8, O9, O11); micros from
docs/plans/phase1-book-storage.md section 2.1 (BS4, F12).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Context, Decimal, InvalidOperation
from enum import StrEnum
from typing import Annotated, Any

from pydantic import AfterValidator, AwareDatetime, BeforeValidator, Field, PlainSerializer

__all__ = [
    "MICROS",
    "Component",
    "ExactDecimal",
    "LifecycleState",
    "MicroPrice",
    "MicroSize",
    "PositiveSize",
    "Price",
    "ResolutionKind",
    "Side",
    "Size",
    "Sport",
    "UtcDatetime",
    "exact_div",
    "from_micros",
    "to_micros",
    "utc_now",
]


# --- datetimes ---------------------------------------------------------------


def _is_numeric_string(value: str) -> bool:
    try:
        Decimal(value.strip())
    except InvalidOperation:
        return False
    return True


def _datetime_or_str_only(value: Any) -> Any:
    """Reject unix timestamps (numbers or numeric strings) before pydantic coerces them (O8)."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        if _is_numeric_string(value):
            raise ValueError(
                "numeric string is not an ISO 8601 datetime; convert epoch values to an "
                "aware datetime explicitly in the adapter"
            )
        return value
    raise ValueError(f"expected an aware datetime or ISO 8601 string, got {type(value).__name__}")


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


UtcDatetime = Annotated[
    AwareDatetime,
    BeforeValidator(_datetime_or_str_only),
    AfterValidator(_to_utc),
    PlainSerializer(_iso_utc, return_type=str, when_used="json"),
]
"""Aware datetime normalised to UTC (O8).

Input is an aware ``datetime`` or an ISO 8601 string; naive values and unix
timestamps (int, float, bool, or numeric strings such as ``"1795780800"``) are
rejected. JSON form is fixed width:
``YYYY-MM-DDTHH:MM:SS.ffffff+00:00``.
"""


def utc_now() -> datetime:
    """The single place that reads the system clock. Prefer an injected ``Clock``."""
    return datetime.now(UTC)


# --- decimals ----------------------------------------------------------------


def _decimal_or_str_only(value: Any) -> Any:
    """Reject floats, ints and bools before pydantic coerces them (O9)."""
    if isinstance(value, Decimal | str):
        return value
    raise ValueError(f"expected a Decimal or numeric string, got {type(value).__name__}")


def _unsigned_zero(value: Decimal) -> Decimal:
    """Turn ``-0`` into ``0`` keeping the exponent (``-0.00`` becomes ``0.00``)."""
    if value.is_zero() and value.is_signed():
        return value.copy_abs()
    return value


_DecimalInput = BeforeValidator(_decimal_or_str_only)
_UnsignedZero = AfterValidator(_unsigned_zero)

ExactDecimal = Annotated[Decimal, _DecimalInput, _UnsignedZero]
"""Unconstrained exact decimal. Decimal or str input only (O9); ``-0`` is normalised."""

Price = Annotated[Decimal, _DecimalInput, Field(ge=0, le=1, allow_inf_nan=False), _UnsignedZero]
"""Exact probability price, finite, ``0 <= p <= 1``. Decimal or str input only (O9)."""

Size = Annotated[Decimal, _DecimalInput, Field(ge=0, allow_inf_nan=False), _UnsignedZero]
"""Exact size, finite, ``>= 0``. Decimal or str input only (O9)."""

PositiveSize = Annotated[Decimal, _DecimalInput, Field(gt=0, allow_inf_nan=False)]
"""Exact size, finite, ``> 0``. Decimal or str input only (O9)."""


_DIV = Context(prec=28)


def exact_div(numerator: Decimal, denominator: Decimal) -> Decimal:
    """``numerator / denominator`` at 28 significant digits, whatever the thread's context.

    Only the division is pinned; callers compute their sums in the ambient context.
    """
    return _DIV.divide(numerator, denominator)


# --- micros (book-storage plan 2.1) --------------------------------------------

MICROS = 10**6
"""Millionths per unit. Prices and sizes on the book path are exact integers of micros."""

_MICRO_DP = 6

_MAX_MICROS = 2**63 - 1
"""Largest micros value stored: it must fit a SQLite INTEGER (signed 64 bit)."""

_MAX_MICROS_ADJUSTED = len(str(_MAX_MICROS)) - 1
"""Adjusted exponent of ``_MAX_MICROS`` (18): anything with a larger one is out of range."""


def _trailing_zeros(digits: tuple[int, ...]) -> int:
    count = 0
    for digit in reversed(digits):
        if digit:
            break
        count += 1
    return count


def to_micros(d: Decimal) -> int:
    """Exact integer number of millionths in ``d``.

    Raises ``ValueError`` if ``d`` is not finite, needs more than 6 decimal places
    (``Decimal("0.4800000")`` is fine: it is exactly 480000 micros) or is too large
    for its micros to fit a SQLite INTEGER (``|micros| > 2**63 - 1``). Pure integer
    arithmetic, so the result never depends on the decimal context's precision. No
    power of ten is computed before the range is checked, so hostile exponents such
    as ``1E-999999999`` or ``1E+999999999`` are rejected at once.
    """
    sign, digits, exponent = d.as_tuple()
    if not isinstance(exponent, int):  # 'n', 'N' or 'F': NaN, sNaN or infinity
        raise ValueError(f"not a finite decimal: {d!r}")
    if not any(digits):
        return 0  # any zero, whatever its exponent
    shift = exponent + _MICRO_DP
    if shift < 0:
        trailing_zeros = _trailing_zeros(digits)
        if trailing_zeros < -shift:
            raise ValueError(f"{d} has more than {_MICRO_DP} decimal places")
        digits = digits[:shift]  # drop exactly -shift trailing zeros
        shift = 0
    # micros = coefficient * 10**shift, whose adjusted exponent is d.adjusted() + 6.
    if d.adjusted() + _MICRO_DP > _MAX_MICROS_ADJUSTED:
        raise ValueError(f"{d} is too large: its micros exceed {_MAX_MICROS}")
    n = int("".join(map(str, digits))) * 10**shift
    if n > _MAX_MICROS:
        raise ValueError(f"{d} is too large: its micros exceed {_MAX_MICROS}")
    return -n if sign else n


def from_micros(n: int) -> Decimal:
    """The ``Decimal`` worth ``n`` millionths, in its shortest plain form.

    ``480000`` gives ``Decimal("0.48")`` and ``100000000`` gives ``Decimal("100")``
    (never an exponent form such as ``1E+2``). Negative input raises ``ValueError``.
    """
    if n < 0:
        raise ValueError(f"micros must be >= 0, got {n}")
    whole, frac = divmod(n, MICROS)
    if frac == 0:
        return Decimal(whole)
    return Decimal(f"{whole}.{frac:06d}".rstrip("0"))


def _shortest_six_dp(value: Decimal) -> Decimal:
    """``value`` in its shortest plain form; ``ValueError`` for more than 6 dp (BS4, OQ13).

    Goes through integer micros, so ``"0.50"`` becomes ``0.5`` and ``"1E+3"`` becomes
    ``1000``: equal by value, and ``str(d) == format(d.normalize(), "f")``.
    """
    return from_micros(to_micros(value))


_SixDp = AfterValidator(_shortest_six_dp)

MicroPrice = Annotated[Decimal, _DecimalInput, Field(ge=0, le=1, allow_inf_nan=False), _SixDp]
"""``Price`` with at most 6 decimal places, so it maps exactly to micros (BS4).

Decimal or str input only (O9). Prices are not assumed to sit on any tick (F12). The
value is held in its shortest plain form (``"0.50"`` becomes ``0.5``; OQ13), so it
round-trips through micros unchanged.
"""

MicroSize = Annotated[Decimal, _DecimalInput, Field(ge=0, allow_inf_nan=False), _SixDp]
"""``Size`` (``>= 0``) with at most 6 decimal places (BS4), in shortest plain form (OQ13).

Decimal or str input only (O9).
"""


# --- enums -------------------------------------------------------------------


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class Sport(StrEnum):
    SOCCER = "soccer"
    NBA = "nba"
    NFL = "nfl"
    OTHER = "other"


class Component(StrEnum):
    """The package that originated an event. There is no ``bus`` value."""

    DISCOVERY = "discovery"
    WALLETS = "wallets"
    MARKETDATA = "marketdata"
    SIGNALS = "signals"
    STRATEGY = "strategy"
    RISK = "risk"
    EXECUTION = "execution"
    WATCHERS = "watchers"
    STORE = "store"
    BACKTEST = "backtest"
    API = "api"


class LifecycleState(StrEnum):
    """Market lifecycle. ``RESOLVED`` is the single terminal state (O11)."""

    DISCOVERED = "discovered"
    WATCHING = "watching"
    ENTRY_WINDOW = "entry_window"
    IN_PLAY = "in_play"
    RESOLVED = "resolved"


class ResolutionKind(StrEnum):
    NORMAL = "normal"
    FIFTY_FIFTY = "fifty_fifty"
    UNKNOWN = "unknown"
