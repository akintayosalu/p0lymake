"""Deterministic replay: smart orders as we would have seen them, dispatched in time order.

Events are delivered in ``(ts, insertion order)``; the clock is set to each event's
``ts`` before dispatch, and a handler output dated before its cause raises
``TimeTravelError`` (the lookahead guard). Event ids are derived from the inputs, so
two runs over the same data produce the same events. Synthetic ``Tick``s are inputs like
any other, built before the run.

Plans: docs/plans/phase3-signals.md step B1, docs/plans/phase4-paper.md step B1.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Final
from uuid import NAMESPACE_DNS, UUID, uuid5

from polymake.contracts.handler import EventHandler
from polymake.events.base import EventBase
from polymake.events.clock import Tick
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.primitives import Component
from polymake.events.signal import WalletTradeSeen, WalletTradeSeenPayload, group_fills
from polymake.events.wallet import WalletTrade

__all__ = ["EXIT_LEAD", "SimClock", "TimeTravelError", "orders_seen", "run", "ticks"]

_SEEN_NS: Final[UUID] = uuid5(NAMESPACE_DNS, "replay.backtest.polymake")
_TICK_NS: Final[UUID] = uuid5(NAMESPACE_DNS, "tick.replay.backtest.polymake")

EXIT_LEAD: Final = timedelta(minutes=2)
"""``fixed@1`` exits this long before kickoff; a tick there keeps its exits on time."""


class TimeTravelError(RuntimeError):
    """A handler emitted an event dated before the event that caused it."""


class SimClock:
    """Settable ``Clock``; ``run`` sets it to each event's ``ts`` before dispatch."""

    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def set(self, at: datetime) -> None:
        self._now = at


def _seen_id(wallet: str, fills: tuple[WalletTrade, ...], seen_at: datetime) -> UUID:
    first = fills[0]
    key = ":".join(
        (
            wallet,
            first.tx_hash,
            first.token_id,
            first.side.value,
            first.at.isoformat(),
            seen_at.isoformat(),
        )
    )
    return uuid5(_SEEN_NS, key)


def orders_seen(
    trades_by_wallet: Mapping[str, Iterable[WalletTrade]],
    *,
    delay: timedelta,
    start: datetime,
    end: datetime,
) -> list[WalletTradeSeen]:
    """One event per order, seen ``delay`` after its latest fill; keeps ``start <= seen_at < end``.

    Sorted by ``seen_at``; ties keep wallet order, then order within the wallet.
    """
    out: list[WalletTradeSeen] = []
    for wallet, trades in trades_by_wallet.items():
        for fills in group_fills(trades):
            seen_at = fills[-1].at + delay
            if not start <= seen_at < end:
                continue
            payload = WalletTradeSeenPayload(wallet=wallet, fills=fills, seen_at=seen_at)
            out.append(
                WalletTradeSeen(
                    event_id=_seen_id(wallet, fills, seen_at),
                    ts=seen_at,
                    source=Component.BACKTEST,
                    payload=payload,
                )
            )
    out.sort(key=lambda e: e.ts)
    return out


def ticks(
    market_events: Iterable[EventBase],
    *,
    start: datetime,
    end: datetime,
    every: timedelta,
    exit_lead: timedelta = EXIT_LEAD,
) -> list[Tick]:
    """A tick every ``every`` in ``[start, end)``, plus one at ``kickoff - exit_lead`` for
    every kickoff a market ever had from ``start`` on (also after ``end``: an exit scheduled
    there still happens). Sorted, one per instant, ids derived from ``ts``."""
    if every <= timedelta(0):
        raise ValueError("every must be positive")
    at: set[datetime] = set()
    t = start
    while t < end:
        at.add(t)
        t += every
    for e in market_events:
        kickoff = None
        if isinstance(e, MarketDiscovered):
            kickoff = e.payload.market.game_start_at
        elif isinstance(e, MarketLifecycleChanged):
            kickoff = e.payload.new_game_start_at
        if kickoff is not None and kickoff - exit_lead >= start:
            at.add(kickoff - exit_lead)
    return [
        Tick(event_id=uuid5(_TICK_NS, ts.isoformat()), ts=ts, source=Component.BACKTEST)
        for ts in sorted(at)
    ]


async def run(
    inputs: Iterable[EventBase],
    handlers: Sequence[EventHandler],
    *,
    clock: SimClock,
) -> list[EventBase]:
    """Dispatch ``inputs`` and every handler output in time order; return them as dispatched."""
    heap: list[tuple[datetime, int, EventBase]] = []
    seq = 0
    for event in inputs:
        heapq.heappush(heap, (event.ts, seq, event))
        seq += 1

    dispatched: list[EventBase] = []
    while heap:
        _, _, event = heapq.heappop(heap)
        clock.set(event.ts)
        dispatched.append(event)
        for handler in handlers:
            if not isinstance(event, handler.accepts):
                continue
            for output in await handler.handle(event):
                if output.ts < event.ts:
                    raise TimeTravelError(
                        f"{type(output).__name__} at {output.ts} caused by "
                        f"{type(event).__name__} at {event.ts}"
                    )
                heapq.heappush(heap, (output.ts, seq, output))
                seq += 1
    return dispatched
