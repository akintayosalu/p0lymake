"""Parsed CLOB market-channel messages (internal to ``marketdata/``).

Plan: docs/plans/phase1-marketdata.md section 2.4. Types only; the parser is S4.
Decimal fields accept only ``str`` or ``Decimal``, must be finite and keep their exponent
(O9). They are deliberately not range-checked: the parser does not range-check (S4), and the
mapper drops out-of-range values per entry (S5).
``raw`` is the verbatim source text of the message (CF3, MD10).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, TypeAlias

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from polymake.events.primitives import ExactDecimal, Side

__all__ = [
    "BestBidAskMsg",
    "BookMsg",
    "FrameDecimal",
    "LastTradeMsg",
    "Level",
    "Malformed",
    "MarketResolvedMsg",
    "Msg",
    "NewMarketMsg",
    "Pong",
    "PriceChangeEntry",
    "PriceChangeMsg",
    "TickSizeMsg",
    "TimestampMs",
    "UnknownMsg",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

TimestampMs = Annotated[int, Field(strict=True, ge=0)]
"""Exchange timestamp in epoch milliseconds. Strict: no float, str or bool coercion."""


def _finite(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("decimal must be finite (no NaN or Infinity)")
    return value


FrameDecimal = Annotated[ExactDecimal, AfterValidator(_finite)]
"""Exact finite decimal from ``str`` or ``Decimal`` only; any range. Exponent is kept."""

Level = tuple[FrameDecimal, FrameDecimal]
"""One ``(price, size)`` book level in exchange order."""


class BookMsg(BaseModel):
    model_config = _FROZEN

    market: str
    asset_id: str
    timestamp_ms: TimestampMs | None
    hash: str | None
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    raw: str


class PriceChangeEntry(BaseModel):
    model_config = _FROZEN

    asset_id: str
    price: FrameDecimal
    size: FrameDecimal
    side: Side
    hash: str | None
    best_bid: FrameDecimal | None
    best_ask: FrameDecimal | None


class PriceChangeMsg(BaseModel):
    model_config = _FROZEN

    market: str
    timestamp_ms: TimestampMs | None
    entries: tuple[PriceChangeEntry, ...]
    raw: str


class LastTradeMsg(BaseModel):
    model_config = _FROZEN

    market: str
    asset_id: str
    price: FrameDecimal
    size: FrameDecimal
    side: Side | None
    fee_rate_bps: str | None
    """Kept as the exchange's text."""
    timestamp_ms: TimestampMs | None
    transaction_hash: str | None
    raw: str


class TickSizeMsg(BaseModel):
    model_config = _FROZEN

    market: str
    asset_id: str
    old_tick_size: FrameDecimal
    new_tick_size: FrameDecimal
    timestamp_ms: TimestampMs | None
    raw: str


class BestBidAskMsg(BaseModel):
    """Dropped with a counter (MD5)."""

    model_config = _FROZEN

    market: str
    asset_id: str
    best_bid: FrameDecimal | None
    best_ask: FrameDecimal | None
    timestamp_ms: TimestampMs | None
    raw: str


class NewMarketMsg(BaseModel):
    """Dropped with a counter (MD5)."""

    model_config = _FROZEN

    market: str
    assets_ids: tuple[str, ...]
    raw: str


class MarketResolvedMsg(BaseModel):
    """Dropped with a counter (MD5)."""

    model_config = _FROZEN

    market: str
    assets_ids: tuple[str, ...]
    winning_asset_id: str | None
    raw: str


class Pong(BaseModel):
    """The server's ``PONG`` reply to a ``PING``."""

    model_config = _FROZEN


class UnknownMsg(BaseModel):
    """A well-formed message with an ``event_type`` the parser does not know."""

    model_config = _FROZEN

    event_type: str
    raw: str


class Malformed(BaseModel):
    """Text that could not be parsed into a known message; ``asset_ids`` is best effort."""

    model_config = _FROZEN

    error: str
    raw: str
    event_type: str | None
    asset_ids: tuple[str, ...]


Msg: TypeAlias = (
    BookMsg
    | PriceChangeMsg
    | LastTradeMsg
    | TickSizeMsg
    | BestBidAskMsg
    | NewMarketMsg
    | MarketResolvedMsg
    | Pong
    | UnknownMsg
    | Malformed
)
"""Every value the frame parser can produce."""
