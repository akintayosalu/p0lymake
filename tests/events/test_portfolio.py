"""Portfolio fold: positions, pro-rata exits, settlement, exposure and daily P&L."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from polymake.events.order import (
    ExitPlan,
    FillLevel,
    OrderFilled,
    OrderFilledPayload,
    OrderIntent,
    OrderIntentPayload,
)
from polymake.events.portfolio import Portfolio
from polymake.events.position import PositionSettled, PositionSettledPayload
from polymake.events.primitives import Component, Side, Sport
from tests.conftest import T0, make_discovered

D = Decimal
ENTRY = UUID(int=1)
EXIT = UUID(int=2)


def intent(
    event_id: UUID, purpose: str = "entry", *, portfolio: str = "p1", **kw: Any
) -> OrderIntent:
    entry = purpose == "entry"
    return OrderIntent(
        event_id=event_id,
        ts=kw.get("ts", T0),
        source=Component.STRATEGY,
        payload=OrderIntentPayload(
            purpose="entry" if entry else "exit",
            reason="entry" if entry else "exit_at",
            portfolio=portfolio,
            strategy_id="fixed",
            strategy_version="2",
            token_id="tokA",
            condition_id="0xcond1",
            side=Side.BUY if entry else Side.SELL,
            size=D(kw.get("size", "200")),
            limit_price=D("0.60") if entry else D(0),
            exit_plan=ExitPlan(exit_at=None) if entry else None,
            closes=None if entry else ENTRY,
        ),
    )


def fill(
    intent_id: UUID, size: str, price: str, fees: str, *, side: Side = Side.BUY, ts: Any = T0
) -> OrderFilled:
    return OrderFilled(
        ts=ts,
        source=Component.EXECUTION,
        payload=OrderFilledPayload(
            intent_id=intent_id,
            venue="simulated",
            token_id="tokA",
            side=side,
            requested_size=D(size),
            levels=(FillLevel(price=D(price), size=D(size)),),
            quote_source="own_book",
            fees=D(fees),
        ),
    )


def settled(shares: str, payout: str, *, ts: Any = T0) -> PositionSettled:
    return PositionSettled(
        ts=ts,
        source=Component.WATCHERS,
        payload=PositionSettledPayload(
            portfolio="p1",
            entry_intent_id=ENTRY,
            token_id="tokA",
            condition_id="0xcond1",
            shares=D(shares),
            payout=D(payout),
        ),
    )


def opened() -> Portfolio:
    pf = Portfolio("p1", D(10_000))
    for e in (make_discovered(), intent(ENTRY), fill(ENTRY, "200", "0.50", "2")):
        pf.apply(e)
    return pf


def test_entry_fill_opens_a_position_with_exposure() -> None:
    pf = opened()
    pos = pf.positions["tokA"]
    assert (pos.shares, pos.cost, pos.fees, pos.entry_intent_id) == (D(200), D(100), D(2), ENTRY)
    assert (
        pf.exposure()
        == pf.exposure(condition_id="0xcond1")
        == pf.exposure(sport=Sport.SOCCER)
        == D(100)
    )
    assert pf.exposure(sport=Sport.NBA) == 0
    assert (pf.open_count, pf.fees_paid, pf.equity) == (1, D(2), D(10_000))


def test_partial_exit_realizes_pro_rata_and_keeps_the_rest() -> None:
    pf = opened()
    later = T0 + timedelta(hours=1)
    pf.apply(intent(EXIT, "exit", size="50", ts=later))
    pf.apply(fill(EXIT, "50", "0.60", "0.5", side=Side.SELL, ts=later))
    # proceeds 30 - exit fee 0.5 - released basis (100 + 2) * 50/200 = 4
    assert pf.realized == D(4)
    pos = pf.positions["tokA"]
    assert (pos.shares, pos.cost, pos.fees) == (D(150), D(75), D("1.5"))
    assert pf.equity == D(10_004)


@pytest.mark.parametrize(("payout", "pnl"), [("1", 98), ("0", -102), ("0.5", -2)])
def test_settlement_closes_the_position_on_its_day(payout: str, pnl: int) -> None:
    pf = opened()
    day2 = T0 + timedelta(days=1)
    pf.apply(settled("200", payout, ts=day2))
    assert pf.positions == {}
    assert pf.realized == pf.realized_on(day2.date()) == D(pnl)
    assert pf.realized_on(T0.date()) == 0


def test_other_portfolios_and_unknown_intents_are_ignored() -> None:
    pf = opened()
    pf.apply(intent(UUID(int=9), portfolio="p2"))
    pf.apply(fill(UUID(int=9), "100", "0.40", "1"))
    pf.apply(fill(UUID(int=77), "100", "0.40", "1"))
    assert (pf.positions["tokA"].shares, pf.fees_paid) == (D(200), D(2))


def test_a_repeated_fill_counts_once() -> None:
    pf = opened()
    pf.apply(fill(ENTRY, "200", "0.50", "2"))
    assert (pf.positions["tokA"].shares, pf.fees_paid, pf.anomalies) == (D(200), D(2), [])


def test_cost_is_the_exact_level_notional() -> None:
    pf = Portfolio("p1", D(10_000))
    pf.apply(intent(ENTRY, size="1373.49"))
    levels = [("392.24", "0.31"), ("206.86", "0.65"), ("393.5", "0.28"), ("380.89", "0.40")]
    pf.apply(
        OrderFilled(
            ts=T0,
            source=Component.EXECUTION,
            payload=OrderFilledPayload(
                intent_id=ENTRY,
                venue="simulated",
                token_id="tokA",
                side=Side.BUY,
                requested_size=D("1373.49"),
                levels=tuple(FillLevel(size=D(sz), price=D(px)) for sz, px in levels),
                quote_source="own_book",
            ),
        )
    )
    assert pf.positions["tokA"].cost == D("518.5894")


def test_unreconcilable_events_are_recorded_not_raised() -> None:
    pf = opened()
    pf.apply(intent(EXIT, "exit", size="300"))
    pf.apply(fill(EXIT, "300", "0.60", "0", side=Side.SELL))  # sells more than held
    assert pf.positions == {}
    assert pf.realized == D(180) - D(102)
    pf.apply(settled("200", "1"))  # nothing left to settle
    empty = Portfolio("p1", D(10_000))
    empty.apply(intent(EXIT, "exit"))
    empty.apply(fill(EXIT, "200", "0.60", "0", side=Side.SELL))
    assert (len(pf.anomalies), len(empty.anomalies), empty.realized) == (2, 1, 0)


def test_settlement_closes_every_share_held() -> None:
    pf = opened()
    pf.apply(settled("150", "1"))
    assert pf.positions == {}
    assert pf.realized == D(98)
    assert len(pf.anomalies) == 1


def test_a_second_entry_on_the_token_is_merged_and_flagged() -> None:
    pf = opened()
    pf.apply(intent(UUID(int=3), size="100"))
    pf.apply(fill(UUID(int=3), "100", "0.40", "1"))
    pos = pf.positions["tokA"]
    assert (pos.shares, pos.cost, pos.entry_intent_id) == (D(300), D(140), ENTRY)
    assert len(pf.anomalies) == 1
