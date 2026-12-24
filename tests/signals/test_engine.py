"""Signal engine behaviour. Plan: docs/plans/phase3-signals.md step G1."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from polymake.contracts.plugins import PluginRef, RuleSkip, SignalProposal, SmartTrade
from polymake.events import (
    Component,
    SetRef,
    Side,
    SmartFlowSignal,
    SmartWalletSet,
    WalletScore,
    WalletTrade,
    WalletTradeSeen,
    WalletTradeSeenPayload,
)
from polymake.events.base import EventBase
from polymake.events.wallet import SmartWalletSetPayload
from polymake.signals.engine import Disposition, Following, SignalEngine
from polymake.signals.rules import UnknownRuleError
from tests.conftest import T0, make_discovered, make_lifecycle, t

W1 = "0x" + "1" * 40
W2 = "0x" + "2" * 40
W3 = "0x" + "3" * 40
TOY = PluginRef(kind="signal_rule", definition_id="toy", version="1")
SET_KEY = ("sports_pnl", "2")


class ToyRule:
    """BUY gives a proposal, SELL gives ``RuleSkip("side")``; records what it saw."""

    def __init__(self) -> None:
        self.seen: list[SmartTrade] = []

    @property
    def definition_id(self) -> str:
        return "toy"

    @property
    def version(self) -> str:
        return "1"

    def evaluate(self, trade: SmartTrade) -> SignalProposal | RuleSkip:
        self.seen.append(trade)
        if trade.order.side != Side.BUY:
            return RuleSkip("side")
        return SignalProposal(
            token_id=trade.order.token_id,
            side=Side.BUY,
            strength=trade.order.size * trade.order.vwap,
            reason="follow",
        )

    def reset(self) -> None:
        self.seen.clear()


class Rules:
    def __init__(self) -> None:
        self.made: list[ToyRule] = []

    def __call__(self, ref: PluginRef) -> ToyRule:
        assert ref == TOY
        self.made.append(ToyRule())
        return self.made[-1]


def smart_set(as_of: datetime, *wallets: str, n: int = 50) -> SmartWalletSet:
    scores = [
        WalletScore(wallet=w, score=Decimal(100 - i), n_markets=3, capped=False)
        for i, w in enumerate(wallets)
    ]
    return SmartWalletSet(
        event_id=UUID(int=n),
        ts=as_of,
        source=Component.WALLETS,
        payload=SmartWalletSetPayload(
            definition_id=SET_KEY[0],
            version=SET_KEY[1],
            as_of=as_of,
            candidates=len(wallets),
            wallets=tuple(scores),
        ),
    )


def order(
    wallet: str = W1,
    *,
    at: datetime = T0,
    seen: int = 170,
    side: Side = Side.BUY,
    condition_id: str = "0xcond1",
    n: int = 90,
) -> WalletTradeSeen:
    fill = WalletTrade(
        token_id="tokA",
        condition_id=condition_id,
        outcome_index=0,
        side=side,
        price=Decimal("0.40"),
        size=Decimal("100"),
        at=at,
        event_slug="e",
        tx_hash=f"0x{n:064x}",
    )
    seen_at = at + timedelta(seconds=seen)
    return WalletTradeSeen(
        event_id=UUID(int=n),
        ts=seen_at,
        source=Component.BACKTEST,
        payload=WalletTradeSeenPayload(wallet=wallet, fills=(fill,), seen_at=seen_at),
    )


async def feed(engine: SignalEngine, *events: EventBase) -> list[EventBase]:
    out: list[EventBase] = []
    for event in events:
        out.extend(await engine.handle(event))
    return out


def make_engine(*followings: Following) -> tuple[SignalEngine, Rules]:
    rules = Rules()
    return SignalEngine(followings, rules=rules), rules


def following(max_rank: int | None = None, name: str | None = "f1") -> Following:
    return Following(rule=TOY, set_key=SET_KEY, max_rank=max_rank, name=name)


async def test_order_by_set_member_emits_signal() -> None:
    f = following()
    engine, _ = make_engine(f)
    s1 = smart_set(T0 - timedelta(days=1), W1)
    trade = order()

    [signal] = await feed(engine, make_discovered(), s1, trade)

    assert isinstance(signal, SmartFlowSignal)
    p = signal.payload
    assert p.wallet_set == SetRef(definition_id="sports_pnl", version="2", as_of=s1.payload.as_of)
    assert (p.rule_id, p.rule_version, p.wallet, p.wallet_rank) == ("toy", "1", W1, 1)
    assert p.following == "f1"
    assert p.wallet_score == Decimal(100)
    assert (p.strength, p.trade_vwap, p.trade_size) == (Decimal(40), Decimal("0.40"), 100)
    assert signal.ts == p.seen_at == t(170)
    assert signal.causation_id == trade.event_id
    assert signal.source is Component.SIGNALS
    assert engine.counts[f] == Counter(signal=1)


@pytest.mark.parametrize(
    ("lag", "expected"),
    [(299, "signal"), (300, "not_in_set")],
)
async def test_set_needs_lag_before_order(lag: int, expected: str) -> None:
    f = following()
    engine, _ = make_engine(f)
    s1 = smart_set(T0 - timedelta(days=1), W1, n=51)
    s2 = smart_set(T0 - timedelta(seconds=lag), W2, n=52)

    out = await feed(engine, make_discovered(), s1, s2, order())

    assert engine.counts[f] == Counter({expected: 1})
    assert [type(e) for e in out] == ([SmartFlowSignal] if expected == "signal" else [])


async def test_no_set_old_enough_is_not_in_set() -> None:
    f = following()
    engine, _ = make_engine(f)

    await feed(engine, make_discovered(), smart_set(T0 - timedelta(seconds=299), W1), order())

    assert engine.counts[f] == Counter(not_in_set=1)


@pytest.mark.parametrize(
    ("max_rank", "expected"),
    [(None, "signal"), (2, "signal"), (1, "rank_filtered")],
)
async def test_rank_filter(max_rank: int | None, expected: str) -> None:
    f = following(max_rank)
    engine, rules = make_engine(f)

    out = await feed(
        engine, make_discovered(), smart_set(T0 - timedelta(days=1), W2, W1), order(W1)
    )

    assert engine.counts[f] == Counter({expected: 1})
    if expected == "signal":
        assert isinstance(out[0], SmartFlowSignal)
        assert out[0].payload.wallet_rank == 2
    else:
        assert (out, rules.made[0].seen) == ([], [])


async def test_rule_sees_market_as_known_when_seen() -> None:
    engine, rules = make_engine(following())
    moved = make_lifecycle(
        2,
        ts=t(200),
        from_state="watching",
        to_state="watching",
        previous_game_start_at=T0,
        new_game_start_at=T0 + timedelta(hours=2),
    )

    await feed(engine, make_discovered(), smart_set(T0 - timedelta(days=1), W1), order(), moved)

    [seen] = rules.made[0].seen
    assert seen.market.kickoff_at == T0
    assert seen.order.seen_at == t(170)


async def test_counts_are_per_following() -> None:
    open_, top1 = following(), following(1)
    engine, rules = make_engine(open_, top1)
    orders = [
        order(W1, n=91),
        order(W2, n=92),
        order(W3, n=93),
        order(W1, side=Side.SELL, n=94),
        order(W1, condition_id="0xother", n=95),
    ]

    out = await feed(engine, make_discovered(), smart_set(T0 - timedelta(days=1), W1, W2), *orders)

    assert engine.counts[open_] == Counter(
        signal=2, not_in_set=1, unknown_market=1, **{"rule:side": 1}
    )
    assert engine.counts[top1] == Counter(
        signal=1, rank_filtered=1, not_in_set=1, unknown_market=1, **{"rule:side": 1}
    )
    assert all(sum(c.values()) == len(orders) for c in engine.counts.values())
    assert len(out) == 3
    assert len({e.event_id for e in out}) == 3  # same order, two followings: distinct ids
    assert [len(r.seen) for r in rules.made] == [3, 2]


async def test_unknown_rule_raises_at_construction() -> None:
    ref = PluginRef(kind="signal_rule", definition_id="nope", version="1")
    with pytest.raises(UnknownRuleError):
        SignalEngine([Following(rule=ref, set_key=SET_KEY, max_rank=None)])


async def test_observer_sees_each_disposition_and_changes_nothing() -> None:
    other = Following(rule=TOY, set_key=("sports_pnl", "1"), name="other")
    top1, open_ = following(1, "top1"), following(None, "open")
    seen: list[Disposition] = []
    watched = SignalEngine([other, top1, open_], rules=Rules(), observer=seen.append)
    plain = SignalEngine([other, top1, open_], rules=Rules())
    events = [make_discovered(), smart_set(T0 - timedelta(days=1), W2, W1), order(W1)]

    out = await feed(watched, *events)

    assert out == await feed(plain, *events)
    assert watched.counts == plain.counts
    [signal] = out
    assert seen == [
        Disposition(other, UUID(int=90), "not_in_set", None, None),
        Disposition(top1, UUID(int=90), "rank_filtered", None, 2),
        Disposition(open_, UUID(int=90), "signal", signal.event_id, 2),
    ]
    assert Counter((d.following, d.disposition) for d in seen) == Counter(
        (f, k) for f, c in watched.counts.items() for k in c.elements()
    )
