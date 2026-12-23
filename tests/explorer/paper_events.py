"""Stored paper events for the explorer's Paper tab tests: one moneyline, one following.

Entry ``n`` has its own signal and entry ids; exits and settlements name the entry they close.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from polymake.events.base import EventBase
from polymake.events.order import (
    ExitPlan,
    FillLevel,
    IntentReason,
    OrderFilled,
    OrderFilledPayload,
    OrderIntent,
    OrderIntentPayload,
)
from polymake.events.position import PositionSettled, PositionSettledPayload
from polymake.events.primitives import Component, Side
from polymake.events.signal import SetRef, SmartFlowSignal, SmartFlowSignalPayload
from polymake.execution.fees import US_TAKER
from polymake.explorer.paper import Limits
from tests.conftest import T0, make_discovered

D = Decimal
H = timedelta(hours=1)
W1 = "0x" + "1" * 40
LIMITS = {"f1": Limits(D(10000), 25)}
DEFAULT = Limits(D(10000), 25)


def signal_id(n: int) -> UUID:
    return UUID(int=10 + 1000 * n)


def entry_id(n: int) -> UUID:
    return UUID(int=11 + 1000 * n)


def us_fee(shares: Decimal, price: Decimal) -> Decimal:
    return US_TAKER.fee((FillLevel(price=price, size=shares),))


def signal(token: str, n: int, at: datetime) -> SmartFlowSignal:
    return SmartFlowSignal(
        event_id=signal_id(n),
        ts=at,
        source=Component.SIGNALS,
        payload=SmartFlowSignalPayload(
            rule_id="follow",
            rule_version="1",
            wallet_set=SetRef(definition_id="sports_pnl", version="1", as_of=T0 - 24 * H),
            wallet=W1,
            wallet_score=D(5),
            wallet_rank=3,
            token_id=token,
            condition_id="0xcond1",
            side=Side.BUY,
            strength=D(1),
            reason="follow",
            trade_at=at,
            trade_vwap=D("0.40"),
            trade_size=D(500),
            seen_at=at,
            following="f1",
        ),
    )


def entry(
    shares: str = "100",
    price: str = "0.40",
    fees: str = "1.67",
    *,
    token: str = "tokA",
    n: int = 0,
    at: datetime = T0 - 3 * H,
) -> list[EventBase]:
    """Signal, entry intent (take-profit 0.70) and its fill."""
    sig = signal(token, n, at)
    intent = OrderIntent(
        event_id=entry_id(n),
        ts=at,
        source=Component.STRATEGY,
        causation_id=sig.event_id,
        payload=OrderIntentPayload(
            purpose="entry",
            reason="entry",
            portfolio="f1",
            strategy_id="fixed",
            strategy_version="2",
            token_id=token,
            condition_id="0xcond1",
            side=Side.BUY,
            size=D(shares),
            limit_price=D("0.42"),
            exit_plan=ExitPlan(exit_at=None, take_profit=D("0.70")),
            closes=None,
        ),
    )
    return [sig, intent, filled(intent.event_id, shares, price, fees, Side.BUY, at, token)]


def filled(
    intent_id: UUID,
    shares: str,
    price: str,
    fees: str,
    side: Side,
    at: datetime,
    token: str = "tokA",
) -> OrderFilled:
    return OrderFilled(
        ts=at,
        source=Component.EXECUTION,
        payload=OrderFilledPayload(
            intent_id=intent_id,
            venue="simulated",
            token_id=token,
            side=side,
            requested_size=D(shares),
            levels=(FillLevel(price=D(price), size=D(shares)),),
            quote_source="own_book",
            fees=D(fees),
        ),
    )


def exit_(
    k: int,
    shares: str,
    price: str,
    fees: str,
    at: datetime,
    reason: IntentReason = "take_profit",
    *,
    token: str = "tokA",
    n: int = 0,
) -> list[EventBase]:
    intent = OrderIntent(
        event_id=UUID(int=100 + k),
        ts=at,
        source=Component.WATCHERS,
        causation_id=signal_id(n),
        payload=OrderIntentPayload(
            purpose="exit",
            reason=reason,
            portfolio="f1",
            strategy_id="fixed",
            strategy_version="2",
            token_id=token,
            condition_id="0xcond1",
            side=Side.SELL,
            size=D(shares),
            limit_price=D(0),
            exit_plan=None,
            closes=entry_id(n),
        ),
    )
    return [intent, filled(intent.event_id, shares, price, fees, Side.SELL, at, token)]


def settled(
    shares: str, payout: str, at: datetime, *, token: str = "tokA", n: int = 0
) -> PositionSettled:
    return PositionSettled(
        ts=at,
        source=Component.WATCHERS,
        payload=PositionSettledPayload(
            portfolio="f1",
            entry_intent_id=entry_id(n),
            token_id=token,
            condition_id="0xcond1",
            shares=D(shares),
            payout=D(payout),
        ),
    )


def market() -> EventBase:
    return make_discovered(ts=T0 - 24 * H)
