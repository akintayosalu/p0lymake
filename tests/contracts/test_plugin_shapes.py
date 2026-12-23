"""Plugin and venue contract shapes. Plan: docs/plans/phase3-signals.md step C3.

Protocol assignability is checked by ``uv run pyright`` (strict).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from polymake.contracts.plugins import (
    EntryOrder,
    PluginRef,
    RuleSkip,
    ScoringInput,
    SignalProposal,
    SignalRule,
    SmartTrade,
    Strategy,
    WalletScorer,
)
from polymake.contracts.venue import OrderAck, OrderRequest, Venue, VenueMode
from polymake.events import (
    ExitPlan,
    SetRef,
    Side,
    SmartFlowSignal,
    SmartFlowSignalPayload,
    Sport,
    WalletPosition,
    WalletScore,
    WalletTrade,
    WalletTradeSeenPayload,
    parse_event,
)
from polymake.events.market import MarketContext
from tests.conftest import T0, t

GOLDEN = Path(__file__).resolve().parent.parent / "fixtures" / "events" / "golden"


def _request() -> OrderRequest:
    return OrderRequest(
        client_order_id="c1",
        venue_market_ref="m1",
        side=Side.BUY,
        price=Decimal("0.5"),
        size=Decimal("10"),
    )


class FakeVenue:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    @property
    def name(self) -> str:
        return "fake"

    @property
    def mode(self) -> VenueMode:
        return VenueMode.PAPER

    async def place_order(self, request: OrderRequest) -> OrderAck:
        self.calls.append(("place", request))
        return OrderAck(client_order_id=request.client_order_id, venue_order_id="v1", status="open")

    async def cancel_order(self, venue_order_id: str) -> None:
        self.calls.append(("cancel", venue_order_id))

    async def open_orders(self) -> Sequence[OrderAck]:
        return ()


WALLET_A = "0x" + "a" * 40
WALLET_B = "0x" + "b" * 40


def _position() -> WalletPosition:
    return WalletPosition(
        token_id="tok",
        condition_id="0x" + "c" * 64,
        outcome_index=0,
        run="CLOSED",
        current_price=Decimal("1"),
        avg_price=Decimal("0.5"),
        total_size=Decimal("10"),
        realized_pnl=Decimal("5"),
        total_pnl=Decimal("5"),
        entry_fees_usdc=Decimal("0"),
        first_entry_at=t(-10),
        last_event_at=t(-1),
        end_date=None,
        slug="s",
        event_slug="e",
        negative_risk=False,
    )


class HasPositionScorer:
    @property
    def definition_id(self) -> str:
        return "has_position"

    @property
    def version(self) -> str:
        return "1"

    def score(self, data: ScoringInput, *, as_of: datetime) -> Sequence[WalletScore]:
        return [
            WalletScore(
                wallet=wallet,
                score=Decimal(len(positions)),
                n_markets=len(positions),
                capped=False,
            )
            for wallet, positions in data.positions.items()
            if len(positions) >= 1
        ]


KICKOFF = T0 + timedelta(hours=2)
MARKET = MarketContext(
    condition_id="0x" + "c" * 64,
    token_ids=("tok", "other"),
    kickoff_at=KICKOFF,
    sport=Sport.NBA,
    league="nba",
    market_type="moneyline",
)


class BuyOnlyRule:
    def __init__(self) -> None:
        self.resets = 0

    @property
    def definition_id(self) -> str:
        return "buy_only"

    @property
    def version(self) -> str:
        return "1"

    def evaluate(self, trade: SmartTrade) -> SignalProposal | RuleSkip:
        if trade.order.side != Side.BUY:
            return RuleSkip("side")
        return SignalProposal(
            token_id=trade.order.token_id,
            side=Side.BUY,
            strength=trade.order.size * trade.order.vwap,
            reason="follow",
        )

    def reset(self) -> None:
        self.resets += 1


class FixedStakeStrategy:
    @property
    def definition_id(self) -> str:
        return "fixed_stake"

    @property
    def version(self) -> str:
        return "1"

    def entry(
        self, signal: SmartFlowSignalPayload, market: MarketContext, equity: Decimal
    ) -> EntryOrder | RuleSkip:
        if market.kickoff_at is None:
            return RuleSkip("no_kickoff")
        limit = signal.trade_vwap + Decimal("0.03")
        return EntryOrder(
            size=Decimal(10), limit_price=limit, exit_plan=ExitPlan(exit_at=market.kickoff_at)
        )


def _smart_trade(side: Side) -> SmartTrade:
    fill = WalletTrade(
        token_id="tok",
        condition_id=MARKET.condition_id,
        outcome_index=0,
        side=side,
        price=Decimal("0.40"),
        size=Decimal("100"),
        at=T0,
        event_slug="e",
        tx_hash="0x" + "1" * 64,
    )
    order = WalletTradeSeenPayload(wallet=WALLET_A, fills=(fill,), seen_at=t(170))
    set_ref = SetRef(definition_id="sports_pnl", version="2", as_of=T0 - timedelta(days=1))
    return SmartTrade(order=order, set_ref=set_ref, score=Decimal("2900"), rank=1, market=MARKET)


def _signal() -> SmartFlowSignalPayload:
    event = parse_event((GOLDEN / "signal.smart_flow.json").read_text())
    assert isinstance(event, SmartFlowSignal)
    return event.payload


async def test_fake_venue_is_assignable_and_records_calls() -> None:
    fake = FakeVenue()
    venue: Venue = fake
    assert venue.mode is VenueMode.PAPER
    req = _request()
    ack = await venue.place_order(req)
    await venue.cancel_order(ack.venue_order_id)
    assert fake.calls == [("place", req), ("cancel", "v1")]
    assert await venue.open_orders() == ()


def test_wallet_scorer_selects_only_wallets_with_positions() -> None:
    scorer: WalletScorer = HasPositionScorer()
    data = ScoringInput(positions={WALLET_A: [_position()], WALLET_B: []}, trades={}, closes={})
    result = scorer.score(data, as_of=T0)
    assert [w.wallet for w in result] == [WALLET_A]
    assert isinstance(result[0], WalletScore)


def test_wallet_scorer_empty_input_selects_nothing() -> None:
    scorer: WalletScorer = HasPositionScorer()
    assert list(scorer.score(ScoringInput(positions={}, trades={}, closes={}), as_of=T0)) == []


def test_toy_rule_proposes_on_buy_and_skips_sell() -> None:
    fake = BuyOnlyRule()
    rule: SignalRule = fake
    assert rule.evaluate(_smart_trade(Side.BUY)) == SignalProposal(
        token_id="tok", side=Side.BUY, strength=Decimal("40.00"), reason="follow"
    )
    assert rule.evaluate(_smart_trade(Side.SELL)) == RuleSkip("side")
    rule.reset()
    assert fake.resets == 1


def test_toy_strategy_sizes_entry_or_skips_without_kickoff() -> None:
    strategy: Strategy = FixedStakeStrategy()
    signal = _signal()
    assert strategy.entry(signal, MARKET, Decimal(10000)) == EntryOrder(
        size=Decimal(10),
        limit_price=signal.trade_vwap + Decimal("0.03"),
        exit_plan=ExitPlan(exit_at=KICKOFF),
    )
    no_kickoff = MARKET.model_copy(update={"kickoff_at": None})
    assert strategy.entry(signal, no_kickoff, Decimal(10000)) == RuleSkip("no_kickoff")


@pytest.mark.parametrize("kind", ["wallet_scorer", "signal_rule", "strategy"])
def test_plugin_ref_builds_for_each_kind(kind: str) -> None:
    ref = PluginRef.model_validate({"kind": kind, "definition_id": "d", "version": "1"})
    assert (ref.kind, ref.definition_id, ref.version) == (kind, "d", "1")


def test_plugin_ref_rejects_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        PluginRef.model_validate({"kind": "other", "definition_id": "d", "version": "1"})
