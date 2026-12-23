"""Signal-side events: a wallet's order as we saw it, and the smart-flow signal.

One ``WalletTradeSeen`` is one order: fills sharing ``tx_hash``, token and side (and
``at`` when ``tx_hash`` is empty). ``ts == seen_at`` on both events, and ``seen_at`` is
never before the trade, so replay in ``ts`` order cannot look ahead.

Plan: docs/plans/phase3-signals.md section 2.1.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polymake.events.base import EventBase
from polymake.events.primitives import (
    ExactDecimal,
    PositiveSize,
    Price,
    Side,
    UtcDatetime,
    exact_div,
)
from polymake.events.wallet import WalletAddress, WalletTrade

__all__ = [
    "SetRef",
    "SmartFlowSignal",
    "SmartFlowSignalPayload",
    "WalletTradeSeen",
    "WalletTradeSeenPayload",
    "group_fills",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

_OrderKey = tuple[str, str, Side, datetime | None]


def _order_key(f: WalletTrade) -> _OrderKey:
    return (f.tx_hash, f.token_id, f.side, f.at if f.tx_hash == "" else None)


def group_fills(trades: Iterable[WalletTrade]) -> list[tuple[WalletTrade, ...]]:
    """Split trade rows into orders, sorted by their latest ``at`` (ties keep input order).

    Fills within an order are sorted by ``at``.
    """
    groups: dict[_OrderKey, list[WalletTrade]] = {}
    for trade in trades:
        groups.setdefault(_order_key(trade), []).append(trade)
    orders = [tuple(sorted(fills, key=lambda f: f.at)) for fills in groups.values()]
    return sorted(orders, key=lambda fills: fills[-1].at)


class WalletTradeSeenPayload(BaseModel):
    """One order of a wallet, as we saw it."""

    model_config = _FROZEN

    wallet: WalletAddress
    fills: tuple[WalletTrade, ...] = Field(min_length=1)
    seen_at: UtcDatetime

    @model_validator(mode="after")
    def _one_order_seen_after(self) -> Self:
        key = _order_key(self.fills[0])
        if any(_order_key(f) != key for f in self.fills[1:]):
            raise ValueError("fills must share tx_hash, token_id and side (and at if no tx_hash)")
        if self.seen_at < self.at:
            raise ValueError("seen_at must not be before the latest fill")
        return self

    @property
    def token_id(self) -> str:
        return self.fills[0].token_id

    @property
    def condition_id(self) -> str:
        return self.fills[0].condition_id

    @property
    def side(self) -> Side:
        return self.fills[0].side

    @property
    def at(self) -> datetime:
        """The latest fill time."""
        return max(f.at for f in self.fills)

    @property
    def size(self) -> Decimal:
        return sum((f.size for f in self.fills), Decimal(0))

    @property
    def vwap(self) -> Decimal:
        """``sum(size * price) / sum(size)``; exact unless the quotient needs over 28 digits."""
        notional = sum((f.size * f.price for f in self.fills), Decimal(0))
        return exact_div(notional, self.size)


class WalletTradeSeen(EventBase):
    type: Literal["wallet.trade_seen"] = "wallet.trade_seen"
    schema_version: Literal[1] = 1
    payload: WalletTradeSeenPayload

    @model_validator(mode="after")
    def _ts_is_seen_at(self) -> Self:
        if self.ts != self.payload.seen_at:
            raise ValueError("ts must equal payload.seen_at")
        return self


class SetRef(BaseModel):
    """Which smart-wallet set a signal used."""

    model_config = _FROZEN

    definition_id: str
    version: str
    as_of: UtcDatetime


class SmartFlowSignalPayload(BaseModel):
    model_config = _FROZEN

    rule_id: str
    rule_version: str
    wallet_set: SetRef
    wallet: WalletAddress
    wallet_score: ExactDecimal
    wallet_rank: Annotated[int, Field(ge=1, strict=True)]
    token_id: str
    condition_id: str
    side: Side
    strength: ExactDecimal
    reason: str
    trade_at: UtcDatetime
    trade_vwap: Price
    trade_size: PositiveSize
    seen_at: UtcDatetime
    following: str | None = None
    """Name of the following that emitted it (its paper portfolio); ``None`` on signals
    stored before 2026-12-22."""

    @model_validator(mode="after")
    def _seen_after_trade(self) -> Self:
        if self.seen_at < self.trade_at:
            raise ValueError("seen_at must not be before trade_at")
        return self


class SmartFlowSignal(EventBase):
    type: Literal["signal.smart_flow"] = "signal.smart_flow"
    schema_version: Literal[1] = 1
    payload: SmartFlowSignalPayload

    @model_validator(mode="after")
    def _ts_is_seen_at(self) -> Self:
        if self.ts != self.payload.seen_at:
            raise ValueError("ts must equal payload.seen_at")
        return self
