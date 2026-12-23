"""Strategy engine: turns smart-flow signals into entry intents, sized from portfolio equity.

At most one open or pending position per (portfolio, token) for the whole run; only an
entry's rejection or a blocked risk decision frees it. The market context is the
``MarketIndex`` as applied so far, so replay in ``ts`` order cannot look ahead. Equity comes
from a ``Portfolio`` per portfolio name, folded from the order, risk and settlement events
seen (re-applying an intent before its fill is harmless). Every intent's ``causation_id`` is
the signal's event id. With ``schedule_exits`` the engine emits the exit at the plan's
``exit_at`` after an entry fill (the Phase 3 backtest); without it, watchers own all exits.

Plans: docs/plans/phase3-signals.md step T1, docs/plans/phase4-paper.md step S1.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal
from uuid import UUID

from polymake.contracts.plugins import PluginRef, RuleSkip
from polymake.events.base import EventBase, child_id
from polymake.events.market import MarketDiscovered, MarketIndex, MarketLifecycleChanged
from polymake.events.order import (
    OrderFilled,
    OrderIntent,
    OrderIntentPayload,
    OrderRejected,
)
from polymake.events.portfolio import Portfolio
from polymake.events.position import PositionSettled
from polymake.events.primitives import Component, Side
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal
from polymake.strategy import resolve
from polymake.strategy.config import ExitRules

__all__ = ["DEFAULT_PORTFOLIO", "StrategyEngine"]

DEFAULT_PORTFOLIO = "default"
"""Portfolio of a signal without a following name (signals stored before Phase 4)."""


def _frees_entry(event: OrderRejected | RiskDecision) -> bool:
    return isinstance(event, OrderRejected) or event.payload.verdict == "blocked"


class StrategyEngine:
    def __init__(
        self,
        ref: PluginRef,
        *,
        bankrolls: Mapping[str, Decimal] | None = None,
        default_bankroll: Decimal = Decimal(10000),
        exit_rules: Mapping[str, ExitRules] | None = None,
        schedule_exits: bool = True,
    ) -> None:
        self._strategy = resolve(ref)
        self._bankrolls = dict(bankrolls or {})
        self._default_bankroll = default_bankroll
        self._exit_rules = dict(exit_rules or {})
        self._schedule_exits = schedule_exits
        self._index = MarketIndex()
        self._portfolios: dict[str, Portfolio] = {}
        self._held: set[tuple[str, str]] = set()
        self._pending: dict[UUID, OrderIntent] = {}
        self.counts: Counter[str] = Counter()
        """Signals by disposition: ``intent``, ``held``, ``unknown_market`` or a skip reason."""

    @property
    def accepts(self) -> tuple[type[EventBase], ...]:
        return (
            SmartFlowSignal,
            MarketDiscovered,
            MarketLifecycleChanged,
            OrderIntent,
            RiskDecision,
            OrderFilled,
            OrderRejected,
            PositionSettled,
        )

    def portfolio(self, name: str) -> Portfolio:
        if name not in self._portfolios:
            bankroll = self._bankrolls.get(name, self._default_bankroll)
            self._portfolios[name] = Portfolio(name, bankroll)
        return self._portfolios[name]

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        if isinstance(event, SmartFlowSignal):
            return self._on_signal(event)
        if isinstance(event, OrderIntent):
            self.portfolio(event.payload.portfolio)
            if event.payload.purpose == "entry":
                # hold what any entry claims (a stored one on restore), whatever we would decide now
                self._held.add((event.payload.portfolio, event.payload.token_id))
                self._pending.setdefault(event.event_id, event)
        for book in self._portfolios.values():
            book.apply(event)
        if isinstance(event, MarketDiscovered | MarketLifecycleChanged):
            self._index.apply(event)
        elif isinstance(event, OrderFilled):
            return self._on_fill(event)
        elif isinstance(event, OrderRejected | RiskDecision) and _frees_entry(event):
            self._release(event.payload.intent_id)
        return ()

    def _release(self, intent_id: UUID) -> None:
        entry = self._pending.pop(intent_id, None)
        if entry is not None:
            self._held.discard((entry.payload.portfolio, entry.payload.token_id))

    def _on_signal(self, event: SmartFlowSignal) -> list[EventBase]:
        sig = event.payload
        name = sig.following or DEFAULT_PORTFOLIO
        if (name, sig.token_id) in self._held:
            self.counts["held"] += 1
            return []
        market = self._index.context(sig.condition_id)
        if market is None:
            self.counts["unknown_market"] += 1
            return []
        book = self.portfolio(name)
        order = self._strategy.entry(sig, market, book.equity)
        if isinstance(order, RuleSkip):
            self.counts[order.reason] += 1
            return []
        plan = order.exit_plan
        rules = self._exit_rules.get(name)
        if rules is not None:
            plan = rules.overlay(plan, order.limit_price)
        intent = OrderIntent(
            event_id=child_id(
                event.event_id, f"entry:{self._strategy.definition_id}@{self._strategy.version}"
            ),
            ts=event.ts,
            source=Component.STRATEGY,
            causation_id=event.event_id,
            payload=OrderIntentPayload(
                purpose="entry",
                reason="entry",
                portfolio=name,
                strategy_id=self._strategy.definition_id,
                strategy_version=self._strategy.version,
                token_id=sig.token_id,
                condition_id=sig.condition_id,
                side=sig.side,
                size=order.size,
                limit_price=order.limit_price,
                exit_plan=plan,
                closes=None,
            ),
        )
        book.apply(intent)
        self._held.add((name, sig.token_id))
        self._pending[intent.event_id] = intent
        self.counts["intent"] += 1
        return [intent]

    def _on_fill(self, event: OrderFilled) -> list[EventBase]:
        entry = self._pending.pop(event.payload.intent_id, None)
        if entry is None or not self._schedule_exits:
            return []
        p = entry.payload
        if p.exit_plan is None or p.exit_plan.exit_at is None:
            return []
        exit_ = OrderIntent(
            event_id=child_id(entry.event_id, "exit"),
            ts=max(p.exit_plan.exit_at, event.ts),
            source=Component.STRATEGY,
            causation_id=entry.causation_id,
            payload=OrderIntentPayload(
                purpose="exit",
                reason="exit_at",
                portfolio=p.portfolio,
                strategy_id=p.strategy_id,
                strategy_version=p.strategy_version,
                token_id=p.token_id,
                condition_id=p.condition_id,
                side=Side.SELL,
                size=event.payload.filled_size,
                limit_price=Decimal(0),
                exit_plan=None,
                closes=entry.event_id,
            ),
        )
        self.portfolio(p.portfolio).apply(exit_)
        return [exit_]
