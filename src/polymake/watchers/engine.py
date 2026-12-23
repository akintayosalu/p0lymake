"""Position watchers: exits by schedule, price or kill switch, and settlement at resolution.

Driven by ``Tick`` events, so the backtest and paper behave the same. Positions come from
one ``Portfolio`` per portfolio name. A position has at most one exit in flight (any exit
intent that closes it counts); a rejected or blocked exit is retried on a later tick with a
new attempt id, and a partial fill leaves the rest for a later tick. Every exit needs a book
first: ``NoQuote`` is normal for a while after kickoff (the book is cleared) and until the
result, so it is counted and retried each tick instead of sending orders that cannot fill.
Once a market resolves no exit is sent; a position whose exit is in flight at that moment is
settled when the exit ends. Settlements are applied to the own portfolios when emitted (they
are not accepted back); an echoed exit intent of our own is ignored.

Plan: docs/plans/phase4-paper.md step W1.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from polymake.contracts.venue import NoQuote, QuoteSource
from polymake.events.base import EventBase, child_id
from polymake.events.clock import Tick
from polymake.events.market import (
    LifecyclePayload,
    MarketDiscovered,
    MarketIndex,
    MarketLifecycleChanged,
)
from polymake.events.order import OrderFilled, OrderIntent, OrderIntentPayload, OrderRejected
from polymake.events.portfolio import Portfolio, Position
from polymake.events.position import PositionSettled, PositionSettledPayload
from polymake.events.primitives import Component, LifecycleState, ResolutionKind, Side
from polymake.events.risk import RiskDecision

__all__ = ["ExitReason", "WatcherEngine"]

_log = logging.getLogger(__name__)

ExitReason = Literal["kill", "exit_at", "take_profit", "stop_loss"]


def _payout(p: LifecyclePayload, token_id: str) -> Decimal | None:
    """Per-share payout of ``token_id`` on a resolution; ``None`` when the result is unknown."""
    if p.resolution_kind is ResolutionKind.NORMAL:
        return Decimal(1) if token_id == p.winning_token_id else Decimal(0)
    if p.resolution_kind is ResolutionKind.FIFTY_FIFTY:
        return Decimal("0.5")
    return None


class WatcherEngine:
    def __init__(
        self,
        quotes: QuoteSource,
        *,
        kill_switch: Callable[[], bool],
        quote_grace: timedelta = timedelta(minutes=10),
    ) -> None:
        self._quotes = quotes
        self._kill_switch = kill_switch
        self._quote_grace = quote_grace
        self._index = MarketIndex()
        self._portfolios: dict[str, Portfolio] = {}
        self._entries: dict[UUID, OrderIntent] = {}
        self._exits: dict[UUID, UUID] = {}
        """Exit intent id -> entry intent id, while the exit is in flight."""
        self._in_flight: Counter[UUID] = Counter()
        self._attempts: Counter[UUID] = Counter()
        self._emitted: set[UUID] = set()
        self._no_quote_since: dict[UUID, datetime] = {}
        self._warned: set[UUID] = set()
        self._resolved: dict[str, MarketLifecycleChanged] = {}
        """Condition id -> its resolution event."""
        self.counts: Counter[str] = Counter()
        """Exits by reason, plus ``exit_retry``, ``no_quote``, ``quote_stale``, ``settled``
        and ``unresolved``."""

    @property
    def accepts(self) -> tuple[type[EventBase], ...]:
        return (
            OrderIntent,
            RiskDecision,
            OrderFilled,
            OrderRejected,
            MarketDiscovered,
            MarketLifecycleChanged,
            Tick,
        )

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        if isinstance(event, Tick):
            return await self._on_tick(event.ts)
        if isinstance(event, MarketLifecycleChanged):
            self._index.apply(event)
            return self._on_lifecycle(event)
        if isinstance(event, MarketDiscovered):
            self._index.apply(event)
        elif isinstance(event, OrderIntent):
            if event.event_id in self._emitted:
                return ()
            if event.payload.closes is not None:
                # an exit we did not emit this run (a stored one on restore): count it, so our
                # next attempt for that position gets a new id
                self._attempts[event.payload.closes] += 1
            self._on_intent(event)
        ended: UUID | None = None
        if isinstance(event, RiskDecision):
            if event.payload.verdict == "blocked":
                ended = self._exit_ended(event.payload.intent_id, retry=True)
        elif isinstance(event, OrderRejected):
            ended = self._exit_ended(event.payload.intent_id, retry=True)
        elif isinstance(event, OrderFilled):
            ended = self._exit_ended(event.payload.intent_id, retry=False)
        self._apply(event)
        return [] if ended is None else self._settle_after_exit(ended, event.ts)

    def _apply(self, event: EventBase) -> None:
        for book in self._portfolios.values():
            book.apply(event)

    def _on_intent(self, event: OrderIntent) -> None:
        p = event.payload
        if p.portfolio not in self._portfolios:
            self._portfolios[p.portfolio] = Portfolio(p.portfolio, Decimal(0))
        if p.purpose == "entry":
            self._entries[event.event_id] = event
        elif p.closes is not None and event.event_id not in self._exits:
            self._exits[event.event_id] = p.closes
            self._in_flight[p.closes] += 1

    def _exit_ended(self, intent_id: UUID, *, retry: bool) -> UUID | None:
        """The entry id whose exit just ended, if ``intent_id`` was an exit in flight."""
        entry_id = self._exits.pop(intent_id, None)
        if entry_id is None:
            return None
        self._in_flight[entry_id] -= 1
        if self._in_flight[entry_id] <= 0:
            del self._in_flight[entry_id]
        if retry:
            self.counts["exit_retry"] += 1
        return entry_id

    def _settle_after_exit(self, entry_id: UUID, ts: datetime) -> list[EventBase]:
        """Settle what an ended exit left in a market that resolved while it was in flight."""
        if self._in_flight[entry_id] > 0:
            return []
        for book in self._portfolios.values():
            for pos in tuple(book.positions.values()):
                resolved = self._resolved.get(pos.condition_id)
                if pos.entry_intent_id == entry_id and resolved is not None:
                    return self._settle([(book, pos)], resolved, max(ts, resolved.ts))
        return []

    async def _on_tick(self, now: datetime) -> list[EventBase]:
        kill = self._kill_switch()
        out: list[EventBase] = []
        for book in self._portfolios.values():
            for pos in tuple(book.positions.values()):
                if self._in_flight[pos.entry_intent_id] > 0 or pos.condition_id in self._resolved:
                    continue
                reason = await self._exit_reason(pos, now, kill=kill)
                if reason is not None:
                    out.append(self._exit(pos, reason, now))
        return out

    async def _exit_reason(self, pos: Position, now: datetime, *, kill: bool) -> ExitReason | None:
        plan = pos.exit_plan
        due = kill or (plan.exit_at is not None and plan.exit_at <= now)
        if not due and plan.take_profit is None and plan.stop_loss is None:
            return None
        quote = await self._quotes.quote(pos.token_id, now)
        if isinstance(quote, NoQuote) or not quote.bids:
            self._on_no_quote(pos, now)
            return None
        self._no_quote_since.pop(pos.entry_intent_id, None)
        if kill:
            return "kill"
        if due:
            return "exit_at"
        bid = quote.bids[-1].price
        if plan.take_profit is not None and bid >= plan.take_profit:
            return "take_profit"
        if plan.stop_loss is not None and bid <= plan.stop_loss:
            return "stop_loss"
        return None

    def _on_no_quote(self, pos: Position, now: datetime) -> None:
        """Count it; warn once per position when it outlasts the grace past kickoff."""
        self.counts["no_quote"] += 1
        entry_id = pos.entry_intent_id
        since = self._no_quote_since.setdefault(entry_id, now)
        market = self._index.context(pos.condition_id)
        kickoff = None if market is None else market.kickoff_at
        anchor = since if kickoff is None else max(since, kickoff)
        if now - anchor > self._quote_grace and entry_id not in self._warned:
            self._warned.add(entry_id)
            self.counts["quote_stale"] += 1
            _log.warning("no quote for %s since %s (entry %s)", pos.token_id, since, entry_id)

    def _exit(self, pos: Position, reason: ExitReason, now: datetime) -> OrderIntent:
        entry = self._entries[pos.entry_intent_id]
        self._attempts[entry.event_id] += 1
        p = entry.payload
        intent = OrderIntent(
            event_id=child_id(entry.event_id, f"exit:{reason}:{self._attempts[entry.event_id]}"),
            ts=now,
            source=Component.WATCHERS,
            causation_id=entry.causation_id,
            payload=OrderIntentPayload(
                purpose="exit",
                reason=reason,
                portfolio=p.portfolio,
                strategy_id=p.strategy_id,
                strategy_version=p.strategy_version,
                token_id=p.token_id,
                condition_id=p.condition_id,
                side=Side.SELL,
                size=pos.shares,
                limit_price=Decimal(0),
                exit_plan=None,
                closes=entry.event_id,
            ),
        )
        self._on_intent(intent)
        self._apply(intent)
        self._emitted.add(intent.event_id)
        self.counts[reason] += 1
        return intent

    def _on_lifecycle(self, event: MarketLifecycleChanged) -> list[EventBase]:
        p = event.payload
        if p.to_state is not LifecycleState.RESOLVED:
            return []
        self._resolved[p.condition_id] = event
        ready = [
            (book, pos)
            for book in self._portfolios.values()
            for pos in book.positions.values()
            if pos.condition_id == p.condition_id and self._in_flight[pos.entry_intent_id] == 0
        ]
        return self._settle(ready, event, event.ts)

    def _settle(
        self,
        positions: list[tuple[Portfolio, Position]],
        resolution: MarketLifecycleChanged,
        ts: datetime,
    ) -> list[EventBase]:
        p = resolution.payload
        out: list[EventBase] = []
        for book, pos in positions:
            payout = _payout(p, pos.token_id)
            if payout is None:
                self.counts["unresolved"] += 1
                _log.warning(
                    "%s resolved %s; %s stays open",
                    p.condition_id,
                    p.resolution_kind,
                    pos.entry_intent_id,
                )
                continue
            out.append(
                PositionSettled(
                    event_id=child_id(pos.entry_intent_id, "settled"),
                    ts=ts,
                    source=Component.WATCHERS,
                    causation_id=resolution.event_id,
                    payload=PositionSettledPayload(
                        portfolio=book.name,
                        entry_intent_id=pos.entry_intent_id,
                        token_id=pos.token_id,
                        condition_id=pos.condition_id,
                        shares=pos.shares,
                        payout=payout,
                    ),
                )
            )
        for settled in out:
            self._apply(settled)
        self.counts["settled"] += len(out)
        return out
