"""Order events: the strategy's intent and the venue's fill or rejection.

An entry intent carries an ``ExitPlan`` and no ``closes``; an exit intent carries
``closes`` (the entry intent's ``event_id``) and no plan. An entry size has at most 2
decimal places; an exit sells the entry's filled size, which may have up to 6. A fill
never exceeds the requested size.

Plan: docs/plans/phase3-signals.md section 2.2.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polymake.events.base import EventBase
from polymake.events.primitives import PositiveSize, Price, Side, UtcDatetime, exact_div

__all__ = [
    "ExitPlan",
    "FillLevel",
    "OrderFilled",
    "OrderFilledPayload",
    "OrderIntent",
    "OrderIntentPayload",
    "OrderRejected",
    "OrderRejectedPayload",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


def _decimal_places(d: Decimal) -> int:
    """Places after dropping trailing zeros (``"200.00"`` has 0); context-free."""
    _, digits, exponent = d.as_tuple()
    places = -exponent if isinstance(exponent, int) else 0
    for digit in reversed(digits):
        if places <= 0 or digit:
            break
        places -= 1
    return max(places, 0)


class ExitPlan(BaseModel):
    model_config = _FROZEN

    exit_at: UtcDatetime | None
    """``None`` means hold to resolution."""


class OrderIntentPayload(BaseModel):
    model_config = _FROZEN

    purpose: Literal["entry", "exit"]
    strategy_id: str
    strategy_version: str
    token_id: str
    condition_id: str
    side: Side
    size: PositiveSize
    limit_price: Price
    exit_plan: ExitPlan | None
    closes: UUID | None

    @model_validator(mode="after")
    def _plan_or_closes(self) -> Self:
        if self.purpose == "entry" and (self.exit_plan is None or self.closes is not None):
            raise ValueError("an entry intent needs exit_plan and no closes")
        if self.purpose == "exit" and (self.closes is None or self.exit_plan is not None):
            raise ValueError("an exit intent needs closes and no exit_plan")
        if self.purpose == "entry" and _decimal_places(self.size) > 2:
            raise ValueError("an entry size has at most 2 decimal places")
        return self


class OrderIntent(EventBase):
    type: Literal["strategy.order_intent"] = "strategy.order_intent"
    schema_version: Literal[1] = 1
    payload: OrderIntentPayload


class FillLevel(BaseModel):
    model_config = _FROZEN

    price: Price
    size: PositiveSize


class OrderFilledPayload(BaseModel):
    model_config = _FROZEN

    intent_id: UUID
    venue: str
    token_id: str
    side: Side
    requested_size: PositiveSize
    levels: tuple[FillLevel, ...] = Field(min_length=1)
    quote_source: Literal["own_book", "sibling_book"]

    @model_validator(mode="after")
    def _not_over_requested(self) -> Self:
        if self.filled_size > self.requested_size:
            raise ValueError("level sizes sum above requested_size")
        return self

    @property
    def filled_size(self) -> Decimal:
        return sum((lv.size for lv in self.levels), Decimal(0))

    @property
    def avg_price(self) -> Decimal:
        """Size-weighted mean level price; exact unless the quotient needs over 28 digits."""
        notional = sum((lv.size * lv.price for lv in self.levels), Decimal(0))
        return exact_div(notional, self.filled_size)


class OrderFilled(EventBase):
    type: Literal["execution.order_filled"] = "execution.order_filled"
    schema_version: Literal[1] = 1
    payload: OrderFilledPayload


class OrderRejectedPayload(BaseModel):
    model_config = _FROZEN

    intent_id: UUID
    venue: str
    token_id: str
    reason: Literal["no_book", "no_liquidity", "retention"]


class OrderRejected(EventBase):
    type: Literal["execution.order_rejected"] = "execution.order_rejected"
    schema_version: Literal[1] = 1
    payload: OrderRejectedPayload
