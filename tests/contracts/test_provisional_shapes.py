"""S9: provisional Venue, WalletScorer, SignalRule, PluginRef (plan section 2.5, S9).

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
from polymake.contracts.plugins import PluginRef, SignalProposal, SignalRule, WalletScorer
from polymake.contracts.venue import OrderAck, OrderRequest, Venue, VenueMode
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


class CountingScorer:
    @property
    def definition_id(self) -> str:
        return "count"

    @property
    def version(self) -> str:
        return "1"

    def score(
        self,
        trades_by_wallet: Mapping[str, Sequence[TradeObserved]],
        *,
        as_of: datetime,
    ) -> Mapping[str, Decimal]:
        return {
            wallet: Decimal(sum(1 for tr in trades if tr.ts <= as_of))
            for wallet, trades in trades_by_wallet.items()
        }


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
def test_wallet_scorer_no_lookahead_contract() -> None:
    scorer: WalletScorer = CountingScorer()
    before = make_trade(1, ts=t(-1))
    after = make_trade(2, ts=t(1))
    scores = scorer.score({"w": [before, after]}, as_of=T0)
    assert scores == {"w": Decimal(1)}


def test_wallet_scorer_counts_trade_exactly_at_as_of() -> None:
    scorer: WalletScorer = CountingScorer()
    at = make_trade(1, ts=T0)
    assert scorer.score({"w": [at]}, as_of=T0) == {"w": Decimal(1)}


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
