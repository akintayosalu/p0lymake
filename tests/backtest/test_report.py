"""B2: ledger, fees, summary and funnel (plan docs/plans/phase3-signals.md, B2 criteria 1-5)."""

from __future__ import annotations

import csv
import io
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from polymake.backtest.report import (
    FEE_MODELS,
    ExitStatus,
    FeeModelName,
    LedgerRow,
    RunCounts,
    RunResult,
    cluster_bootstrap,
    format_report,
    funnel,
    ledger,
    position_return,
    summarise,
    unsent_exits,
    write_ledger_csv,
)
from polymake.events import (
    Component,
    ExitPlan,
    FillLevel,
    OrderFilled,
    OrderFilledPayload,
    OrderIntent,
    OrderIntentPayload,
    OrderRejected,
    OrderRejectedPayload,
    SetRef,
    Side,
    SmartFlowSignal,
    SmartFlowSignalPayload,
)
from polymake.events.base import EventBase
from polymake.events.clock import Tick
from polymake.events.market import MarketIndex
from polymake.events.primitives import ResolutionKind, exact_div
from polymake.events.risk import RiskDecision, RiskDecisionPayload, RiskReason, RiskVerdict
from tests.conftest import T0, make_discovered, make_lifecycle

W1 = "0x" + "a" * 40
W2 = "0x" + "b" * 40
K = T0  # make_discovered's kickoff
EXIT_AT = K - timedelta(minutes=2)
ENTRY_AT = K - timedelta(hours=1)

Levels = tuple[tuple[str, str], ...]


def _levels(pairs: Levels) -> tuple[FillLevel, ...]:
    return tuple(FillLevel(price=Decimal(p), size=Decimal(s)) for p, s in pairs)


def position(
    entry: Levels = (("0.40", "100"),),
    exit: Levels | str | None = (("0.45", "100"),),
    *,
    wallet: str = W1,
    with_intent: bool = True,
    entry_result: str | None = None,
) -> list[EventBase]:
    """Signal, entry intent and fill, exit intent and its result (levels or a reject reason)."""
    signal = SmartFlowSignal(
        ts=ENTRY_AT,
        source=Component.SIGNALS,
        payload=SmartFlowSignalPayload(
            rule_id="follow",
            rule_version="1",
            wallet_set=SetRef(definition_id="sports_pnl", version="1", as_of=K - timedelta(days=1)),
            wallet=wallet,
            wallet_score=Decimal(1),
            wallet_rank=1,
            token_id="tokA",
            condition_id="0xcond1",
            side=Side.BUY,
            strength=Decimal(40),
            reason="follow",
            trade_at=ENTRY_AT,
            trade_vwap=Decimal("0.40"),
            trade_size=Decimal(100),
            seen_at=ENTRY_AT,
        ),
    )
    if not with_intent:
        return [signal]
    entry_levels = _levels(entry)
    requested = sum((lv.size for lv in entry_levels), Decimal(0))
    intent = OrderIntent(
        ts=ENTRY_AT,
        source=Component.STRATEGY,
        causation_id=signal.event_id,
        payload=OrderIntentPayload(
            purpose="entry",
            reason="entry",
            portfolio="p1",
            strategy_id="fixed",
            strategy_version="1",
            token_id="tokA",
            condition_id="0xcond1",
            side=Side.BUY,
            size=requested,
            limit_price=Decimal("0.43"),
            exit_plan=ExitPlan(exit_at=EXIT_AT),
            closes=None,
        ),
    )
    if entry_result is not None:
        return [signal, intent, _rejected(intent, entry_result)]
    fill = _filled(intent, entry_levels, Side.BUY, requested)
    exit_intent = OrderIntent(
        ts=EXIT_AT,
        source=Component.STRATEGY,
        causation_id=fill.event_id,
        payload=OrderIntentPayload(
            purpose="exit",
            reason="exit_at",
            portfolio="p1",
            strategy_id="fixed",
            strategy_version="1",
            token_id="tokA",
            condition_id="0xcond1",
            side=Side.SELL,
            size=requested,
            limit_price=Decimal(0),
            exit_plan=None,
            closes=intent.event_id,
        ),
    )
    events: list[EventBase] = [signal, intent, fill, exit_intent]
    if isinstance(exit, str):
        events.append(_rejected(exit_intent, exit))
    elif exit is not None:
        events.append(_filled(exit_intent, _levels(exit), Side.SELL, requested))
    return events


def _filled(
    intent: OrderIntent, levels: tuple[FillLevel, ...], side: Side, requested: Decimal
) -> OrderFilled:
    return OrderFilled(
        ts=intent.ts,
        source=Component.EXECUTION,
        causation_id=intent.event_id,
        payload=OrderFilledPayload(
            intent_id=intent.event_id,
            venue="simulated",
            token_id="tokA",
            side=side,
            requested_size=requested,
            levels=levels,
            quote_source="own_book",
        ),
    )


def _rejected(intent: OrderIntent, reason: str) -> OrderRejected:
    return OrderRejected(
        ts=intent.ts,
        source=Component.EXECUTION,
        causation_id=intent.event_id,
        payload=OrderRejectedPayload.model_validate(
            {
                "intent_id": intent.event_id,
                "venue": "simulated",
                "token_id": "tokA",
                "reason": reason,
            }
        ),
    )


def run_of(
    events: list[EventBase],
    orders_seen: int = 1,
    **counts: dict[str, int],
) -> RunResult:
    return RunResult(
        following="all",
        delay_s=170,
        events=events,
        counts=RunCounts(
            orders_seen=orders_seen,
            engine=counts.get("engine", {}),
            strategy=counts.get("strategy", {}),
            risk=counts.get("risk"),
            watchers=counts.get("watchers"),
        ),
    )


def market(
    winner: str | None = "tokA", kind: ResolutionKind = ResolutionKind.NORMAL
) -> MarketIndex:
    index = MarketIndex()
    index.apply(make_discovered())
    if winner is not None or kind is not ResolutionKind.NORMAL:
        index.apply(
            make_lifecycle(
                2,
                from_state="in_play",
                to_state="resolved",
                resolution_kind=kind,
                winning_token_id=winner,
            )
        )
    return index


def only_row(events: list[EventBase], markets: MarketIndex | None = None) -> LedgerRow:
    rows = ledger(run_of(events), markets or market())
    assert len(rows) == 1
    return rows[0]


# --- criterion 1: fees and returns ------------------------------------------------


@pytest.mark.parametrize(
    ("model", "entry_fee", "exit_fee"),
    [
        ("gross", "0", "0"),
        ("intl", "1.2", "1.2375"),  # 0.05*100*0.24, 0.05*100*0.2475
        ("us", "1.67", "1.72"),  # 1.668 -> 1.67, 1.720125 -> 1.72
        ("us_rebate", "0.50", "0.52"),  # 0.5004 -> 0.50, 0.5160375 -> 0.52
    ],
)
def test_fees_and_kickoff_return(model: FeeModelName, entry_fee: str, exit_fee: str) -> None:
    row = only_row(position())
    fees = FEE_MODELS[model]
    assert fees.fee(row.entry_levels) == Decimal(entry_fee)
    assert fees.fee(row.exit_levels) == Decimal(exit_fee)
    expected = exact_div(
        Decimal(45) - Decimal(entry_fee) - Decimal(exit_fee) - Decimal(40),
        Decimal(40) + Decimal(entry_fee),
    )
    assert position_return(row, "kickoff", model) == expected
    if model == "gross":
        assert expected == Decimal("0.125")


@pytest.mark.parametrize(
    ("markets", "outcome", "gross"),
    [
        (market("tokA"), "won", "1.5"),  # payout 100 on cost 40
        (market("tokB"), "lost", "-1"),  # payout 0
        (market(None, ResolutionKind.FIFTY_FIFTY), "half", "0.25"),  # payout 50
        (market(None), None, None),
        (market(None, ResolutionKind.UNKNOWN), None, None),
    ],
)
def test_resolution_payout_and_unresolved(
    markets: MarketIndex, outcome: str | None, gross: str | None
) -> None:
    row = only_row(position(), markets)
    assert row.outcome == outcome
    ret = position_return(row, "resolution", "gross")
    assert ret == (None if gross is None else Decimal(gross))
    if outcome is not None:
        us_fee = Decimal("1.67")  # resolution pays no exit fee
        payout = Decimal(gross or 0) * 40 + 40
        assert position_return(row, "resolution", "us") == exact_div(
            payout - us_fee - 40, 40 + us_fee
        )
    (res,) = [s for s in summarise([row]) if s.sport == "all" and s.exit == "resolution"]
    assert (res.n_positions, res.excluded) == ((0, {"unresolved": 1}) if gross is None else (1, {}))


# --- criterion 3: partial and missing kickoff exits ---------------------------------


def test_partial_exit_values_remainder_below_best_bid() -> None:
    row = only_row(position(exit=(("0.45", "60"),)))
    assert row.exit_status == "partial"
    assert row.exit_remainder_price == Decimal("0.40")
    # proceeds 60*0.45 + 40*0.40 = 43 on cost 40
    assert position_return(row, "kickoff", "gross") == Decimal("0.075")


@pytest.mark.parametrize(("exit", "flag"), [("no_book", "exit_no_book"), (None, "exit_missing")])
def test_exit_without_fill_is_excluded_from_kickoff_only(exit: str | None, flag: str) -> None:
    row = only_row(position(exit=exit))
    by_exit = {s.exit: s for s in summarise([row]) if s.sport == "all"}
    assert (by_exit["kickoff"].n_positions, by_exit["kickoff"].excluded) == (0, {flag: 1})
    assert by_exit["kickoff"].mean_return["us"] is None
    assert (by_exit["resolution"].n_positions, by_exit["resolution"].excluded) == (1, {})


@pytest.mark.parametrize(
    ("new_kickoff", "in_play"),
    [(K - timedelta(minutes=30), True), (K + timedelta(minutes=30), False)],
)
def test_exit_after_a_kickoff_moved_earlier_is_flagged(new_kickoff: object, in_play: bool) -> None:
    markets = market()
    markets.apply(
        make_lifecycle(
            3,
            from_state="watching",
            to_state="watching",
            previous_game_start_at=K,
            new_game_start_at=new_kickoff,
        )
    )
    assert only_row(position(), markets).exit_in_play is in_play


# --- criterion 4: funnel ----------------------------------------------------------


def test_funnel_stages_sum_to_their_parents() -> None:
    events = [
        *position(),  # filled entry (its exit is not an entry result)
        *position(entry_result="no_book"),
        *position(with_intent=False),  # held by the strategy
    ]
    counts = {
        "engine": {"not_in_set": 2, "rule:small": 1},
        "strategy": {"held": 1, "no_kickoff": 0},
    }
    f = funnel(run_of(events, 6, **counts))
    assert [(s.name, s.total, dict(s.parts)) for s in f.stages] == [
        ("orders_seen", 6, {"not_in_set": 2, "rule:small": 1, "signals": 3}),
        ("signals", 3, {"held": 1, "no_kickoff": 0, "intents": 2}),
        (
            "intents",
            2,
            {"filled": 1, "no_book": 1, "no_liquidity": 0, "retention": 0, "blocked": 0},
        ),
    ]
    assert all(s.unaccounted == 0 for s in f.stages)

    raw = {"engine": {**counts["engine"], "signal": 3}, "strategy": {"held": 1, "intent": 2}}
    assert funnel(run_of(events, 6, **raw)).stages[0].parts == f.stages[0].parts
    with pytest.raises(ValueError, match="signal=2"):
        funnel(run_of(events, 6, engine={"signal": 2}))

    lossy = funnel(run_of(events, 7, **counts))
    assert lossy.stages[0].unaccounted == 1
    assert "unaccounted 1" in format_report([], [lossy])


# --- criterion 5: interval and thin -----------------------------------------------


def test_cluster_bootstrap_is_seeded_and_degenerate_on_constant_returns() -> None:
    tenth = Decimal("0.1")
    assert cluster_bootstrap([[tenth] * 4]) == (tenth, tenth)
    mixed = [[Decimal(i % 7) / 10, Decimal(-1)] for i in range(40)]
    lo, hi = cluster_bootstrap(mixed)
    assert lo < hi
    assert cluster_bootstrap(mixed) == (lo, hi)
    assert cluster_bootstrap(mixed, seed=1) != (lo, hi)


def _row(
    cid: str, *, sport: str = "soccer", wallet: str = W1, exit_price: str = "0.45"
) -> LedgerRow:
    return LedgerRow(
        following="all",
        delay_s=170,
        sport=sport,
        condition_id=cid,
        token_id=f"{cid}-yes",
        wallet=wallet,
        rank=1,
        entry_at=ENTRY_AT,
        entry_levels=_levels((("0.40", "100"),)),
        exit_status="filled",
        exit_at=EXIT_AT,
        exit_levels=_levels(((exit_price, "100"),)),
        exit_remainder_price=None,
        exit_in_play=False,
        outcome="won",
    )


@pytest.mark.parametrize(("n_markets", "thin"), [(29, True), (30, False)])
def test_rows_under_30_markets_are_thin(n_markets: int, thin: bool) -> None:
    rows = [_row(f"0xc{i}") for i in range(n_markets)]
    summary = summarise(rows)
    assert {(s.n_markets, s.thin) for s in summary} == {(n_markets, thin)}
    assert all(s.interval is not None and s.interval[0] == s.interval[1] for s in summary)


def test_summarise_groups_by_sport_with_all() -> None:
    rows = [_row("0xc1"), _row("0xc1", wallet=W2, exit_price="0.30"), _row("0xc2", sport="nba")]
    kickoff = {s.sport: s for s in summarise(rows) if s.exit == "kickoff"}
    assert list(kickoff) == ["all", "nba", "soccer"]
    assert (kickoff["all"].n_positions, kickoff["all"].n_markets, kickoff["all"].n_wallets) == (
        3,
        2,
        2,
    )
    soccer = kickoff["soccer"]
    assert soccer.hit_rate == Decimal("0.5")
    assert soccer.mean_return["gross"] == Decimal("-0.0625")  # mean of +0.125 and -0.25


def test_csv_ledger_and_text_table() -> None:
    rows = [_row("0xc1"), _row("0xc2", sport="nba")]
    out = io.StringIO()
    write_ledger_csv(rows, out)
    records = list(csv.DictReader(io.StringIO(out.getvalue())))
    assert [r["condition_id"] for r in records] == ["0xc1", "0xc2"]
    assert Decimal(records[0]["kickoff_gross"]) == Decimal("0.125")
    assert Decimal(records[0]["resolution_gross"]) == Decimal("1.5")

    text = format_report(summarise(rows), [funnel(run_of(position()))])
    assert "12.5%" in text and "thin" in text
    assert "orders_seen 1 = signals 1 | signals 1 = intents 1 | intents 1 = filled 1" in text


# --- phase 4 B1: watcher exits and the risk funnel ----------------------------------

LATE = timedelta(minutes=10)


def _later(event: EventBase, by: timedelta) -> EventBase:
    return event.model_copy(update={"ts": event.ts + by})


def _late_retry() -> list[EventBase]:
    """The scheduled exit found no book; a watcher sold later, in play."""
    events = position()
    return [*events[:3], *(_later(e, LATE) for e in events[3:])]


def _partial_then_retry() -> list[EventBase]:
    """The scheduled exit sold 60; a watcher sold the other 40 later."""
    events = position(exit=(("0.45", "60"),))
    first = events[3]
    assert isinstance(first, OrderIntent)
    again = first.model_copy(update={"event_id": uuid4(), "ts": first.ts + LATE})
    return [*events, again, _filled(again, _levels((("0.30", "40"),)), Side.SELL, Decimal(100))]


@pytest.mark.parametrize(
    ("events", "unsent", "status", "exit_levels"),
    [
        (_late_retry(), "no_book", "no_book", ""),
        (position(exit=None)[:3], "no_liquidity", "no_liquidity", ""),
        (position(exit=None)[:3], None, "missing", ""),
        (_partial_then_retry(), None, "partial", "0.45x60"),
    ],
    ids=["late-retry", "never-sent", "not-probed", "partial-then-retry"],
)
def test_kickoff_exit_is_the_scheduled_one(
    events: list[EventBase], unsent: ExitStatus | None, status: str, exit_levels: str
) -> None:
    entry = events[1]
    probed: dict[UUID, ExitStatus] = {} if unsent is None else {entry.event_id: unsent}
    (row,) = ledger(replace(run_of(events), unsent_exits=probed), market())
    assert (row.exit_status, row.exit_at) == (status, EXIT_AT)
    assert ";".join(f"{lv.price}x{lv.size}" for lv in row.exit_levels) == exit_levels
    late = [u.entry_intent_id for u in unsent_exits(events)]
    assert late == ([] if status == "partial" else [entry.event_id])


def _decision(
    intent: EventBase, verdict: RiskVerdict, size: str, *reasons: RiskReason
) -> RiskDecision:
    assert isinstance(intent, OrderIntent)
    return RiskDecision(
        ts=intent.ts,
        source=Component.RISK,
        payload=RiskDecisionPayload(
            intent_id=intent.event_id,
            portfolio="p1",
            verdict=verdict,
            requested_size=intent.payload.size,
            approved_size=Decimal(size),
            reasons=reasons,
        ),
    )


def test_funnel_counts_risk_verdicts_and_watchers() -> None:
    filled, rejected, blocked = position(), position(entry_result="no_book"), position()[:2]
    events = [
        *filled,
        _decision(filled[1], "approved", "100"),
        _decision(filled[3], "approved", "100"),  # the exit: not an entry verdict
        *rejected,
        _decision(rejected[1], "resized", "50", "per_market"),
        *blocked,
        _decision(blocked[1], "blocked", "0", "per_market", "total"),
    ]
    risk = {"approved": 2, "resized": 1, "blocked": 1, "per_market": 2, "total": 1}
    watchers = {"exit_at": 1, "no_quote": 3, "settled": 1, "mystery": 2}
    f = funnel(run_of(events, 3, risk=risk, watchers=watchers))
    intents, verdicts = f.stages[2:]
    assert (intents.total, dict(intents.parts)["filled"], dict(intents.parts)["blocked"]) == (
        3,
        1,
        1,
    )
    assert dict(verdicts.parts) == {"approved": 1, "resized": 1, "blocked:per_market+total": 1}
    assert intents.unaccounted == verdicts.unaccounted == 0
    text = format_report([], [f])
    assert "risk 3 = approved 1 + resized 1 + blocked:per_market+total 1" in text
    assert "Watchers:\nall 170s: exit_at 1, take_profit 0" in text
    assert text.rstrip().endswith("settled 1, unresolved 0, mystery 2")

    with pytest.raises(ValueError, match="risk counter"):
        funnel(run_of(events, 3, risk={"approved": 1}))


def test_exit_on_the_first_tick_after_its_time_is_the_scheduled_one() -> None:
    events = _late_retry()  # exit sold LATE after its time
    tick = Tick(ts=events[3].ts, source=Component.BACKTEST)  # the first tick after the time
    events = [*events[:3], tick, *events[3:]]
    (row,) = ledger(run_of(events), market())
    assert row.exit_status == "filled"
    assert unsent_exits(events) == []
