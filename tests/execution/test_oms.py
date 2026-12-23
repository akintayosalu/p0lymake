"""OMS gating on risk decisions and fill fees (plan docs/plans/phase4-paper.md, E1)."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from polymake.contracts.venue import NoQuote, Quote
from polymake.events.base import EventBase
from polymake.events.book import PriceLevel
from polymake.events.order import ExitPlan, OrderFilled, OrderIntent, OrderIntentPayload
from polymake.events.primitives import Component, Side
from polymake.events.risk import RiskDecision, RiskDecisionPayload, RiskReason, RiskVerdict
from polymake.execution.fees import US_TAKER, FeeModel
from polymake.execution.oms import Oms
from polymake.execution.venues.simulated import SimulatedVenue
from tests.conftest import T0, FixedClock

D = Decimal
AT = T0 + timedelta(minutes=30)
INTENT_ID = UUID(int=22)
ASKS = Quote(
    bids=(),
    asks=(PriceLevel(price=D("0.50"), size=D("300")), PriceLevel(price=D("0.49"), size=D("100"))),
    source="own_book",
)


class Quotes:
    def __init__(self, quote: Quote | NoQuote) -> None:
        self._quote = quote
        self.calls = 0

    async def quote(self, token_id: str, at: datetime) -> Quote | NoQuote:
        self.calls += 1
        return self._quote


def intent(size: str = "250") -> OrderIntent:
    return OrderIntent(
        event_id=INTENT_ID,
        ts=AT,
        source=Component.STRATEGY,
        correlation_id=UUID(int=20),
        causation_id=UUID(int=21),
        payload=OrderIntentPayload(
            purpose="entry",
            reason="entry",
            portfolio="p1",
            strategy_id="fixed",
            strategy_version="2",
            token_id="tokA",
            condition_id="0xcond1",
            side=Side.BUY,
            size=D(size),
            limit_price=D("0.50"),
            exit_plan=ExitPlan(exit_at=None),
            closes=None,
        ),
    )


def decision(
    verdict: RiskVerdict, approved: str, reasons: tuple[RiskReason, ...] = ()
) -> RiskDecision:
    return RiskDecision(
        event_id=UUID(int=23),
        ts=AT,
        source=Component.RISK,
        causation_id=INTENT_ID,
        payload=RiskDecisionPayload(
            intent_id=INTENT_ID,
            portfolio="p1",
            verdict=verdict,
            requested_size=D("250"),
            approved_size=D(approved),
            reasons=reasons,
        ),
    )


def oms(quotes: Quotes, *, fees: FeeModel | None = None, gated: bool = False) -> Oms:
    return Oms(SimulatedVenue(quotes, FixedClock(AT)), fees=fees, gated=gated)


async def run(o: Oms, *events: EventBase) -> list[EventBase]:
    return [out for e in events for out in await o.handle(e)]


@pytest.mark.parametrize(
    ("verdict", "approved", "reasons", "filled"),
    [
        ("approved", "250", (), "250"),
        ("resized", "120", ("per_market",), "120"),
        ("blocked", "0", ("kill_switch",), None),
    ],
)
async def test_gated_oms_places_only_approved_or_resized_at_the_approved_size(
    verdict: RiskVerdict, approved: str, reasons: tuple[RiskReason, ...], filled: str | None
) -> None:
    quotes = Quotes(ASKS)
    o = oms(quotes, gated=True)
    assert o.accepts == (OrderIntent, RiskDecision)
    assert await o.handle(intent()) == ()
    out = await o.handle(decision(verdict, approved, reasons))
    if filled is None:
        assert (out, quotes.calls) == ((), 0)
        return
    [fill] = out
    assert isinstance(fill, OrderFilled)
    assert (fill.ts, fill.causation_id, fill.correlation_id) == (AT, INTENT_ID, UUID(int=20))
    assert (fill.payload.intent_id, fill.payload.requested_size) == (INTENT_ID, D(approved))
    assert fill.payload.filled_size == D(filled)


async def test_gated_oms_acts_once_and_ignores_unknown_intents() -> None:
    quotes = Quotes(ASKS)
    o = oms(quotes, gated=True)
    assert await o.handle(decision("approved", "250")) == ()
    out = await run(o, intent(), decision("approved", "250"), decision("approved", "250"))
    assert (len(out), quotes.calls) == (1, 1)


async def test_ungated_oms_places_intents_and_ignores_decisions() -> None:
    quotes = Quotes(ASKS)
    o = oms(quotes)
    assert o.accepts == (OrderIntent,)
    out = await run(o, intent(), decision("blocked", "0", ("kill_switch",)))
    assert [type(e) for e in out] == [OrderFilled]
    assert quotes.calls == 1


@pytest.mark.parametrize(
    ("fees", "expected"),
    [(None, "0"), (US_TAKER, "4.34")],  # 100 @ 0.49 + 150 @ 0.50
)
async def test_fills_carry_the_fee_model_fee(fees: FeeModel | None, expected: str) -> None:
    [fill] = await oms(Quotes(ASKS), fees=fees).handle(intent())
    assert isinstance(fill, OrderFilled)
    assert fill.payload.fees == D(expected)
