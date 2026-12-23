"""`fixed@1`, `fixed@2` and the strategy engine (phase3-signals T1, phase4-paper S1)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from polymake.contracts.plugins import PluginRef
from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered
from polymake.events.order import ExitPlan, OrderFilled, OrderIntent, OrderRejected
from polymake.events.position import PositionSettled
from polymake.events.primitives import Side
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal
from polymake.strategy import UnknownStrategyError, resolve
from polymake.strategy.config import ExitRules
from polymake.strategy.engine import DEFAULT_PORTFOLIO, StrategyEngine

GOLDEN = Path(__file__).parents[1] / "fixtures/events/golden"
K = datetime(2026, 12, 19, 20, 0, tzinfo=UTC)
FIXED = PluginRef(kind="strategy", definition_id="fixed", version="1")
FIXED2 = PluginRef(kind="strategy", definition_id="fixed", version="2")


def _golden(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / name).read_text().splitlines()[0])


def _iso(at: datetime | None) -> str | None:
    return None if at is None else at.isoformat(timespec="microseconds")


def discovered(kickoff: datetime | None) -> MarketDiscovered:
    d = _golden("market.discovered.json")
    d["ts"] = _iso(K - timedelta(days=1))
    d["payload"]["market"].update(game_start_at=_iso(kickoff), sports_market_type="moneyline")
    return MarketDiscovered.model_validate(d)


def signal(
    vwap: str,
    *,
    token: str = "tokA",
    seen: datetime = K - timedelta(hours=1),
    following: str | None = "f1",
    side: Side = Side.BUY,
) -> SmartFlowSignal:
    d = _golden("signal.smart_flow.json")
    d.update(event_id=str(uuid4()), ts=_iso(seen))
    d["payload"].update(
        following=following,
        side=side.value,
        token_id=token,
        condition_id="0xcond1",
        trade_vwap=vwap,
        trade_at=_iso(seen - timedelta(minutes=3)),
        seen_at=_iso(seen),
    )
    return SmartFlowSignal.model_validate(d)


def filled(intent: OrderIntent, size: str, at: datetime) -> OrderFilled:
    d = _golden("execution.order_filled.json")
    d.update(event_id=str(uuid4()), ts=_iso(at), causation_id=str(intent.event_id))
    d["payload"].update(
        intent_id=str(intent.event_id),
        token_id=intent.payload.token_id,
        requested_size=str(intent.payload.size),
        levels=[{"price": str(intent.payload.limit_price), "size": size}],
        fees="0",
    )
    return OrderFilled.model_validate(d)


def rejected(intent: OrderIntent) -> OrderRejected:
    d = _golden("execution.order_rejected.json")
    d.update(event_id=str(uuid4()), ts=_iso(intent.ts), causation_id=str(intent.event_id))
    d["payload"].update(intent_id=str(intent.event_id), token_id=intent.payload.token_id)
    return OrderRejected.model_validate(d)


def decision(intent: OrderIntent, verdict: str, approved: str) -> RiskDecision:
    d = _golden("risk.decision.resized.json")
    d.update(event_id=str(uuid4()), ts=_iso(intent.ts), causation_id=str(intent.event_id))
    d["payload"].update(
        intent_id=str(intent.event_id),
        portfolio=intent.payload.portfolio,
        verdict=verdict,
        requested_size=str(intent.payload.size),
        approved_size=approved,
        reasons=[] if verdict == "approved" else ["per_market"],
    )
    return RiskDecision.model_validate(d)


def blocked(intent: OrderIntent) -> RiskDecision:
    return decision(intent, "blocked", "0")


def settled(intent: OrderIntent, shares: str, payout: str, at: datetime) -> PositionSettled:
    d = _golden("position.settled.json")
    d.update(event_id=str(uuid4()), ts=_iso(at), causation_id=None)
    d["payload"].update(
        portfolio=intent.payload.portfolio,
        entry_intent_id=str(intent.event_id),
        token_id=intent.payload.token_id,
        condition_id=intent.payload.condition_id,
        shares=shares,
        payout=payout,
    )
    return PositionSettled.model_validate(d)


async def run(engine: StrategyEngine, *events: EventBase) -> list[OrderIntent]:
    out: list[EventBase] = []
    for e in events:
        assert isinstance(e, engine.accepts)
        produced: Sequence[EventBase] = await engine.handle(e)
        assert all(p.ts >= e.ts for p in produced)
        out.extend(produced)
    assert all(isinstance(p, OrderIntent) for p in out)
    return [p for p in out if isinstance(p, OrderIntent)]


@pytest.mark.parametrize(
    ("vwap", "limit", "size"),
    [
        ("0.40", "0.43", "232.55"),
        ("0.97", "0.99", "101.01"),
        ("0.4066666666666666666666666667", "0.44", "227.27"),  # tick rounding
        ("0.415", "0.45", "222.22"),  # half-up, not half-even
    ],
)
async def test_entry_limit_size_and_exit_plan(vwap: str, limit: str, size: str) -> None:
    engine = StrategyEngine(FIXED)
    sig = signal(vwap)
    [intent] = await run(engine, discovered(K), sig)
    p = intent.payload
    assert (p.purpose, p.reason, p.portfolio, p.side, p.token_id) == (
        "entry",
        "entry",
        "f1",
        Side.BUY,
        "tokA",
    )
    assert (p.strategy_id, p.strategy_version) == ("fixed", "1")
    assert p.limit_price == Decimal(limit)
    assert p.size == Decimal(size)
    assert p.exit_plan is not None and p.exit_plan.exit_at == K - timedelta(minutes=2)
    assert intent.causation_id == sig.event_id
    assert intent.ts == sig.ts
    assert engine.counts["intent"] == 1


async def test_one_position_per_token_and_rejection_frees_it() -> None:
    engine = StrategyEngine(FIXED)
    [entry] = await run(engine, discovered(K), signal("0.40"))
    assert await run(engine, signal("0.41")) == []
    assert engine.counts["held"] == 1
    [other] = await run(engine, signal("0.50", token="tokB"))
    assert other.payload.token_id == "tokB"

    assert await run(engine, rejected(entry)) == []
    [again] = await run(engine, signal("0.42"))
    assert again.payload.token_id == "tokA"
    assert engine.counts == {"intent": 3, "held": 1}


@pytest.mark.parametrize(
    ("fill_at", "exit_ts"),
    [
        (K - timedelta(minutes=30), K - timedelta(minutes=2)),
        (K - timedelta(minutes=1), K - timedelta(minutes=1)),
    ],
)
async def test_entry_fill_emits_exit_sell(fill_at: datetime, exit_ts: datetime) -> None:
    engine = StrategyEngine(FIXED)
    sig = signal("0.40", seen=fill_at)
    [entry] = await run(engine, discovered(K), sig)
    [exit_] = await run(engine, filled(entry, "200", fill_at))
    p = exit_.payload
    assert (p.purpose, p.side, p.size, p.limit_price) == ("exit", Side.SELL, Decimal(200), 0)
    assert (p.reason, p.portfolio) == ("exit_at", "f1")
    assert p.closes == entry.event_id
    assert exit_.ts == exit_ts
    assert exit_.causation_id == sig.event_id
    assert await run(engine, signal("0.40", seen=fill_at)) == []
    assert engine.counts["held"] == 1


@pytest.mark.parametrize(
    ("events", "reason"),
    [
        ((discovered(None),), "no_kickoff"),
        ((), "unknown_market"),
    ],
)
async def test_no_intent_without_kickoff(events: tuple[EventBase, ...], reason: str) -> None:
    engine = StrategyEngine(FIXED)
    assert await run(engine, *events, signal("0.40")) == []
    assert engine.counts == {reason: 1}


def test_unknown_strategy_raises() -> None:
    assert resolve(FIXED).definition_id == "fixed"
    for ref in (
        PluginRef(kind="strategy", definition_id="fixed", version="9"),
        PluginRef(kind="signal_rule", definition_id="fixed", version="1"),
    ):
        with pytest.raises(UnknownStrategyError):
            StrategyEngine(ref)


async def test_signal_without_a_following_uses_the_default_portfolio() -> None:
    [intent] = await run(StrategyEngine(FIXED), discovered(K), signal("0.40", following=None))
    assert intent.payload.portfolio == DEFAULT_PORTFOLIO


@pytest.mark.parametrize(
    ("bankroll", "vwap", "limit", "size"),
    [
        ("10000", "0.47", "0.50", "200.00"),
        ("10000", "0.97", "0.99", "101.01"),  # capped
        ("10000", "0.415", "0.45", "222.22"),  # half-up tick, floored size
        ("2500", "0.37", "0.40", "62.50"),
        ("200", "0.37", "0.40", "5.00"),  # exactly the minimum
    ],
)
async def test_fixed2_sizes_one_percent_of_equity_and_holds(
    bankroll: str, vwap: str, limit: str, size: str
) -> None:
    engine = StrategyEngine(FIXED2, bankrolls={"f1": Decimal(bankroll)})
    [intent] = await run(engine, discovered(None), signal(vwap))
    p = intent.payload
    assert (p.strategy_id, p.strategy_version, p.side) == ("fixed", "2", Side.BUY)
    assert (p.limit_price, p.size) == (Decimal(limit), Decimal(size))
    assert p.exit_plan is not None
    assert (p.exit_plan.exit_at, p.exit_plan.take_profit, p.exit_plan.stop_loss) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("bankroll", "side", "reason"),
    [("199", Side.BUY, "small"), ("-50", Side.BUY, "small"), ("10000", Side.SELL, "side")],
)
async def test_fixed2_skips(bankroll: str, side: Side, reason: str) -> None:
    engine = StrategyEngine(FIXED2, default_bankroll=Decimal(bankroll))
    assert await run(engine, discovered(K), signal("0.37", side=side)) == []
    assert engine.counts == {reason: 1}


@pytest.mark.parametrize(("payout", "size"), [("1", "202.00"), ("0", "198.00"), ("0.5", "200.00")])
async def test_fixed2_follows_equity_after_realized_pnl(payout: str, size: str) -> None:
    engine = StrategyEngine(FIXED2)
    [first] = await run(engine, discovered(K), signal("0.47"))
    await run(engine, filled(first, "200", K - timedelta(minutes=50)))
    await run(engine, settled(first, "200", payout, K + timedelta(hours=3)))
    assert engine.portfolio("f1").equity == 10000 + 200 * (Decimal(payout) - Decimal("0.50"))
    [second] = await run(engine, signal("0.47", token="tokB", seen=K + timedelta(hours=4)))
    assert second.payload.size == Decimal(size)
    assert engine.portfolio("f2").equity == 10000  # other portfolios are untouched


async def test_holding_is_per_portfolio_and_token() -> None:
    engine = StrategyEngine(FIXED2)
    [a] = await run(engine, discovered(K), signal("0.40", following="f1"))
    [b] = await run(engine, signal("0.40", following="f2"))
    assert (a.payload.portfolio, b.payload.portfolio) == ("f1", "f2")
    assert a.payload.token_id == b.payload.token_id == "tokA"
    assert await run(engine, signal("0.41", following="f1"), signal("0.41", following="f2")) == []
    assert engine.counts == {"intent": 2, "held": 2}


@pytest.mark.parametrize("release", [rejected, blocked])
async def test_rejection_or_blocked_decision_frees_only_that_portfolio(release: Any) -> None:
    engine = StrategyEngine(FIXED2)
    [a] = await run(engine, discovered(K), signal("0.40", following="f1"))
    await run(engine, signal("0.40", following="f2"))
    assert await run(engine, release(a)) == []
    [again] = await run(engine, signal("0.42", following="f1"))
    assert again.payload.portfolio == "f1"
    assert await run(engine, signal("0.42", following="f2")) == []


@pytest.mark.parametrize(("verdict", "approved"), [("approved", "250.00"), ("resized", "100.00")])
async def test_approved_or_resized_decision_keeps_the_hold(verdict: str, approved: str) -> None:
    engine = StrategyEngine(FIXED2)
    [a] = await run(engine, discovered(K), signal("0.37"))
    assert await run(engine, decision(a, verdict, approved)) == []
    assert await run(engine, signal("0.41")) == []
    assert engine.counts == {"intent": 1, "held": 1}


def _cents(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


@pytest.mark.parametrize(
    ("limit", "tp_cents", "sl_cents", "take_profit", "stop_loss"),
    [
        ("0.50", "10", "5", "0.60", "0.45"),
        ("0.50", "10", None, "0.60", None),
        ("0.50", None, "2.5", None, "0.475"),
        ("0.93", "20", "5", "0.99", "0.88"),  # take-profit clamped to 0.99
        ("0.04", "10", "10", "0.14", "0.01"),  # stop-loss clamped to 0.01
        ("0.99", "5", "5", None, "0.94"),  # no room above the limit: omitted
        ("0.01", "5", "5", "0.06", None),  # no room below the limit: omitted
    ],
)
def test_exit_rules_overlay_with_clamping(
    limit: str,
    tp_cents: str | None,
    sl_cents: str | None,
    take_profit: str | None,
    stop_loss: str | None,
) -> None:
    rules = ExitRules(take_profit_cents=_cents(tp_cents), stop_loss_cents=_cents(sl_cents))
    plan = rules.overlay(ExitPlan(exit_at=K), Decimal(limit))
    assert plan == ExitPlan(exit_at=K, take_profit=_cents(take_profit), stop_loss=_cents(stop_loss))


async def test_engine_overlays_each_portfolios_exit_rules() -> None:
    rules = ExitRules(take_profit_cents=Decimal(10), stop_loss_cents=Decimal(5))
    engine = StrategyEngine(FIXED, exit_rules={"f1": rules})
    [a] = await run(engine, discovered(K), signal("0.47"))
    [b] = await run(engine, signal("0.47", following="f2"))
    exit_at = K - timedelta(minutes=2)
    assert a.payload.exit_plan == ExitPlan(
        exit_at=exit_at, take_profit=Decimal("0.60"), stop_loss=Decimal("0.45")
    )
    assert b.payload.exit_plan == ExitPlan(exit_at=exit_at)


async def test_without_scheduled_exits_a_fill_emits_nothing() -> None:
    engine = StrategyEngine(FIXED, schedule_exits=False)
    [entry] = await run(engine, discovered(K), signal("0.40"))
    assert entry.payload.exit_plan is not None
    assert await run(engine, filled(entry, "200", K - timedelta(minutes=30))) == []
    assert await run(engine, signal("0.40")) == []


async def test_an_entry_it_did_not_decide_still_holds_the_token() -> None:
    first = StrategyEngine(FIXED)
    [entry] = await run(first, discovered(K), signal("0.40"))
    restarted = StrategyEngine(FIXED2)  # e.g. the strategy changed between restarts
    assert await run(restarted, discovered(K), entry) == []
    assert await run(restarted, signal("0.45")) == []
    assert restarted.counts["held"] == 1
