"""Strategy engine: turns smart-flow signals into entry intents and entry fills into exits.

At most one open or pending position per token for the whole run; only an entry
rejection frees a token. The market context is the ``MarketIndex`` as applied so far,
so replay in ``ts`` order cannot look ahead. Every intent's ``causation_id`` is the
signal's event id.

Plan: docs/plans/phase3-signals.md step T1.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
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
from polymake.events.primitives import Component, Side
from polymake.events.signal import SmartFlowSignal
from polymake.strategy import resolve

__all__ = ["DEFAULT_PORTFOLIO", "StrategyEngine"]

DEFAULT_PORTFOLIO = "default"
"""Portfolio of a signal without a following name (signals stored before Phase 4)."""


class StrategyEngine:
    def __init__(self, ref: PluginRef) -> None:
        self._strategy = resolve(ref)
        self._index = MarketIndex()
        self._held: set[str] = set()
        self._pending: dict[UUID, OrderIntent] = {}
        self.counts: Counter[str] = Counter()
        """Signals by disposition: ``intent``, ``held``, ``unknown_market`` or a skip reason."""

    @property
    def accepts(self) -> tuple[type[EventBase], ...]:
        return (
            SmartFlowSignal,
            MarketDiscovered,
            MarketLifecycleChanged,
            OrderFilled,
            OrderRejected,
        )

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        if isinstance(event, MarketDiscovered | MarketLifecycleChanged):
            self._index.apply(event)
        elif isinstance(event, SmartFlowSignal):
            return self._on_signal(event)
        elif isinstance(event, OrderFilled):
            return self._on_fill(event)
        elif isinstance(event, OrderRejected):
            entry = self._pending.pop(event.payload.intent_id, None)
            if entry is not None:
                self._held.discard(entry.payload.token_id)
        return ()

    def _on_signal(self, event: SmartFlowSignal) -> list[EventBase]:
        sig = event.payload
        if sig.token_id in self._held:
            self.counts["held"] += 1
            return []
        market = self._index.context(sig.condition_id)
        if market is None:
            self.counts["unknown_market"] += 1
            return []
        order = self._strategy.entry(sig, market)
        if isinstance(order, RuleSkip):
            self.counts[order.reason] += 1
            return []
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
                portfolio=sig.following or DEFAULT_PORTFOLIO,
                strategy_id=self._strategy.definition_id,
                strategy_version=self._strategy.version,
                token_id=sig.token_id,
                condition_id=sig.condition_id,
                side=sig.side,
                size=order.size,
                limit_price=order.limit_price,
                exit_plan=order.exit_plan,
                closes=None,
            ),
        )
        self._held.add(sig.token_id)
        self._pending[intent.event_id] = intent
        self.counts["intent"] += 1
        return [intent]

    def _on_fill(self, event: OrderFilled) -> list[EventBase]:
        entry = self._pending.pop(event.payload.intent_id, None)
        if entry is None:
            return []
        p = entry.payload
        if p.exit_plan is None or p.exit_plan.exit_at is None:
            return []
        return [
            OrderIntent(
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
        ]
