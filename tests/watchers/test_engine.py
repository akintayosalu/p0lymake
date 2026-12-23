"""WatcherEngine: exit rules on ticks, retries, kill switch and settlement."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from polymake.contracts.venue import NoQuote, Quote
from polymake.events.base import EventBase, child_id
from polymake.events.book import PriceLevel
from polymake.events.clock import Tick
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
from polymake.events.position import PositionSettled
from polymake.events.primitives import Component, ResolutionKind, Side
from polymake.events.risk import RiskDecision, RiskDecisionPayload
from polymake.watchers import WatcherEngine
from tests.conftest import T0, make_discovered, make_lifecycle

D = Decimal
SIGNAL = UUID(int=900)
MIN = timedelta(minutes=1)


class FakeQuotes:
    def __init__(self) -> None:
        self.books: dict[str, Quote | NoQuote] = {}
        self.default: Quote | NoQuote = Quote(
            bids=(PriceLevel(price=D("0.50"), size=D(100)),), asks=(), source="own_book"
        )
        self.calls = 0

    def none(self, token_id: str) -> None:
        self.books[token_id] = NoQuote("no_book")

    def bid(self, token_id: str, price: str | None) -> None:
        bids = () if price is None else (PriceLevel(price=D(price), size=D(100)),)
        self.books[token_id] = Quote(bids=bids, asks=(), source="own_book")

    async def quote(self, token_id: str, at: datetime) -> Quote | NoQuote:
        self.calls += 1
        return self.books.get(token_id, self.default)


class Switch:
    def __init__(self) -> None:
        self.on = False

    def __call__(self) -> bool:
        return self.on


def entry(
    n: int,
    *,
    portfolio: str = "p1",
    token: str = "tokA",
    condition: str = "0xcond1",
    plan: ExitPlan | None = None,
) -> OrderIntent:
    return OrderIntent(
        event_id=UUID(int=n),
        ts=T0 - 60 * MIN,
        source=Component.STRATEGY,
        causation_id=SIGNAL,
        payload=OrderIntentPayload(
            purpose="entry",
            reason="entry",
            portfolio=portfolio,
            strategy_id="fixed",
            strategy_version="2",
            token_id=token,
            condition_id=condition,
            side=Side.BUY,
            size=D(100),
            limit_price=D("0.55"),
            exit_plan=plan or ExitPlan(exit_at=None),
            closes=None,
        ),
    )


def fill(intent: OrderIntent, size: str = "100", price: str = "0.55") -> OrderFilled:
    p = intent.payload
    return OrderFilled(
        ts=intent.ts,
        source=Component.EXECUTION,
        payload=OrderFilledPayload(
            intent_id=intent.event_id,
            venue="simulated",
            token_id=p.token_id,
            side=p.side,
            requested_size=p.size,
            levels=(FillLevel(price=D(price), size=D(size)),),
            quote_source="own_book",
        ),
    )


def rejected(intent: OrderIntent) -> OrderRejected:
    return OrderRejected(
        ts=intent.ts,
        source=Component.EXECUTION,
        payload=OrderRejectedPayload(
            intent_id=intent.event_id, venue="simulated", token_id="tokA", reason="no_book"
        ),
    )


def decision(intent: OrderIntent, verdict: str) -> RiskDecision:
    blocked = verdict == "blocked"
    return RiskDecision(
        ts=intent.ts,
        source=Component.RISK,
        payload=RiskDecisionPayload(
            intent_id=intent.event_id,
            portfolio=intent.payload.portfolio,
            verdict="blocked" if blocked else "approved",
            requested_size=intent.payload.size,
            approved_size=D(0) if blocked else intent.payload.size,
            reasons=("total",) if blocked else (),
        ),
    )


def tick(at: datetime) -> Tick:
    return Tick(ts=at, source=Component.BACKTEST)


def resolved(kind: ResolutionKind, winner: str | None = None) -> EventBase:
    return make_lifecycle(
        50,
        ts=T0 + 120 * MIN,
        from_state="in_play",
        to_state="resolved",
        resolution_kind=kind,
        winning_token_id=winner,
    )


async def feed(engine: WatcherEngine, *events: EventBase) -> list[EventBase]:
    out: list[EventBase] = []
    for event in events:
        out.extend(await engine.handle(event))
    return out


def exits(events: Sequence[EventBase]) -> list[OrderIntent]:
    return [e for e in events if isinstance(e, OrderIntent)]


@pytest.fixture
def quotes() -> FakeQuotes:
    return FakeQuotes()


@pytest.fixture
def switch() -> Switch:
    return Switch()


@pytest.fixture
def engine(quotes: FakeQuotes, switch: Switch) -> WatcherEngine:
    return WatcherEngine(quotes, kill_switch=switch)


async def opened(engine: WatcherEngine, *intents: OrderIntent) -> None:
    await feed(engine, make_discovered(), *intents, *(fill(i) for i in intents))


TP_SL = ExitPlan(exit_at=None, take_profit=D("0.70"), stop_loss=D("0.40"))


@pytest.mark.parametrize(
    ("plan", "bid", "kill", "expected"),
    [
        (ExitPlan(exit_at=T0), "0.55", False, "exit_at"),
        (ExitPlan(exit_at=T0 + MIN), "0.99", False, None),
        (ExitPlan(exit_at=None), "0.99", False, None),
        (TP_SL, "0.70", False, "take_profit"),
        (TP_SL, "0.40", False, "stop_loss"),
        (TP_SL, "0.55", False, None),
        (TP_SL, None, False, None),
        (TP_SL, "no_quote", False, None),
        (ExitPlan(exit_at=T0, take_profit=D("0.70")), "0.99", True, "kill"),
        (ExitPlan(exit_at=None), "no_quote", True, None),
        (ExitPlan(exit_at=T0), "no_quote", False, None),
    ],
)
async def test_exit_rule_on_tick(
    engine: WatcherEngine,
    quotes: FakeQuotes,
    switch: Switch,
    plan: ExitPlan,
    bid: str | None,
    kill: bool,
    expected: str | None,
) -> None:
    if bid == "no_quote":
        quotes.none("tokA")
    else:
        quotes.bid("tokA", bid)
    switch.on = kill
    e = entry(1, plan=plan)
    await opened(engine, e)

    out = exits(await feed(engine, tick(T0)))

    if expected is None:
        assert out == []
        return
    [x] = out
    assert x.event_id == child_id(e.event_id, f"exit:{expected}:1")
    assert (x.ts, x.source, x.causation_id) == (T0, Component.WATCHERS, SIGNAL)
    p = x.payload
    assert (p.purpose, p.reason, p.side, p.size, p.limit_price) == (
        "exit",
        expected,
        Side.SELL,
        D(100),
        D(0),
    )
    assert (p.closes, p.portfolio, p.token_id, p.condition_id) == (
        e.event_id,
        "p1",
        "tokA",
        "0xcond1",
    )


async def test_no_quote_retried_and_flagged_once_after_grace(
    engine: WatcherEngine, quotes: FakeQuotes, caplog: pytest.LogCaptureFixture
) -> None:
    quotes.none("tokA")
    await opened(engine, entry(1, plan=TP_SL))  # kickoff (game_start_at) is T0

    with caplog.at_level(logging.WARNING):
        quiet = await feed(engine, *(tick(T0 + k * MIN) for k in range(0, 31, 5)))
    quotes.bid("tokA", "0.72")
    [x] = exits(await feed(engine, tick(T0 + 31 * MIN)))

    assert quiet == []
    assert x.payload.reason == "take_profit"
    assert engine.counts["no_quote"] == 7
    assert engine.counts["quote_stale"] == 1
    assert len([r for r in caplog.records if r.name == "polymake.watchers.engine"]) == 1


async def test_kill_switch_sells_every_position_in_every_portfolio(
    engine: WatcherEngine, switch: Switch
) -> None:
    held = [entry(1), entry(2, token="tokB"), entry(3, portfolio="p2")]
    await opened(engine, *held)
    switch.on = True

    out = exits(await feed(engine, tick(T0)))

    assert sorted(x.payload.closes for x in out if x.payload.closes) == [e.event_id for e in held]
    assert {x.payload.reason for x in out} == {"kill"}


async def test_one_exit_in_flight_per_position(engine: WatcherEngine) -> None:
    e = entry(1, plan=ExitPlan(exit_at=T0))
    await opened(engine, e)

    [x] = exits(await feed(engine, tick(T0)))
    again = await feed(engine, x, decision(x, "approved"), tick(T0 + MIN), tick(T0 + 2 * MIN))

    assert again == []


async def test_partial_exit_fill_leaves_the_rest_for_a_later_tick(engine: WatcherEngine) -> None:
    e = entry(1, plan=ExitPlan(exit_at=T0))
    await opened(engine, e)

    [first] = exits(await feed(engine, tick(T0)))
    [second] = exits(await feed(engine, fill(first, "60.5", "0.50"), tick(T0 + MIN)))
    done = await feed(engine, fill(second, "39.5", "0.50"), tick(T0 + 2 * MIN))

    assert second.payload.size == D("39.5")
    assert second.event_id == child_id(e.event_id, "exit:exit_at:2")
    assert done == []


@pytest.mark.parametrize("outcome", ["rejected", "blocked"])
async def test_failed_exit_retried_with_new_attempt_id(
    engine: WatcherEngine, switch: Switch, outcome: str
) -> None:
    e = entry(1)
    await opened(engine, e)
    switch.on = True

    [first] = exits(await feed(engine, tick(T0)))
    failed = rejected(first) if outcome == "rejected" else decision(first, "blocked")
    [second] = exits(await feed(engine, failed, tick(T0 + MIN)))

    assert second.event_id == child_id(e.event_id, "exit:kill:2")
    assert second.event_id != first.event_id
    assert second.payload.size == D(100)
    assert engine.counts["exit_retry"] == 1


@pytest.mark.parametrize(
    ("kind", "winner", "payouts"),
    [
        (ResolutionKind.NORMAL, "tokA", {1: "1", 2: "0", 3: "1"}),
        (ResolutionKind.NORMAL, "tokB", {1: "0", 2: "1", 3: "0"}),
        (ResolutionKind.FIFTY_FIFTY, None, {1: "0.5", 2: "0.5", 3: "0.5"}),
    ],
)
async def test_resolution_settles_open_positions_in_the_condition(
    engine: WatcherEngine,
    switch: Switch,
    kind: ResolutionKind,
    winner: str | None,
    payouts: dict[int, str],
) -> None:
    other = entry(4, portfolio="p2", token="tokX", condition="0xcond2")
    await opened(engine, entry(1), entry(2, token="tokB"), entry(3, portfolio="p2"), other)

    out = await feed(engine, resolved(kind, winner))
    switch.on = True
    after = exits(await feed(engine, tick(T0 + 121 * MIN)))

    settled = [e for e in out if isinstance(e, PositionSettled)]
    assert {e.payload.entry_intent_id.int: str(e.payload.payout) for e in settled} == payouts
    assert all(e.payload.shares == D(100) for e in settled)
    assert [e.event_id for e in settled] == [
        child_id(UUID(int=n), "settled") for n in sorted(payouts)
    ]
    assert [x.payload.closes for x in after] == [other.event_id]


async def test_unknown_resolution_keeps_position_open(
    engine: WatcherEngine, switch: Switch
) -> None:
    await opened(engine, entry(1))

    out = await feed(engine, resolved(ResolutionKind.UNKNOWN))
    switch.on = True
    after = exits(await feed(engine, tick(T0 + 121 * MIN)))

    assert out == []
    assert engine.counts["unresolved"] == 1
    assert after == []  # no orders into a resolved market, even with the kill switch on


async def test_same_inputs_give_same_event_ids(quotes: FakeQuotes, switch: Switch) -> None:
    async def run() -> list[UUID]:
        engine = WatcherEngine(quotes, kill_switch=switch)
        e = entry(1, plan=ExitPlan(exit_at=T0))
        await opened(engine, e, entry(2, token="tokB"))
        [x] = exits(await feed(engine, tick(T0)))
        out = await feed(engine, fill(x), resolved(ResolutionKind.NORMAL, "tokB"))
        return [x.event_id, *(o.event_id for o in out)]

    assert await run() == await run()


@pytest.mark.parametrize(("outcome", "settled_shares"), [("partial", "40"), ("rejected", "100")])
async def test_resolution_during_an_exit_settles_what_the_exit_leaves(
    engine: WatcherEngine, switch: Switch, outcome: str, settled_shares: str
) -> None:
    await opened(engine, entry(1))
    switch.on = True
    [x] = exits(await feed(engine, tick(T0 + 120 * MIN)))

    at_resolution = await feed(engine, resolved(ResolutionKind.NORMAL, "tokA"))
    ended = fill(x, size="60", price="0.90") if outcome == "partial" else rejected(x)
    after = await feed(engine, ended)
    later = exits(await feed(engine, tick(T0 + 130 * MIN)))

    assert at_resolution == []
    [s] = [e for e in after if isinstance(e, PositionSettled)]
    assert (s.payload.shares, s.payload.payout) == (D(settled_shares), D(1))
    assert later == []


async def test_restored_exits_count_as_attempts(quotes: FakeQuotes, switch: Switch) -> None:
    first = WatcherEngine(quotes, kill_switch=switch)
    e = entry(1)
    await opened(first, e)
    switch.on = True
    [x] = exits(await feed(first, tick(T0)))
    stored = [make_discovered(), e, fill(e), x, fill(x, size="60")]

    restarted = WatcherEngine(quotes, kill_switch=switch)
    await feed(restarted, *stored)
    [again] = exits(await feed(restarted, tick(T0 + MIN)))

    assert again.event_id == child_id(e.event_id, "exit:kill:2") != x.event_id
    assert again.payload.size == D(40)
