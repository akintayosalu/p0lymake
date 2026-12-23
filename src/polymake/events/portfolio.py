"""Paper portfolio: a pure fold over intent, risk, fill, settlement and market events.

One instance per portfolio name; other portfolios' events are ignored. A fill counts only
if its intent was applied first, and only once: the intent is forgotten when it is filled,
rejected or blocked. At most one open position per token. Entry fees join a position's
basis and are released pro rata as shares are sold; settlement closes every share held.
Exposure is the price paid for open shares (fees excluded); equity is the bankroll plus
realized P&L, so open positions are marked at cost. Realized P&L is booked on the UTC day of
the closing event.

The fold never raises on events it cannot reconcile (it is rebuilt from an append-only
store at startup): it applies what it safely can and records the event in ``anomalies``.

Plan: docs/plans/phase4-paper.md section 2.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered
from polymake.events.order import (
    ExitPlan,
    OrderFilled,
    OrderIntent,
    OrderIntentPayload,
    OrderRejected,
)
from polymake.events.position import PositionSettled
from polymake.events.primitives import Sport
from polymake.events.risk import RiskDecision

__all__ = ["Portfolio", "Position"]

_ZERO = Decimal(0)


@dataclass(frozen=True)
class Position:
    entry_intent_id: UUID
    token_id: str
    condition_id: str
    shares: Decimal
    cost: Decimal
    """Price paid for the open shares, fees excluded."""
    fees: Decimal
    """Entry fees on the open shares."""
    exit_plan: ExitPlan
    opened_at: datetime

    @property
    def basis(self) -> Decimal:
        return self.cost + self.fees

    def less(self, shares: Decimal) -> tuple[Position, Decimal]:
        """This position with ``shares`` (at most all held) fewer, and the basis they carried."""
        left = self.shares - min(shares, self.shares)
        if left == 0:
            return replace(self, shares=_ZERO, cost=_ZERO, fees=_ZERO), self.basis
        cost = self.cost * left / self.shares
        fees = self.fees * left / self.shares
        return replace(self, shares=left, cost=cost, fees=fees), self.basis - cost - fees


class Portfolio:
    def __init__(self, name: str, bankroll: Decimal) -> None:
        self.name = name
        self.bankroll = bankroll
        self._intents: dict[UUID, OrderIntentPayload] = {}
        self._positions: dict[str, Position] = {}
        self._sport: dict[str, Sport] = {}
        self._by_day: defaultdict[date, Decimal] = defaultdict(Decimal)
        self.realized = _ZERO
        self.fees_paid = _ZERO
        self.anomalies: list[str] = []

    @property
    def positions(self) -> Mapping[str, Position]:
        return self._positions

    @property
    def equity(self) -> Decimal:
        return self.bankroll + self.realized

    @property
    def open_count(self) -> int:
        return len(self._positions)

    def realized_on(self, day: date) -> Decimal:
        return self._by_day.get(day, _ZERO)

    def sport_of(self, condition_id: str) -> Sport | None:
        return self._sport.get(condition_id)

    def exposure(self, *, condition_id: str | None = None, sport: Sport | None = None) -> Decimal:
        """Price paid for open shares, optionally only one market's or one sport's."""
        return sum(
            (
                p.cost
                for p in self._positions.values()
                if (condition_id is None or p.condition_id == condition_id)
                and (sport is None or self._sport.get(p.condition_id) is sport)
            ),
            _ZERO,
        )

    def apply(self, event: EventBase) -> None:
        if isinstance(event, MarketDiscovered):
            m = event.payload.market
            self._sport[m.condition_id] = m.sport
        elif isinstance(event, OrderIntent):
            if event.payload.portfolio == self.name:
                self._intents[event.event_id] = event.payload
        elif isinstance(event, RiskDecision):
            if event.payload.verdict == "blocked":
                self._intents.pop(event.payload.intent_id, None)
        elif isinstance(event, OrderRejected):
            self._intents.pop(event.payload.intent_id, None)
        elif isinstance(event, OrderFilled):
            intent = self._intents.pop(event.payload.intent_id, None)
            if intent is not None:
                self._on_fill(event, intent)
        elif isinstance(event, PositionSettled) and event.payload.portfolio == self.name:
            self._on_settled(event)

    def _on_fill(self, event: OrderFilled, intent: OrderIntentPayload) -> None:
        fill = event.payload
        self.fees_paid += fill.fees
        if intent.purpose == "exit":
            self._on_exit(event, intent)
            return
        if intent.exit_plan is None:  # the intent validator forbids this
            raise ValueError("entry intent without an exit plan")
        old = self._positions.get(intent.token_id)
        if old is not None:
            self.anomalies.append(f"{event.event_id}: second entry on {intent.token_id}, merged")
        self._positions[intent.token_id] = Position(
            entry_intent_id=fill.intent_id if old is None else old.entry_intent_id,
            token_id=intent.token_id,
            condition_id=intent.condition_id,
            shares=fill.filled_size + (old.shares if old else _ZERO),
            cost=fill.notional + (old.cost if old else _ZERO),
            fees=fill.fees + (old.fees if old else _ZERO),
            exit_plan=intent.exit_plan if old is None else old.exit_plan,
            opened_at=event.ts if old is None else old.opened_at,
        )

    def _on_exit(self, event: OrderFilled, intent: OrderIntentPayload) -> None:
        fill = event.payload
        held = self._positions.get(intent.token_id)
        if held is None:
            self.anomalies.append(f"{event.event_id}: exit fill on {intent.token_id}, none held")
            return
        if fill.filled_size > held.shares:
            self.anomalies.append(
                f"{event.event_id}: sold {fill.filled_size} of {held.shares} {intent.token_id}"
            )
        pos, released = held.less(fill.filled_size)
        self._close(pos, fill.notional - fill.fees - released, event.ts)

    def _on_settled(self, event: PositionSettled) -> None:
        p = event.payload
        held = self._positions.get(p.token_id)
        if held is None:
            self.anomalies.append(f"{event.event_id}: settlement of {p.token_id}, none held")
            return
        if p.shares != held.shares:
            self.anomalies.append(
                f"{event.event_id}: settled {p.shares} of {held.shares} {p.token_id}; closed all"
            )
        pos, released = held.less(held.shares)
        self._close(pos, held.shares * p.payout - released, event.ts)

    def _close(self, pos: Position, pnl: Decimal, at: datetime) -> None:
        self.realized += pnl
        self._by_day[at.date()] += pnl
        if pos.shares == 0:
            del self._positions[pos.token_id]
        else:
            self._positions[pos.token_id] = pos
