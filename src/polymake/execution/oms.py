"""Order manager: places an order and emits one ``OrderFilled`` or ``OrderRejected``.

Paper only in this phase (hard rule 1): a venue whose mode is not PAPER is refused at
construction. Ungated, every ``OrderIntent`` is placed. Gated, an intent waits for its
``RiskDecision`` and is placed only when approved or resized, at the approved size.
Outputs reuse the intent's ``event_id`` as causation (and in their own id), so a gated and
an ungated run of the same intent emit the same ids.

Plan: docs/plans/phase4-paper.md step E1.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from polymake.contracts.venue import OrderRequest, Venue, VenueMode
from polymake.events.base import EventBase, child_id
from polymake.events.order import (
    OrderFilled,
    OrderFilledPayload,
    OrderIntent,
    OrderRejected,
    OrderRejectedPayload,
)
from polymake.events.primitives import Component
from polymake.events.risk import RiskDecision
from polymake.execution.fees import FeeModel

__all__ = ["Oms"]

_log = logging.getLogger(__name__)


def _reason(value: str | None) -> Literal["no_book", "no_liquidity", "retention"]:
    if value == "no_book" or value == "no_liquidity" or value == "retention":
        return value
    raise ValueError(f"unknown venue rejection reason {value!r}")


class Oms:
    def __init__(self, venue: Venue, *, fees: FeeModel | None = None, gated: bool = False) -> None:
        if venue.mode is not VenueMode.PAPER:
            raise ValueError(f"venue {venue.name!r} is {venue.mode}; only paper is allowed")
        self._venue = venue
        self._fees = fees
        self._gated = gated
        self._awaiting: dict[UUID, OrderIntent] = {}

    @property
    def accepts(self) -> tuple[type[EventBase], ...]:
        return (OrderIntent, RiskDecision) if self._gated else (OrderIntent,)

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        if isinstance(event, OrderIntent):
            if not self._gated:
                return (await self._place(event, event.payload.size, event.ts),)
            self._awaiting[event.event_id] = event
            return ()
        if self._gated and isinstance(event, RiskDecision):
            d = event.payload
            intent = self._awaiting.pop(d.intent_id, None)
            if intent is None:
                _log.warning("risk decision for an unknown intent %s", d.intent_id)
                return ()
            if d.verdict == "blocked":
                return ()
            return (await self._place(intent, d.approved_size, event.ts),)
        return ()

    async def _place(
        self, intent: OrderIntent, size: Decimal, ts: datetime
    ) -> OrderFilled | OrderRejected:
        p = intent.payload
        ack = await self._venue.place_order(
            OrderRequest(
                client_order_id=str(intent.event_id),
                venue_market_ref=p.token_id,
                side=p.side,
                price=p.limit_price,
                size=size,
            )
        )
        if ack.fills:
            if ack.quote_source is None:
                raise ValueError(f"venue {self._venue.name!r} filled without a quote_source")
            filled = OrderFilledPayload(
                intent_id=intent.event_id,
                venue=self._venue.name,
                token_id=p.token_id,
                side=p.side,
                requested_size=size,
                levels=ack.fills,
                quote_source=ack.quote_source,
                fees=Decimal(0) if self._fees is None else self._fees.fee(ack.fills),
            )
            return OrderFilled(
                event_id=child_id(intent.event_id, "filled"),
                ts=ts,
                source=Component.EXECUTION,
                correlation_id=intent.correlation_id,
                causation_id=intent.event_id,
                payload=filled,
            )
        rejected = OrderRejectedPayload(
            intent_id=intent.event_id,
            venue=self._venue.name,
            token_id=p.token_id,
            reason=_reason(ack.reason),
        )
        return OrderRejected(
            event_id=child_id(intent.event_id, "rejected"),
            ts=ts,
            source=Component.EXECUTION,
            correlation_id=intent.correlation_id,
            causation_id=intent.event_id,
            payload=rejected,
        )
