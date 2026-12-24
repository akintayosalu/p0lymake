"""``follow@1`` and ``follow@2``: copy a smart wallet's pre-kickoff moneyline BUY.

Parameters are pinned per version (hard rule 6); the versions differ only in the
minimum order notional. Checks run in this order and the first failure is the skip
reason: ``side``, ``market_type``, ``no_kickoff``, ``too_late``, ``price_band``,
``small``, ``two_sided``, ``repeat``. Every BUY passed to ``evaluate`` is remembered for
``two_sided``, whether or not it was proposed; state holds only trades already seen.

Plan: docs/plans/phase3-signals.md step G2.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import timedelta
from decimal import Decimal
from functools import partial

from polymake.contracts.plugins import (
    Description,
    RuleSkip,
    SignalProposal,
    SignalRule,
    SmartTrade,
)
from polymake.events.primitives import Side

__all__ = ["DESCRIPTIONS", "RULES", "SKIPS", "FollowRule"]

_MIN_NOTIONAL: Mapping[str, Decimal] = {"1": Decimal(25), "2": Decimal(1000)}
_MARKET_TYPE = "moneyline"
_CUTOFF = timedelta(minutes=10)
_MIN_PRICE = Decimal("0.10")
_MAX_PRICE = Decimal("0.90")

_Key = tuple[str, str]
"""(wallet, condition_id)"""


class FollowRule:
    def __init__(self, version: str) -> None:
        if version not in _MIN_NOTIONAL:
            raise ValueError(f"no follow rule version {version!r}")
        self._version = version
        self._bought: dict[_Key, set[str]] = {}
        self._proposed: set[_Key] = set()

    @property
    def definition_id(self) -> str:
        return "follow"

    @property
    def version(self) -> str:
        return self._version

    @property
    def min_notional(self) -> Decimal:
        return _MIN_NOTIONAL[self._version]

    def evaluate(self, trade: SmartTrade) -> SignalProposal | RuleSkip:
        order = trade.order
        if order.side is not Side.BUY:
            return RuleSkip("side")
        key = (order.wallet, order.condition_id)
        earlier = self._bought.setdefault(key, set())
        two_sided = bool(earlier - {order.token_id})
        earlier.add(order.token_id)

        kickoff = trade.market.kickoff_at
        notional = order.size * order.vwap
        if trade.market.market_type != _MARKET_TYPE:
            return RuleSkip("market_type")
        if kickoff is None:
            return RuleSkip("no_kickoff")
        if order.seen_at > kickoff - _CUTOFF:
            return RuleSkip("too_late")
        if not _MIN_PRICE <= order.vwap <= _MAX_PRICE:
            return RuleSkip("price_band")
        if notional < self.min_notional:
            return RuleSkip("small")
        if two_sided:
            return RuleSkip("two_sided")
        if key in self._proposed:
            return RuleSkip("repeat")
        self._proposed.add(key)
        return SignalProposal(
            token_id=order.token_id, side=Side.BUY, strength=notional, reason="follow"
        )

    def reset(self) -> None:
        self._bought.clear()
        self._proposed.clear()


RULES: Mapping[tuple[str, str], Callable[[], SignalRule]] = {
    ("follow", v): partial(FollowRule, v) for v in _MIN_NOTIONAL
}


def _cents(price: Decimal) -> str:
    return f"{price * 100:.0f}"


def _describe(version: str) -> Description:
    notional = f"${_MIN_NOTIONAL[version]:,.0f}"
    minutes = f"{_CUTOFF.total_seconds() / 60:.0f} min"
    band = f"{_cents(_MIN_PRICE)}\N{EN DASH}{_cents(_MAX_PRICE)}¢"
    text = (
        f"Copies a smart wallet's {_MARKET_TYPE} BUY when we see it at least {minutes} before "
        f"kickoff, its average price is {band} and its size times price is at least {notional}. "
        "Skips two-sided buys (the wallet already bought another outcome of that market) and "
        "repeats (this wallet and market already produced a signal)."
    )
    points = (
        f"A smart wallet's {_MARKET_TYPE} BUY",
        f"Seen at least {minutes} before kickoff",
        f"Average price {band}",
        f"Size times price at least {notional}",
        "Skips two-sided buys (the wallet already bought another outcome of that market)",
        "Skips repeats (this wallet and market already produced a signal)",
    )
    return Description(short=f"Copy pre-kickoff buys ≥ {notional}", text=text, points=points)


DESCRIPTIONS: Mapping[tuple[str, str], Description] = {
    ("follow", v): _describe(v) for v in _MIN_NOTIONAL
}


def _skips(version: str) -> Mapping[str, str]:
    """Each skip reason in plain English."""
    return {
        "side": "a sell (only buys are copied)",
        "market_type": f"not a {_MARKET_TYPE} market",
        "no_kickoff": "kickoff time unknown",
        "too_late": f"seen < {_CUTOFF.total_seconds() / 60:.0f} min before kickoff",
        "price_band": f"price outside {_cents(_MIN_PRICE)}\N{EN DASH}{_cents(_MAX_PRICE)}¢",
        "small": f"below the minimum size (${_MIN_NOTIONAL[version]:,.0f})",
        "two_sided": "the wallet already bought another outcome of this market",
        "repeat": "this wallet and market already produced a signal",
    }


SKIPS: Mapping[tuple[str, str], Mapping[str, str]] = {
    ("follow", v): _skips(v) for v in _MIN_NOTIONAL
}
