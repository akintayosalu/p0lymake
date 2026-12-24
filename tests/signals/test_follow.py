"""``follow@1`` and ``follow@2`` rules. Plan: docs/plans/phase3-signals.md step G2."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from polymake.contracts.plugins import (
    PluginRef,
    RuleSkip,
    SignalProposal,
    SignalRule,
    SmartTrade,
)
from polymake.events import SetRef, Side, Sport, WalletTrade, WalletTradeSeenPayload
from polymake.events.market import MarketContext
from polymake.signals.rules import REGISTRY, UnknownRuleError, describe, skip_reasons
from polymake.signals.rules.follow import RULES, FollowRule
from tests.conftest import T0

K = T0 + timedelta(hours=2)
W = "0x" + "a" * 40
W2 = "0x" + "b" * 40
CID = "0xcond"
SET = SetRef(definition_id="sports_pnl", version="1", as_of=T0 - timedelta(days=1))


def _trade(
    *,
    wallet: str = W,
    token: str = "A",
    side: Side = Side.BUY,
    price: str = "0.50",
    size: str = "100",
    seen_at: Any = None,
    kickoff: Any = K,
    market_type: str | None = "moneyline",
) -> SmartTrade:
    fill = WalletTrade(
        token_id=token,
        condition_id=CID,
        outcome_index=0 if token == "A" else 1,
        side=side,
        price=Decimal(price),
        size=Decimal(size),
        at=T0,
        event_slug="nba-x-y",
        tx_hash=f"0x{token}{side}{price}{size}",
    )
    order = WalletTradeSeenPayload(
        wallet=wallet, fills=(fill,), seen_at=seen_at if seen_at is not None else T0
    )
    market = MarketContext(
        condition_id=CID,
        token_ids=("A", "B"),
        kickoff_at=kickoff,
        sport=Sport.NBA,
        league="nba",
        market_type=market_type,
    )
    return SmartTrade(order=order, set_ref=SET, score=Decimal(1), rank=1, market=market)


def _rule(version: str) -> SignalRule:
    return RULES[("follow", version)]()


@pytest.mark.parametrize("version", ["1", "2"])
def test_qualifying_order_proposes_buy_of_its_token(version: str) -> None:
    rule = _rule(version)
    result = rule.evaluate(
        _trade(token="B", price="0.40", size="2500", seen_at=K - timedelta(minutes=10))
    )
    assert result == SignalProposal(
        token_id="B", side=Side.BUY, strength=Decimal("1000.00"), reason="follow"
    )
    assert (rule.definition_id, rule.version) == ("follow", version)


@pytest.mark.parametrize(
    ("version", "over", "reason"),
    [
        ("1", {"side": Side.SELL}, "side"),
        ("1", {"market_type": "spread"}, "market_type"),
        ("1", {"market_type": None}, "market_type"),
        ("1", {"kickoff": None}, "no_kickoff"),
        ("1", {"seen_at": K - timedelta(minutes=9)}, "too_late"),
        ("1", {"price": "0.09", "size": "1000"}, "price_band"),
        ("1", {"price": "0.91", "size": "1000"}, "price_band"),
        ("1", {"price": "0.50", "size": "49.98"}, "small"),
        ("2", {"price": "0.50", "size": "1999.98"}, "small"),
        ("2", {"side": Side.SELL, "size": "1"}, "side"),
    ],
)
def test_skips(version: str, over: dict[str, Any], reason: str) -> None:
    assert _rule(version).evaluate(_trade(**over)) == RuleSkip(reason)


@pytest.mark.parametrize(("version", "size"), [("1", "50"), ("2", "2000")])
def test_minimum_notional_is_inclusive(version: str, size: str) -> None:
    assert isinstance(_rule(version).evaluate(_trade(size=size)), SignalProposal)


def test_versions_differ_only_in_minimum() -> None:
    assert (FollowRule("1").min_notional, FollowRule("2").min_notional) == (
        Decimal(25),
        Decimal(1000),
    )
    order = _trade(size="1000")  # $500
    assert isinstance(_rule("1").evaluate(order), SignalProposal)
    assert _rule("2").evaluate(order) == RuleSkip("small")


@pytest.mark.parametrize("first", [{}, {"size": "10"}, {"seen_at": K}])
def test_two_sided_counts_any_earlier_buy_of_the_wallet(first: dict[str, Any]) -> None:
    rule = _rule("1")
    rule.evaluate(_trade(token="A", **first))
    assert rule.evaluate(_trade(token="B")) == RuleSkip("two_sided")
    assert isinstance(rule.evaluate(_trade(wallet=W2, token="B")), SignalProposal)


def test_earlier_sell_is_not_two_sided() -> None:
    rule = _rule("1")
    rule.evaluate(_trade(token="A", side=Side.SELL))
    assert isinstance(rule.evaluate(_trade(token="B")), SignalProposal)


def test_repeat_until_reset() -> None:
    rule = _rule("1")
    assert isinstance(rule.evaluate(_trade()), SignalProposal)
    assert rule.evaluate(_trade(size="300")) == RuleSkip("repeat")
    rule.reset()
    assert isinstance(rule.evaluate(_trade(size="300")), SignalProposal)
    rule.reset()
    rule.evaluate(_trade(token="A"))
    rule.reset()
    assert isinstance(rule.evaluate(_trade(token="B")), SignalProposal)


@pytest.mark.parametrize(("version", "minimum"), [("1", Decimal(25)), ("2", Decimal(1000))])
def test_registry_resolves_both_follow_versions(version: str, minimum: Decimal) -> None:
    from polymake.contracts.plugins import PluginRef
    from polymake.signals.rules import resolve

    rule = resolve(PluginRef(kind="signal_rule", definition_id="follow", version=version))
    assert rule.version == version
    assert rule.min_notional == minimum  # type: ignore[attr-defined]


BAND = "10\N{EN DASH}90¢"


@pytest.mark.parametrize(
    ("version", "short", "in_text"),
    [
        ("1", "Copy pre-kickoff buys ≥ $25", ["10 min", BAND, "two-sided", "repeat", "$25"]),
        ("2", "Copy pre-kickoff buys ≥ $1,000", ["10 min", BAND, "$1,000"]),
    ],
)
def test_describe_follow(version: str, short: str, in_text: list[str]) -> None:
    d = describe(PluginRef(kind="signal_rule", definition_id="follow", version=version))
    assert d.short == short
    assert all(s in d.text for s in in_text), d.text


@pytest.mark.parametrize(
    "ref",
    [
        PluginRef(kind="signal_rule", definition_id="follow", version="9"),
        PluginRef(kind="wallet_scorer", definition_id="follow", version="1"),
    ],
)
def test_describe_unknown_rule(ref: PluginRef) -> None:
    with pytest.raises(UnknownRuleError):
        describe(ref)
    with pytest.raises(UnknownRuleError):
        skip_reasons(ref)


@pytest.mark.parametrize(
    ("version", "reason", "text"),
    [
        ("1", "too_late", "seen < 10 min before kickoff"),
        ("1", "price_band", f"price outside {BAND}"),
        ("1", "small", "below the minimum size ($25)"),
        ("2", "small", "below the minimum size ($1,000)"),
        ("2", "repeat", "this wallet and market already produced a signal"),
    ],
)
def test_skip_reasons_in_plain_english(version: str, reason: str, text: str) -> None:
    ref = PluginRef(kind="signal_rule", definition_id="follow", version=version)
    assert skip_reasons(ref)[reason] == text


def test_every_registered_rule_is_described() -> None:
    for d, v in REGISTRY:
        desc = describe(PluginRef(kind="signal_rule", definition_id=d, version=v))
        assert desc.short and desc.points
