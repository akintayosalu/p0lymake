"""Order manager: turns an ``OrderIntent`` into one ``OrderFilled`` or ``OrderRejected``.

Paper only in this phase (hard rule 1): a venue whose mode is not PAPER is refused at
construction. Outputs carry the intent's ``ts`` and its ``event_id`` as causation.

Plan: docs/plans/phase3-signals.md step E1.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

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

__all__ = ["Oms"]


def _reason(value: str | None) -> Literal["no_book", "no_liquidity", "retention"]:
    if value == "no_book" or value == "no_liquidity" or value == "retention":
        return value
    raise ValueError(f"unknown venue rejection reason {value!r}")


class Oms:
    def __init__(self, venue: Venue) -> None:
        if venue.mode is not VenueMode.PAPER:
            raise ValueError(f"venue {venue.name!r} is {venue.mode}; only paper is allowed")
        self._venue = venue

    @property
    def accepts(self) -> tuple[type[EventBase], ...]:
        return (OrderIntent,)

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        if not isinstance(event, OrderIntent):
            return ()
        p = event.payload
        ack = await self._venue.place_order(
            OrderRequest(
                client_order_id=str(event.event_id),
                venue_market_ref=p.token_id,
                side=p.side,
                price=p.limit_price,
                size=p.size,
            )
        )
        if ack.fills:
            if ack.quote_source is None:
                raise ValueError(f"venue {self._venue.name!r} filled without a quote_source")
            payload = OrderFilledPayload(
                intent_id=event.event_id,
                venue=self._venue.name,
                token_id=p.token_id,
                side=p.side,
                requested_size=p.size,
                levels=ack.fills,
                quote_source=ack.quote_source,
            )
            return (
                OrderFilled(
                    event_id=child_id(event.event_id, "filled"),
                    ts=event.ts,
                    source=Component.EXECUTION,
                    correlation_id=event.correlation_id,
                    causation_id=event.event_id,
                    payload=payload,
                ),
            )
        rejected = OrderRejectedPayload(
            intent_id=event.event_id,
            venue=self._venue.name,
            token_id=p.token_id,
            reason=_reason(ack.reason),
        )
        return (
            OrderRejected(
                event_id=child_id(event.event_id, "rejected"),
                ts=event.ts,
                source=Component.EXECUTION,
                correlation_id=event.correlation_id,
                causation_id=event.event_id,
                payload=rejected,
            ),
        )
