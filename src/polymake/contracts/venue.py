"""PROVISIONAL: venue contract, to be finalised in Phases 4/5 (strategy/paper, Polymarket US).

Plan: docs/plans/phase1-foundation.md section 2.5. No implementation may live outside
``polymake.execution`` (hard rule 5).
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from polymake.events.primitives import PositiveSize, Price, Side

__all__ = ["OrderAck", "OrderRequest", "Venue", "VenueMode"]


class VenueMode(StrEnum):
    PAPER = "paper"
    LIVE = "live"


class OrderRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    client_order_id: str
    venue_market_ref: str
    side: Side
    price: Price
    size: PositiveSize


class OrderAck(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    client_order_id: str
    venue_order_id: str
    status: str


class Venue(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def mode(self) -> VenueMode: ...

    async def place_order(self, request: OrderRequest) -> OrderAck: ...

    async def cancel_order(self, venue_order_id: str) -> None: ...

    async def open_orders(self) -> Sequence[OrderAck]: ...
