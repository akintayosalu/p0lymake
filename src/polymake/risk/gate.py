"""Risk gate: one ``RiskDecision`` per order intent, from each portfolio's own limits.

Exits are always approved. An entry is blocked by the kill switch, the UTC day's realized
loss or the open-position count (first that applies), else shrunk to the tightest exposure
room (per market, per sport, total; a market of unknown sport skips the sport check) or
blocked when that room is under ``min_shares``. Approved and resized entries count as
pending notional (approved size x limit price) until their fill or rejection, whole on
any fill. A portfolio without its own limits uses ``default``. Pure apart from the
injected ``kill_switch``.

While ``restoring`` (rebuilding from a store), an intent is recorded but not decided and a
stored ``RiskDecision`` is adopted as the fact; otherwise a ``RiskDecision`` (its own echo)
is ignored.

Plan: docs/plans/phase4-paper.md step R1.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from uuid import UUID

from polymake.events.base import EventBase, child_id
from polymake.events.market import MarketDiscovered
from polymake.events.order import OrderFilled, OrderIntent, OrderIntentPayload, OrderRejected
from polymake.events.portfolio import Portfolio
from polymake.events.position import PositionSettled
from polymake.events.primitives import Component, Sport
from polymake.events.risk import RiskDecision, RiskDecisionPayload, RiskReason, RiskVerdict
from polymake.risk.config import PortfolioRisk, RiskLimits

__all__ = ["RiskGate"]

_log = logging.getLogger(__name__)

_CENT = Decimal("0.01")
_ZERO = Decimal(0)


@dataclass(frozen=True)
class _Pending:
    portfolio: str
    condition_id: str
    notional: Decimal


@dataclass(frozen=True)
class _Verdict:
    verdict: RiskVerdict
    size: Decimal
    reasons: tuple[RiskReason, ...] = ()


class RiskGate:
    def __init__(
        self,
        portfolios: Mapping[str, PortfolioRisk],
        *,
        default: PortfolioRisk,
        kill_switch: Callable[[], bool],
    ) -> None:
        self._risk = dict(portfolios)
        self._default = default
        self._kill_switch = kill_switch
        self._books: dict[str, Portfolio] = {}
        self._markets: dict[str, MarketDiscovered] = {}
        self._owner: dict[UUID, str] = {}
        self._pending: dict[UUID, _Pending] = {}
        self._undecided: dict[UUID, OrderIntentPayload] = {}
        """Intents recorded while restoring, until their stored decision."""
        self.restoring = False
        self.counts: Counter[str] = Counter()
        """Decisions by verdict, plus one count per reason given."""

    @property
    def accepts(self) -> tuple[type[EventBase], ...]:
        return (
            OrderIntent,
            RiskDecision,
            OrderFilled,
            OrderRejected,
            PositionSettled,
            MarketDiscovered,
        )

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        if isinstance(event, OrderIntent):
            if self.restoring:
                self._record(event)
                return ()
            return [self._on_intent(event)]
        if isinstance(event, RiskDecision):
            if self.restoring:
                self._adopt(event)
        elif isinstance(event, MarketDiscovered):
            self._markets[event.payload.market.condition_id] = event
            for book in self._books.values():
                book.apply(event)
        elif isinstance(event, OrderFilled | OrderRejected):
            intent_id = event.payload.intent_id
            self._pending.pop(intent_id, None)
            self._undecided.pop(intent_id, None)
            name = self._owner.pop(intent_id, None)
            if name is not None:
                self._books[name].apply(event)
        elif isinstance(event, PositionSettled):
            book = self._books.get(event.payload.portfolio)
            if book is not None:
                book.apply(event)
        return ()

    def _book(self, name: str) -> Portfolio:
        book = self._books.get(name)
        if book is None:
            book = Portfolio(name, self._risk.get(name, self._default).bankroll)
            for market in self._markets.values():
                book.apply(market)
            self._books[name] = book
        return book

    def _record(self, intent: OrderIntent) -> None:
        self._book(intent.payload.portfolio).apply(intent)
        self._owner[intent.event_id] = intent.payload.portfolio
        self._undecided[intent.event_id] = intent.payload

    def _adopt(self, decision: RiskDecision) -> None:
        d = decision.payload
        self._book(d.portfolio).apply(decision)
        intent = self._undecided.pop(d.intent_id, None)
        if intent is None:
            _log.warning("stored risk decision for an unknown intent %s", d.intent_id)
        elif d.verdict == "blocked":
            self._owner.pop(d.intent_id, None)
        elif intent.purpose == "entry":
            self._pending[d.intent_id] = _Pending(
                d.portfolio, intent.condition_id, d.approved_size * intent.limit_price
            )
        self.counts[d.verdict] += 1
        self.counts.update(d.reasons)

    def _sport(self, condition_id: str) -> Sport | None:
        market = self._markets.get(condition_id)
        return None if market is None else market.payload.market.sport

    def _on_intent(self, intent: OrderIntent) -> RiskDecision:
        p = intent.payload
        book = self._book(p.portfolio)
        book.apply(intent)
        limits = self._risk.get(p.portfolio, self._default).limits
        v = (
            _Verdict("approved", p.size)
            if p.purpose == "exit"
            else self._entry(intent, book, limits)
        )
        decision = RiskDecision(
            event_id=child_id(intent.event_id, "risk"),
            ts=intent.ts,
            source=Component.RISK,
            correlation_id=intent.correlation_id,
            causation_id=intent.event_id,
            payload=RiskDecisionPayload(
                intent_id=intent.event_id,
                portfolio=p.portfolio,
                verdict=v.verdict,
                requested_size=p.size,
                approved_size=v.size,
                reasons=v.reasons,
            ),
        )
        book.apply(decision)
        if v.verdict != "blocked":
            self._owner[intent.event_id] = p.portfolio
            if p.purpose == "entry":
                self._pending[intent.event_id] = _Pending(
                    p.portfolio, p.condition_id, v.size * p.limit_price
                )
        self.counts[v.verdict] += 1
        self.counts.update(v.reasons)
        return decision

    def _entry(self, intent: OrderIntent, book: Portfolio, limits: RiskLimits) -> _Verdict:
        p = intent.payload
        pending = [x for x in self._pending.values() if x.portfolio == book.name]
        if self._kill_switch():
            return _blocked("kill_switch")
        if book.realized_on(intent.ts.date()) <= -limits.daily_loss * book.bankroll:
            return _blocked("daily_loss")
        if book.open_count + len(pending) >= limits.max_open:
            return _blocked("open_positions")

        equity = book.equity
        rooms: dict[RiskReason, Decimal] = {
            "per_market": equity * limits.per_market
            - book.exposure(condition_id=p.condition_id)
            - _sum(x for x in pending if x.condition_id == p.condition_id)
        }
        sport = self._sport(p.condition_id)
        if sport is not None:
            rooms["per_sport"] = (
                equity * limits.per_sport
                - book.exposure(sport=sport)
                - _sum(x for x in pending if self._sport(x.condition_id) is sport)
            )
        rooms["total"] = equity * limits.total - book.exposure() - _sum(pending)

        room = min(rooms.values())
        binding: tuple[RiskReason, ...] = tuple(reason for reason, r in rooms.items() if r == room)
        shares = _shares(room, p.limit_price)
        if shares >= p.size:
            return _Verdict("approved", p.size)
        if shares >= limits.min_shares:
            return _Verdict("resized", shares, binding)
        return _Verdict("blocked", _ZERO, binding if room <= 0 else ("min_size",))


def _blocked(reason: RiskReason) -> _Verdict:
    return _Verdict("blocked", _ZERO, (reason,))


def _sum(pending: Iterable[_Pending]) -> Decimal:
    return sum((x.notional for x in pending), _ZERO)


def _shares(room: Decimal, price: Decimal) -> Decimal:
    """Shares (floored to 0.01) that ``room`` USDC buys; a free order fits any room >= 0."""
    if price == 0:
        return Decimal("Infinity") if room >= 0 else _ZERO
    return (room / price).quantize(_CENT, rounding=ROUND_FLOOR)
