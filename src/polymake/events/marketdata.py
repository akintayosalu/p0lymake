"""Trade and tick-size events (book events live in ``events.book``).

Plan: docs/plans/phase1-foundation.md section 2.3 (decisions O6, O9, O12; CF2, CF3);
``book.tick_size_changed`` from docs/plans/phase1-marketdata.md section 2.2 (MD6).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from polymake.events.base import EventBase
from polymake.events.primitives import PositiveSize, Price, Side, UtcDatetime

__all__ = [
    "TickSizeChanged",
    "TickSizeChangedPayload",
    "TradeObserved",
    "TradePayload",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class TradePayload(BaseModel):
    model_config = _FROZEN

    token_id: str
    condition_id: str
    price: Price
    size: PositiveSize
    side: Side | None
    source_ts: UtcDatetime | None = None
    trade_id: str | None = None
    maker_address: str | None = None
    taker_address: str | None = None
    tx_hash: str | None = None
    origin: Literal["clob_ws", "data_api"]
    raw: str | None = None
    """Verbatim source message (O6, CF3)."""


class TradeObserved(EventBase):
    type: Literal["trade.observed"] = "trade.observed"
    schema_version: Literal[1] = 1
    payload: TradePayload


def _positive_tick(value: Decimal) -> Decimal:
    if value <= 0:
        raise ValueError("tick size must be > 0")
    return value


TickSize = Annotated[Price, AfterValidator(_positive_tick)]
"""Exact tick size, ``0 < t <= 1``. Decimal or str input only (O9)."""


class TickSizeChangedPayload(BaseModel):
    """The exchange changed a token's tick size (MD6). Not a book change: no ``local_seq``."""

    model_config = _FROZEN

    token_id: str
    condition_id: str
    old_tick_size: TickSize
    new_tick_size: TickSize
    exchange_timestamp_ms: int | None = Field(default=None, ge=0, strict=True)
    raw: str | None = None
    """Verbatim source message (O6, CF3 as amended by MD10)."""


class TickSizeChanged(EventBase):
    type: Literal["book.tick_size_changed"] = "book.tick_size_changed"
    schema_version: Literal[1] = 1
    payload: TickSizeChangedPayload
