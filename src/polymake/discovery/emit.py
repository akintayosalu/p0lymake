"""Discovery event builder: step outputs to bus events.

Plan: docs/plans/phase1-discovery.md step S9 (decision OD11).

Pure apart from the injected clock, which is read once per built event. This is
where ``LifecyclePayload`` validation (shape rules L1 to L3, L5 to L7) runs: a
``TransitionOut`` that breaks a rule raises ``pydantic.ValidationError`` (a
``ValueError``) whose message carries the rule tag.
"""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from polymake.contracts.clock import Clock
from polymake.discovery.model import (
    DiscoveredOut,
    MarketObservation,
    Track,
    TransitionOut,
)
from polymake.events.base import EventBase
from polymake.events.market import (
    LifecyclePayload,
    MarketDiscovered,
    MarketDiscoveredPayload,
    MarketLifecycleChanged,
)
from polymake.events.primitives import Component

__all__ = ["build_events"]


def build_events(
    outputs: Iterable[DiscoveredOut | TransitionOut],
    *,
    track_before: Track | None,
    obs: MarketObservation | None,
    clock: Clock,
) -> tuple[EventBase, ...]:
    """Turn step outputs into ``MarketDiscovered`` / ``MarketLifecycleChanged`` events.

    ``causation_id`` chains per market: the first event for a market points at
    ``track_before.last_event_id`` (when ``track_before`` is that market's track),
    and each later one at the previous event built for the same market.
    ``correlation_id`` is left unset. ``raw`` is ``obs.raw`` for a
    ``DiscoveredOut``-sourced ``MarketDiscovered`` and for a ``TransitionOut`` with
    ``from_observation=True``; clock-driven transitions get ``raw=None`` (OD11).
    """
    last_ids: dict[str, UUID | None] = {}
    if track_before is not None:
        last_ids[track_before.info.market_id] = track_before.last_event_id

    events: list[EventBase] = []
    for out in outputs:
        event: EventBase
        if isinstance(out, DiscoveredOut):
            market_id = out.info.market_id
            event = MarketDiscovered(
                ts=clock.now(),
                source=Component.DISCOVERY,
                causation_id=last_ids.get(market_id),
                payload=MarketDiscoveredPayload(market=out.info, raw=out.raw),
            )
        else:
            market_id = out.market_id
            event = MarketLifecycleChanged(
                ts=clock.now(),
                source=Component.DISCOVERY,
                causation_id=last_ids.get(market_id),
                payload=_lifecycle_payload(out, obs),
            )
        last_ids[market_id] = event.event_id
        events.append(event)
    return tuple(events)


def _lifecycle_payload(out: TransitionOut, obs: MarketObservation | None) -> LifecyclePayload:
    """Build the validated payload; raises ``ValueError`` on an L1 to L7 violation."""
    raw: str | None = None
    if out.from_observation:
        if obs is None:
            raise ValueError(
                f"transition for market {out.market_id!r} is from_observation but obs is None"
            )
        raw = obs.raw
    fields = out.model_dump(exclude={"from_observation"})
    return LifecyclePayload.model_validate({**fields, "raw": raw})
