"""Stored paper events for the explorer's paper and strategy tests: one moneyline.

Entry ``n`` has its own signal and entry ids; exits and settlements name the entry they close.
Portfolio ``f1`` follows ``follow@1`` on ``sports_pnl@1``; ``FOLLOWINGS`` adds two more.
For the Signals tab: ``order`` is a seen wallet order, ``stored_run`` adds the signals a paper
run's engine stores after each one, and ``chain`` what followed one signal.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from polymake.contracts.plugins import PluginRef
from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered
from polymake.events.order import (
    ExitPlan,
    FillLevel,
    IntentReason,
    OrderFilled,
    OrderFilledPayload,
    OrderIntent,
    OrderIntentPayload,
    OrderRejected,
    OrderRejectedPayload,
)
from polymake.events.position import PositionSettled, PositionSettledPayload
from polymake.events.primitives import Component, Side
from polymake.events.risk import RiskDecision, RiskDecisionPayload, RiskReason, RiskVerdict
from polymake.events.signal import (
    SetRef,
    SmartFlowSignal,
    SmartFlowSignalPayload,
    WalletTradeSeen,
    WalletTradeSeenPayload,
)
from polymake.events.wallet import SmartWalletSet, SmartWalletSetPayload, WalletScore, WalletTrade
from polymake.execution.fees import US_TAKER
from polymake.explorer.paper import Limits
from polymake.signals.engine import Following, SignalEngine
from tests.conftest import T0, make_discovered

D = Decimal
H = timedelta(hours=1)
W1 = "0x" + "1" * 40
LIMITS = {"f1": Limits(D(10000), 25)}
DEFAULT = Limits(D(10000), 25)


def _following(name: str, rule: str, scorer: str, max_rank: int | None) -> dict[str, object]:
    sid, sv = scorer.split("@")
    return {
        "name": name,
        "rule": {"definition_id": "follow", "version": rule},
        "set": {"definition_id": sid, "version": sv},
        **({} if max_rank is None else {"max_rank": max_rank}),
    }


FOLLOWINGS = [
    _following("f1", "1", "sports_pnl@1", None),
    _following("follow1-pnl2-top20", "1", "sports_pnl@2", 20),
    _following("follow2-pnl1-all", "2", "sports_pnl@1", None),
]
"""Paper config ``followings``, in config order."""


def smart_set(n: int, *, version: str = "1", as_of: datetime = T0 - 24 * H) -> SmartWalletSet:
    """A stored ``sports_pnl`` set of ``n`` wallets."""
    wallets = tuple(
        WalletScore(wallet=f"0x{i:040x}", score=D(n - i), n_markets=30, capped=False)
        for i in range(n)
    )
    payload = SmartWalletSetPayload(
        definition_id="sports_pnl", version=version, as_of=as_of, candidates=n, wallets=wallets
    )
    return SmartWalletSet(ts=as_of, source=Component.WALLETS, payload=payload)


def signal_id(n: int) -> UUID:
    return UUID(int=10 + 1000 * n)


def entry_id(n: int) -> UUID:
    return UUID(int=11 + 1000 * n)


def us_fee(shares: Decimal, price: Decimal) -> Decimal:
    return US_TAKER.fee((FillLevel(price=price, size=shares),))


def signal(token: str, n: int, at: datetime, following: str = "f1") -> SmartFlowSignal:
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
            following=following,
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
    portfolio: str = "f1",
) -> list[EventBase]:
    """Signal, entry intent (take-profit 0.70) and its fill."""
    sig = signal(token, n, at, portfolio)
    intent = OrderIntent(
        event_id=entry_id(n),
        ts=at,
        source=Component.STRATEGY,
        causation_id=sig.event_id,
        payload=OrderIntentPayload(
            purpose="entry",
            reason="entry",
            portfolio=portfolio,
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
    portfolio: str = "f1",
) -> list[EventBase]:
    intent = OrderIntent(
        event_id=UUID(int=100 + k),
        ts=at,
        source=Component.WATCHERS,
        causation_id=signal_id(n),
        payload=OrderIntentPayload(
            purpose="exit",
            reason=reason,
            portfolio=portfolio,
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
    shares: str,
    payout: str,
    at: datetime,
    *,
    token: str = "tokA",
    n: int = 0,
    portfolio: str = "f1",
) -> PositionSettled:
    return PositionSettled(
        ts=at,
        source=Component.WATCHERS,
        payload=PositionSettledPayload(
            portfolio=portfolio,
            entry_intent_id=entry_id(n),
            token_id=token,
            condition_id="0xcond1",
            shares=D(shares),
            payout=D(payout),
        ),
    )


def market() -> EventBase:
    return make_discovered(ts=T0 - 24 * H)


# --- the Signals tab ------------------------------------------------------------------------

F1 = Following(
    rule=PluginRef(kind="signal_rule", definition_id="follow", version="1"),
    set_key=("sports_pnl", "1"),
    name="f1",
)


def wallet(i: int) -> str:
    """The wallet at rank ``i + 1`` of ``smart_set``."""
    return f"0x{i:040x}"


def moneyline() -> MarketDiscovered:
    """``market()`` as a moneyline (kickoff T0), so the follow rules look at its orders."""
    d = make_discovered(ts=T0 - 24 * H)
    info = d.payload.market.model_copy(update={"sports_market_type": "moneyline"})
    return d.model_copy(update={"payload": d.payload.model_copy(update={"market": info})})


def order(
    n: int,
    who: str = wallet(0),
    *,
    token: str = "tokA",
    side: Side = Side.BUY,
    price: str = "0.40",
    size: str = "100",
    seen: datetime = T0 - H,
    cid: str = "0xcond1",
    slug: str = "epl-ars-che-2026-11-27",
) -> WalletTradeSeen:
    """A wallet's order, filled 2 min before we saw it."""
    fill = WalletTrade(
        token_id=token,
        condition_id=cid,
        outcome_index=0 if token == "tokA" else 1,
        side=side,
        price=D(price),
        size=D(size),
        at=seen - 2 * timedelta(minutes=1),
        event_slug=slug,
        tx_hash=f"0x{n:064x}",
    )
    payload = WalletTradeSeenPayload(wallet=who, fills=(fill,), seen_at=seen)
    return WalletTradeSeen(
        event_id=UUID(int=50_000 + n), ts=seen, source=Component.WALLETS, payload=payload
    )


Then = Callable[[SmartFlowSignal], list[EventBase]]


async def stored_run(
    inputs: Sequence[EventBase],
    followings: tuple[Following, ...] = (F1,),
    then: Mapping[int, Then] | None = None,
) -> list[EventBase]:
    """The inputs, each followed by the signals a paper run's own engine stored for it and,
    for the signal of ``order(n)``, ``then[n](signal)``."""
    engine = SignalEngine(followings)
    out: list[EventBase] = []
    for e in inputs:
        out.append(e)
        if not isinstance(e, engine.accepts):
            continue
        for sig in await engine.handle(e):
            out.append(sig)
            n = -1 if sig.causation_id is None else sig.causation_id.int - 50_000
            if isinstance(sig, SmartFlowSignal) and then and n in then:
                out.extend(then[n](sig))
    return out


def chain(
    sig: EventBase,
    n: int,
    verdict: RiskVerdict = "approved",
    reasons: tuple[RiskReason, ...] = (),
    *,
    rejected: Literal["no_book", "no_liquidity"] | None = None,
    shares: str = "100",
) -> list[EventBase]:
    """``sig``'s entry intent ``n`` (100 shares), its risk decision, then a fill or rejection."""
    if not isinstance(sig, SmartFlowSignal):
        raise TypeError("not a signal")
    p = sig.payload
    intent = OrderIntent(
        event_id=entry_id(n),
        ts=sig.ts,
        source=Component.STRATEGY,
        causation_id=sig.event_id,
        payload=OrderIntentPayload(
            purpose="entry",
            reason="entry",
            portfolio=p.following or "f1",
            strategy_id="fixed",
            strategy_version="2",
            token_id=p.token_id,
            condition_id=p.condition_id,
            side=Side.BUY,
            size=D(100),
            limit_price=D("0.42"),
            exit_plan=ExitPlan(exit_at=None),
            closes=None,
        ),
    )
    approved = {"approved": D(100), "resized": D(shares), "blocked": D(0)}[verdict]
    decision = RiskDecision(
        ts=sig.ts,
        source=Component.RISK,
        payload=RiskDecisionPayload(
            intent_id=intent.event_id,
            portfolio=intent.payload.portfolio,
            verdict=verdict,
            requested_size=D(100),
            approved_size=approved,
            reasons=reasons,
        ),
    )
    if verdict == "blocked":
        return [intent, decision]
    if rejected is not None:
        payload = OrderRejectedPayload(
            intent_id=intent.event_id, venue="simulated", token_id=p.token_id, reason=rejected
        )
        rejection = OrderRejected(ts=sig.ts, source=Component.EXECUTION, payload=payload)
        return [intent, decision, rejection]
    fill = filled(intent.event_id, str(approved), "0.40", "0", Side.BUY, sig.ts, p.token_id)
    return [intent, decision, fill]


def rejected(token: str, n: int, at: datetime, portfolio: str = "f1") -> list[EventBase]:
    """A signal and entry intent the venue rejected (no fill)."""
    sig, intent, _ = entry(token=token, n=n, at=at, portfolio=portfolio)
    return [
        sig,
        intent,
        OrderRejected(
            ts=at,
            source=Component.EXECUTION,
            payload=OrderRejectedPayload(
                intent_id=intent.event_id, venue="simulated", token_id=token, reason="no_book"
            ),
        ),
    ]


def seen(wallet: str, at: datetime, token: str = "tokA") -> WalletTradeSeen:
    trade = WalletTrade(
        token_id=token,
        condition_id="0xcond1",
        outcome_index=0,
        side=Side.BUY,
        price=D("0.40"),
        size=D(100),
        at=at,
        event_slug="epl-ars-che",
        tx_hash=f"0x{at.timestamp():.0f}",
    )
    payload = WalletTradeSeenPayload(wallet=wallet, fills=(trade,), seen_at=at)
    return WalletTradeSeen(ts=at, source=Component.WALLETS, payload=payload)


def set_with(wallet: str, rank: int, version: str = "1") -> SmartWalletSet:
    """``smart_set(30)`` with ``wallet`` at ``rank``."""
    s = smart_set(30, version=version)
    wallets = list(s.payload.wallets)
    score = wallets[rank - 1].score
    wallets[rank - 1] = WalletScore(wallet=wallet, score=score, n_markets=40, capped=False)
    payload = s.payload.model_copy(update={"wallets": tuple(wallets)})
    return SmartWalletSet(ts=s.ts, source=s.source, payload=payload)
