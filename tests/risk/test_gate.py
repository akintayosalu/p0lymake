"""Risk gate: verdicts, binding limits, pending notional and per-portfolio limits."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from polymake.events.base import EventBase, child_id
from polymake.events.market import (
    MarketDiscovered,
    MarketDiscoveredPayload,
    MarketInfo,
    OutcomeToken,
)
from polymake.events.order import (
    ExitPlan,
    FillLevel,
    OrderFilled,
    OrderFilledPayload,
    OrderIntent,
    OrderIntentPayload,
    OrderRejected,
    OrderRejectedPayload,
)
from polymake.events.position import PositionSettled, PositionSettledPayload
from polymake.events.primitives import Component, Side, Sport
from polymake.events.risk import RiskDecision, RiskDecisionPayload, RiskReason, RiskVerdict
from polymake.risk.config import PortfolioRisk, RiskLimits
from polymake.risk.gate import RiskGate
from tests.conftest import T0

D = Decimal
DEFAULT = RiskLimits()
OPEN = RiskLimits(per_market=D(1), per_sport=D(1), total=D(1))
"""No exposure limit binds below the whole bankroll."""


def market(cond: str = "c1", sport: Sport = Sport.SOCCER) -> MarketDiscovered:
    return MarketDiscovered(
        ts=T0,
        source=Component.DISCOVERY,
        payload=MarketDiscoveredPayload(
            market=MarketInfo(
                market_id=cond,
                condition_id=cond,
                slug=None,
                question="?",
                sport=sport,
                outcomes=(OutcomeToken(token_id=f"{cond}-yes", outcome="Yes"),),
                game_start_at=None,
                liquidity=None,
                event_slug=None,
                accepting_orders=True,
            )
        ),
    )


def entry(
    n: int,
    size: str,
    price: str = "0.50",
    *,
    cond: str = "c1",
    portfolio: str = "p1",
    ts: datetime = T0,
) -> OrderIntent:
    return OrderIntent(
        event_id=UUID(int=n),
        ts=ts,
        source=Component.STRATEGY,
        payload=OrderIntentPayload(
            purpose="entry",
            reason="entry",
            portfolio=portfolio,
            strategy_id="fixed",
            strategy_version="2",
            token_id=f"tok{n}",
            condition_id=cond,
            side=Side.BUY,
            size=D(size),
            limit_price=D(price),
            exit_plan=ExitPlan(exit_at=None),
            closes=None,
        ),
    )


def exit_of(e: OrderIntent, n: int) -> OrderIntent:
    p = e.payload
    return OrderIntent(
        event_id=UUID(int=n),
        ts=e.ts,
        source=Component.WATCHERS,
        payload=p.model_copy(
            update={
                "purpose": "exit",
                "reason": "kill",
                "side": Side.SELL,
                "limit_price": D(0),
                "exit_plan": None,
                "closes": e.event_id,
            }
        ),
    )


def fill(e: OrderIntent, size: str | None = None, price: str | None = None) -> OrderFilled:
    p = e.payload
    return OrderFilled(
        ts=e.ts,
        source=Component.EXECUTION,
        payload=OrderFilledPayload(
            intent_id=e.event_id,
            venue="simulated",
            token_id=p.token_id,
            side=p.side,
            requested_size=p.size,
            levels=(
                FillLevel(
                    price=D(price) if price else p.limit_price,
                    size=D(size) if size else p.size,
                ),
            ),
            quote_source="own_book",
        ),
    )


def rejected(e: OrderIntent) -> OrderRejected:
    return OrderRejected(
        ts=e.ts,
        source=Component.EXECUTION,
        payload=OrderRejectedPayload(
            intent_id=e.event_id, venue="simulated", token_id=e.payload.token_id, reason="no_book"
        ),
    )


def settled(e: OrderIntent, payout: str, ts: datetime = T0) -> PositionSettled:
    p = e.payload
    return PositionSettled(
        ts=ts,
        source=Component.WATCHERS,
        payload=PositionSettledPayload(
            portfolio=p.portfolio,
            entry_intent_id=e.event_id,
            token_id=p.token_id,
            condition_id=p.condition_id,
            shares=p.size,
            payout=D(payout),
        ),
    )


def gate(
    limits: RiskLimits = DEFAULT,
    *,
    kill: bool = False,
    portfolios: Mapping[str, PortfolioRisk] | None = None,
) -> RiskGate:
    return RiskGate(
        {"p1": PortfolioRisk(limits=limits)} if portfolios is None else portfolios,
        default=PortfolioRisk(),
        kill_switch=lambda: kill,
    )


async def decide(g: RiskGate, *events: EventBase) -> RiskDecision:
    """Feed ``events`` in order and return the decision on the last one (an intent)."""
    out: list[EventBase] = []
    for e in events:
        out = list(await g.handle(e))
    assert len(out) == 1 and isinstance(out[0], RiskDecision)
    return out[0]


def verdict(d: RiskDecision) -> tuple[str, Decimal, tuple[str, ...]]:
    return d.payload.verdict, d.payload.approved_size, d.payload.reasons


async def test_entry_within_limits_is_approved() -> None:
    e = entry(1, "100")
    d = await decide(gate(), market(), e)
    assert verdict(d) == ("approved", D(100), ())
    assert (d.ts, d.source, d.causation_id, d.event_id) == (
        e.ts,
        Component.RISK,
        e.event_id,
        child_id(e.event_id, "risk"),
    )
    assert (d.payload.intent_id, d.payload.portfolio, d.payload.requested_size) == (
        e.event_id,
        "p1",
        D(100),
    )


# Bankroll 10_000. Default limits: per market 300, per sport 2_500, total 5_000 USDC.
@pytest.mark.parametrize(
    ("limits", "events", "expected"),
    [
        # 300 / 0.70 = 428.571... floored to the cent
        (DEFAULT, [market(), entry(9, "1000", "0.70")], ("428.57", ("per_market",))),
        (
            RiskLimits(per_market=D(1), per_sport=D("0.02"), total=D(1)),
            [market(), entry(9, "1000")],
            ("400", ("per_sport",)),
        ),
        (
            RiskLimits(per_market=D(1), per_sport=D(1), total=D("0.01")),
            [market(), entry(9, "1000")],
            ("200", ("total",)),
        ),
        (
            RiskLimits(per_market=D("0.02"), per_sport=D("0.02"), total=D(1)),
            [market(), entry(9, "1000")],
            ("400", ("per_market", "per_sport")),
        ),
        # unknown sport: the per-sport check is skipped
        (
            RiskLimits(per_sport=D(0)),
            [entry(9, "1000", cond="c9")],
            ("600", ("per_market",)),
        ),
        # 300 - 100 open - 50 pending in the market leaves 150
        (
            DEFAULT,
            [market(), entry(1, "200"), fill(entry(1, "200")), entry(2, "100"), entry(9, "1000")],
            ("300", ("per_market",)),
        ),
        # 300 of NBA exposure leaves soccer's 400 sport room whole but total only 200
        (
            RiskLimits(per_market=D(1), per_sport=D("0.04"), total=D("0.05")),
            [
                market(),
                market("c2", Sport.NBA),
                entry(1, "600", cond="c2"),
                fill(entry(1, "600", cond="c2")),
                entry(9, "1000"),
            ],
            ("400", ("total",)),
        ),
    ],
)
async def test_entry_shrinks_to_the_binding_limit(
    limits: RiskLimits, events: list[EventBase], expected: tuple[str, tuple[str, ...]]
) -> None:
    size, reasons = expected
    assert verdict(await decide(gate(limits), *events)) == ("resized", D(size), reasons)


@pytest.mark.parametrize(
    ("limits", "kill", "events", "reason"),
    [
        (DEFAULT, True, [market()], "kill_switch"),
        # 500 lost today is 5% of the bankroll
        (
            OPEN,
            False,
            [market(), entry(1, "1000"), fill(entry(1, "1000")), settled(entry(1, "1000"), "0")],
            "daily_loss",
        ),
        (
            RiskLimits(max_open=2),
            False,
            [market(), entry(1, "10"), fill(entry(1, "10")), entry(2, "10")],
            "open_positions",
        ),
        # 2 USDC of room buys 4 shares, under the 5-share minimum
        (RiskLimits(per_market=D("0.0002")), False, [market()], "min_size"),
        (
            RiskLimits(per_market=D(1), per_sport=D(1), total=D("0.01")),
            False,
            [market(), entry(1, "200"), fill(entry(1, "200"))],
            "total",
        ),
    ],
)
async def test_entry_is_blocked(
    limits: RiskLimits, kill: bool, events: list[EventBase], reason: str
) -> None:
    g = gate(limits, kill=kill)
    for e in events:
        await g.handle(e)
    assert verdict(await decide(g, entry(10, "10"))) == ("blocked", D(0), (reason,))


async def test_daily_loss_block_lifts_on_the_next_utc_day() -> None:
    e = entry(1, "1000")
    g = gate(OPEN)
    for ev in (market(), e, fill(e), settled(e, "0")):
        await g.handle(ev)
    next_day = T0 + timedelta(days=1)
    assert verdict(await decide(g, entry(9, "10", ts=next_day)))[0] == "approved"


async def test_exits_are_always_approved() -> None:
    e = entry(1, "200")
    limits = RiskLimits(per_market=D(1), per_sport=D(1), total=D("0.01"), max_open=1)
    g = gate(limits, kill=True)
    for ev in (market(), e, fill(e)):
        await g.handle(ev)
    x = exit_of(e, 2)
    assert verdict(await decide(g, x)) == ("approved", D(200), ())


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [("fill", D(500)), ("reject", D(600))],
)
async def test_pending_notional_is_released_on_fill_and_reject(
    outcome: str, expected: Decimal
) -> None:
    first = entry(1, "500")
    g = gate()
    assert verdict(await decide(g, market(), first))[0] == "approved"
    # 250 pending leaves 50 of the 300 per-market room
    assert verdict(await decide(g, entry(2, "1000")))[1] == D(100)
    await g.handle(rejected(entry(2, "1000")))
    # a partial fill of 100 shares leaves 50 exposure; a rejection leaves none
    await g.handle(fill(first, size="100") if outcome == "fill" else rejected(first))
    assert verdict(await decide(g, entry(3, "1000"))) == ("resized", expected, ("per_market",))


async def test_rejection_frees_a_pending_open_position_slot() -> None:
    first = entry(1, "10")
    g = gate(RiskLimits(max_open=1))
    await g.handle(market())
    await g.handle(first)
    assert verdict(await decide(g, entry(2, "10")))[2] == ("open_positions",)
    await g.handle(rejected(first))
    assert verdict(await decide(g, entry(3, "10")))[0] == "approved"


async def test_portfolios_have_their_own_limits_and_exposure() -> None:
    g = gate(portfolios={"big": PortfolioRisk(bankroll=D(100_000))})
    big = entry(1, "4000", portfolio="big")
    await g.handle(market())
    assert verdict(await decide(g, big))[0] == "approved"
    await g.handle(fill(big))
    # an unknown portfolio gets the default 10_000 bankroll and limits, and none of big's exposure
    other = await decide(g, entry(2, "1000", portfolio="other"))
    assert verdict(other) == ("resized", D(600), ("per_market",))
    assert other.payload.portfolio == "other"


def stored(
    e: OrderIntent, verdict: RiskVerdict, size: str = "0", reason: RiskReason = "total"
) -> RiskDecision:
    p = e.payload
    return RiskDecision(
        event_id=child_id(e.event_id, "risk"),
        ts=e.ts,
        source=Component.RISK,
        causation_id=e.event_id,
        payload=RiskDecisionPayload(
            intent_id=e.event_id,
            portfolio=p.portfolio,
            verdict=verdict,
            requested_size=p.size,
            approved_size=p.size if verdict == "approved" else D(size),
            reasons=() if verdict == "approved" else (reason,),
        ),
    )


E1 = entry(1, "500")


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        # 250 pending leaves 50 of the 300 per-market room
        ([E1, stored(E1, "approved")], ("resized", D(100), ("per_market",))),
        ([E1, stored(E1, "approved"), fill(E1, size="100")], ("resized", D(500), ("per_market",))),
        ([E1, stored(E1, "resized", "200", "per_market")], ("resized", D(400), ("per_market",))),
        # a stored block is adopted even though today's limits would approve it
        ([E1, stored(E1, "blocked", reason="kill_switch")], ("resized", D(600), ("per_market",))),
    ],
)
async def test_restore_adopts_stored_decisions(
    history: list[EventBase], expected: tuple[str, Decimal, tuple[str, ...]]
) -> None:
    g = gate()
    g.restoring = True
    assert [await g.handle(e) for e in (market(), *history)] == [()] * (len(history) + 1)
    g.restoring = False
    assert verdict(await decide(g, entry(9, "1000"))) == expected


async def test_restored_block_frees_the_open_position_slot_and_is_counted() -> None:
    g = gate(RiskLimits(max_open=1))
    g.restoring = True
    for e in (market(), E1, stored(E1, "blocked", reason="kill_switch")):
        await g.handle(e)
    g.restoring = False
    assert verdict(await decide(g, entry(2, "10")))[0] == "approved"
    assert (g.counts["blocked"], g.counts["kill_switch"], g.counts["approved"]) == (1, 1, 1)


async def test_own_decision_echo_is_ignored_when_live() -> None:
    g = gate()
    d = await decide(g, market(), E1)
    assert await g.handle(d) == ()
    assert verdict(await decide(g, entry(2, "1000")))[1] == D(100)
    assert g.counts["approved"] == 1
