"""Signal engine: joins seen wallet orders with the active smart set and runs rules.

Lookahead: a set counts for an order only if ``as_of <= order.at - SET_LAG``, and the
market context a rule sees is what discovery events applied so far say (handlers get
events in ``ts`` order). Every order ends in exactly one disposition per following; an
optional observer sees each one (the explorer derives rule skips this way, as none is stored).

Plan: docs/plans/phase3-signals.md step G1.
"""

from __future__ import annotations

from bisect import bisect_right, insort
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from polymake.contracts.plugins import PluginRef, RuleSkip, SignalRule, SmartTrade
from polymake.events.base import EventBase, child_id
from polymake.events.market import MarketDiscovered, MarketIndex, MarketLifecycleChanged
from polymake.events.primitives import Component
from polymake.events.signal import (
    SetRef,
    SmartFlowSignal,
    SmartFlowSignalPayload,
    WalletTradeSeen,
    WalletTradeSeenPayload,
)
from polymake.events.wallet import SmartWalletSet
from polymake.signals.rules import resolve

__all__ = ["SET_LAG", "Disposition", "Following", "SignalEngine"]

SET_LAG = timedelta(seconds=300)


class Following(BaseModel):
    """One rule run against one smart-wallet set, optionally only its top ``max_rank``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rule: PluginRef
    set_key: tuple[str, str]
    """The set's ``(definition_id, version)``."""
    max_rank: Annotated[int, Field(ge=1, strict=True)] | None = None
    name: str | None = None
    """The following's config name, copied onto its signals (the paper portfolio)."""


@dataclass(frozen=True)
class Disposition:
    """What one following made of one order: ``signal``, ``not_in_set``, ``rank_filtered``,
    ``unknown_market`` or ``rule:<reason>``."""

    following: Following
    order_id: UUID
    disposition: str
    signal_id: UUID | None
    rank: int | None
    """The wallet's rank in the active set; ``None`` when not in it."""


@dataclass(frozen=True)
class _Set:
    ref: SetRef
    members: dict[str, tuple[int, Decimal]]
    """Wallet to (1-based rank, score)."""


class SignalEngine:
    def __init__(
        self,
        followings: Iterable[Following],
        *,
        rules: Callable[[PluginRef], SignalRule] = resolve,
        observer: Callable[[Disposition], None] | None = None,
    ) -> None:
        self._followings = tuple(followings)
        if len(set(self._followings)) != len(self._followings):
            raise ValueError("duplicate following")
        self._rules = {f: rules(f.rule) for f in self._followings}
        self._sets: dict[tuple[str, str], list[_Set]] = {}
        self._markets = MarketIndex()
        self._observer = observer
        self.counts: dict[Following, Counter[str]] = {f: Counter() for f in self._followings}

    @property
    def accepts(self) -> tuple[type[EventBase], ...]:
        return (SmartWalletSet, MarketDiscovered, MarketLifecycleChanged, WalletTradeSeen)

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        if isinstance(event, SmartWalletSet):
            self._add_set(event)
        elif isinstance(event, MarketDiscovered | MarketLifecycleChanged):
            self._markets.apply(event)
        elif isinstance(event, WalletTradeSeen):
            return self._on_order(event)
        return ()

    def _add_set(self, event: SmartWalletSet) -> None:
        p = event.payload
        ref = SetRef(definition_id=p.definition_id, version=p.version, as_of=p.as_of)
        members = {w.wallet: (i, w.score) for i, w in enumerate(p.wallets, start=1)}
        history = self._sets.setdefault((p.definition_id, p.version), [])
        insort(history, _Set(ref, members), key=lambda s: s.ref.as_of)

    def _active_set(self, key: tuple[str, str], order: WalletTradeSeenPayload) -> _Set | None:
        history = self._sets.get(key, [])
        i = bisect_right(history, order.at - SET_LAG, key=lambda s: s.ref.as_of)
        return history[i - 1] if i else None

    def _on_order(self, event: WalletTradeSeen) -> list[EventBase]:
        out: list[EventBase] = []
        seen: list[Disposition] = []
        for f in self._followings:
            disposition, rank, signal = self._evaluate(f, event)
            self.counts[f][disposition] += 1
            if signal is not None:
                out.append(signal)
            sid = None if signal is None else signal.event_id
            seen.append(Disposition(f, event.event_id, disposition, sid, rank))
        if self._observer is not None:  # after every following, so it cannot cut one short
            for d in seen:
                self._observer(d)
        return out

    def _evaluate(
        self, f: Following, event: WalletTradeSeen
    ) -> tuple[str, int | None, SmartFlowSignal | None]:
        order = event.payload
        active = self._active_set(f.set_key, order)
        member = None if active is None else active.members.get(order.wallet)
        if active is None or member is None:
            return "not_in_set", None, None
        rank, score = member
        if f.max_rank is not None and rank > f.max_rank:
            return "rank_filtered", rank, None
        market = self._markets.context(order.condition_id)
        if market is None:
            return "unknown_market", rank, None
        rule = self._rules[f]
        trade = SmartTrade(order=order, set_ref=active.ref, score=score, rank=rank, market=market)
        result = rule.evaluate(trade)
        if isinstance(result, RuleSkip):
            return f"rule:{result.reason}", rank, None
        payload = SmartFlowSignalPayload(
            rule_id=rule.definition_id,
            rule_version=rule.version,
            wallet_set=active.ref,
            wallet=order.wallet,
            wallet_score=score,
            wallet_rank=rank,
            token_id=result.token_id,
            condition_id=order.condition_id,
            side=result.side,
            strength=result.strength,
            reason=result.reason,
            trade_at=order.at,
            trade_vwap=order.vwap,
            trade_size=order.size,
            seen_at=order.seen_at,
            following=f.name,
        )
        signal = SmartFlowSignal(
            event_id=child_id(
                event.event_id,
                f"signal:{rule.definition_id}@{rule.version}:{active.ref.definition_id}"
                f"@{active.ref.version}:{active.ref.as_of.isoformat()}:top{f.max_rank or 'all'}",
            ),
            ts=order.seen_at,
            source=Component.SIGNALS,
            correlation_id=event.correlation_id,
            causation_id=event.event_id,
            payload=payload,
        )
        return "signal", rank, signal
