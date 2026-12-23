"""T1: `fixed@1` and the strategy engine (plan docs/plans/phase3-signals.md, step T1)."""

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
from polymake.events.order import OrderFilled, OrderIntent, OrderRejected
from polymake.events.primitives import Side
from polymake.events.signal import SmartFlowSignal
from polymake.strategy import UnknownStrategyError, resolve
from polymake.strategy.engine import DEFAULT_PORTFOLIO, StrategyEngine

GOLDEN = Path(__file__).parents[1] / "fixtures/events/golden"
K = datetime(2026, 12, 19, 20, 0, tzinfo=UTC)
FIXED = PluginRef(kind="strategy", definition_id="fixed", version="1")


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
) -> SmartFlowSignal:
    d = _golden("signal.smart_flow.json")
    d.update(event_id=str(uuid4()), ts=_iso(seen))
    d["payload"].update(
        following=following,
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
    )
    return OrderFilled.model_validate(d)


def rejected(intent: OrderIntent) -> OrderRejected:
    d = _golden("execution.order_rejected.json")
    d.update(event_id=str(uuid4()), ts=_iso(intent.ts), causation_id=str(intent.event_id))
    d["payload"].update(intent_id=str(intent.event_id), token_id=intent.payload.token_id)
    return OrderRejected.model_validate(d)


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
