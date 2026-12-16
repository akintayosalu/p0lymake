"""Plugin contracts: final WalletScorer and ScoringInput (phase2 S2); provisional rest (S9).

Pyright-strict assignability is checked by ``uv run pyright``; runtime tests cover
validation, immutability and the no-lookahead contract.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.contracts import plugins as plugins_module
from polymake.contracts import venue as venue_module
from polymake.contracts.plugins import (
    PluginRef,
    ScoringInput,
    SignalProposal,
    SignalRule,
    WalletScorer,
)
from polymake.contracts.venue import OrderAck, OrderRequest, Venue, VenueMode
from polymake.events import WalletPosition, WalletScore
from polymake.events.marketdata import TradeObserved
from tests.conftest import T0, make_trade, t


def _request_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "client_order_id": "c1",
        "venue_market_ref": "m1",
        "side": "BUY",
        "price": Decimal("0.5"),
        "size": Decimal("10"),
    }
    base.update(overrides)
    return base


def _request(**overrides: Any) -> OrderRequest:
    return OrderRequest(**_request_kwargs(**overrides))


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


class NoopRule:
    def __init__(self) -> None:
        self.resets = 0

    @property
    def definition_id(self) -> str:
        return "noop"

    @property
    def version(self) -> str:
        return "1"

    def evaluate(
        self,
        trade: TradeObserved,
        wallet_scores: Mapping[str, Decimal],
        *,
        now: datetime,
    ) -> Sequence[SignalProposal]:
        return ()

    def reset(self) -> None:
        self.resets += 1


# Criterion 1
@pytest.mark.parametrize("size", ["0", "-1"])
def test_order_request_rejects_non_positive_size(size: str) -> None:
    with pytest.raises(ValidationError):
        _request(size=size)


@pytest.mark.parametrize("price", ["1.2", "-0.1"])
def test_order_request_rejects_out_of_range_price(price: str) -> None:
    with pytest.raises(ValidationError):
        _request(price=price)


def test_order_request_rejects_float_price() -> None:
    with pytest.raises(ValidationError):
        _request(price=0.5)


def test_order_request_accepts_price_boundaries() -> None:
    assert _request(price="0").price == Decimal("0")
    assert _request(price="1").price == Decimal("1")


def test_valid_order_request_is_frozen_and_keeps_decimals() -> None:
    req = _request()
    assert req.price == Decimal("0.5")
    assert req.size == Decimal("10")
    with pytest.raises(ValidationError):
        req.size = Decimal("5")  # type: ignore[misc]


def test_order_request_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        _request(bogus=1)


# Criterion 2
def test_venue_mode_has_exactly_paper_and_live() -> None:
    assert {m.name for m in VenueMode} == {"PAPER", "LIVE"}


# Criterion 3
async def test_fake_venue_is_assignable_and_records_calls() -> None:
    fake = FakeVenue()
    venue: Venue = fake
    assert venue.mode is VenueMode.PAPER
    req = _request()
    ack = await venue.place_order(req)
    await venue.cancel_order(ack.venue_order_id)
    assert fake.calls == [("place", req), ("cancel", "v1")]
    assert await venue.open_orders() == ()


# Criterion 4
def test_wallet_scorer_selects_only_wallets_with_positions() -> None:
    scorer: WalletScorer = HasPositionScorer()
    data = ScoringInput(positions={WALLET_A: [_position()], WALLET_B: []}, trades={}, closes={})
    result = scorer.score(data, as_of=T0)
    assert [w.wallet for w in result] == [WALLET_A]
    assert isinstance(result[0], WalletScore)


def test_wallet_scorer_empty_input_selects_nothing() -> None:
    scorer: WalletScorer = HasPositionScorer()
    assert list(scorer.score(ScoringInput(positions={}, trades={}, closes={}), as_of=T0)) == []


# Criterion 5
def test_signal_rule_is_assignable_and_reset_exists() -> None:
    fake = NoopRule()
    rule: SignalRule = fake
    assert rule.evaluate(make_trade(1), {}, now=T0) == ()
    rule.reset()
    assert fake.resets == 1
    assert callable(SignalRule.reset)


# Criterion 6
def test_plugin_ref_builds_for_both_kinds() -> None:
    ref = PluginRef(kind="signal_rule", definition_id="d", version="1")
    assert (ref.kind, ref.definition_id, ref.version) == ("signal_rule", "d", "1")
    assert PluginRef(kind="wallet_scorer", definition_id="d", version="1").kind == "wallet_scorer"


def test_plugin_ref_rejects_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        PluginRef.model_validate({"kind": "other", "definition_id": "d", "version": "1"})


def test_plugin_ref_is_frozen() -> None:
    ref = PluginRef(kind="signal_rule", definition_id="d", version="1")
    with pytest.raises(ValidationError):
        ref.version = "2"  # type: ignore[misc]


# Criterion 7
@pytest.mark.parametrize("module", [venue_module, plugins_module])
def test_module_docstrings_are_marked_provisional(module: Any) -> None:
    assert module.__doc__ is not None
    assert module.__doc__.startswith("PROVISIONAL:")


def _proposal(strength: Any) -> SignalProposal:
    return SignalProposal.model_validate(
        {"token_id": "tok", "side": "BUY", "strength": strength, "reason": "r"}
    )


@pytest.mark.parametrize("bad", [0.5, 1.0, True, False, 1])
def test_signal_proposal_strength_rejects_float_bool_int(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _proposal(bad)


def test_signal_proposal_strength_accepts_decimal_and_str() -> None:
    assert _proposal(Decimal("0.75")).strength == Decimal("0.75")
    assert _proposal("0.75").strength == Decimal("0.75")
    assert isinstance(_proposal("2.50").strength, Decimal)
    assert str(_proposal("2.50").strength) == "2.50"
