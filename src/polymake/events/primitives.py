"""Shared primitive types: UTC datetimes, exact prices and sizes, and enums.

Plan: docs/plans/phase1-foundation.md section 2.1 (decisions O8, O9, O11).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Annotated, Any

from pydantic import AfterValidator, AwareDatetime, BeforeValidator, Field, PlainSerializer

__all__ = [
    "Component",
    "ExactDecimal",
    "LifecycleState",
    "PositiveSize",
    "Price",
    "ResolutionKind",
    "Side",
    "Size",
    "Sport",
    "UtcDatetime",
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
