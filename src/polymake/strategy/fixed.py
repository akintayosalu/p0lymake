"""Fixed-edge BUY strategies: limit at the smart vwap + 3c, sized per version.

``fixed@1``: $100 per entry, sold 2 minutes before kickoff (PD6). ``fixed@2``: 1% of the
portfolio's equity per entry, held to the result (PD3, PD4); under 5 shares is skipped.
Constants are pinned per version; changing one means a new version. The limit is rounded
half-up to the 0.01 tick before the 0.99 cap, and the size is floored to 2 dp, so the
notional never exceeds the target.

Plans: docs/plans/phase3-signals.md step T1, docs/plans/phase4-paper.md step S1.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

from polymake.contracts.plugins import EntryOrder, RuleSkip
from polymake.events.market import MarketContext
from polymake.events.order import ExitPlan
from polymake.events.primitives import Side, exact_div
from polymake.events.signal import SmartFlowSignalPayload

__all__ = ["FixedV1", "FixedV2"]

_EDGE = Decimal("0.03")
_TICK = Decimal("0.01")
_MAX_LIMIT = Decimal("0.99")
_SIZE_STEP = Decimal("0.01")

_V1_NOTIONAL = Decimal(100)
_V1_EXIT_LEAD = timedelta(minutes=2)

_V2_EQUITY_FRACTION = Decimal("0.01")
_V2_MIN_SHARES = Decimal(5)


def _limit(vwap: Decimal) -> Decimal:
    return min((vwap + _EDGE).quantize(_TICK, ROUND_HALF_UP), _MAX_LIMIT)


def _size(notional: Decimal, limit: Decimal) -> Decimal:
    return exact_div(notional, limit).quantize(_SIZE_STEP, ROUND_FLOOR)


class FixedV1:
    @property
    def definition_id(self) -> str:
        return "fixed"

    @property
    def version(self) -> str:
        return "1"

    def entry(
        self, signal: SmartFlowSignalPayload, market: MarketContext, equity: Decimal
    ) -> EntryOrder | RuleSkip:
        if signal.side is not Side.BUY:
            return RuleSkip("side")
        if market.kickoff_at is None:
            return RuleSkip("no_kickoff")
        limit = _limit(signal.trade_vwap)
        return EntryOrder(
            size=_size(_V1_NOTIONAL, limit),
            limit_price=limit,
            exit_plan=ExitPlan(exit_at=market.kickoff_at - _V1_EXIT_LEAD),
        )


class FixedV2:
    @property
    def definition_id(self) -> str:
        return "fixed"

    @property
    def version(self) -> str:
        return "2"

    def entry(
        self, signal: SmartFlowSignalPayload, market: MarketContext, equity: Decimal
    ) -> EntryOrder | RuleSkip:
        if signal.side is not Side.BUY:
            return RuleSkip("side")
        limit = _limit(signal.trade_vwap)
        size = _size(equity * _V2_EQUITY_FRACTION, limit)
        if size < _V2_MIN_SHARES:
            return RuleSkip("small")
        return EntryOrder(size=size, limit_price=limit, exit_plan=ExitPlan(exit_at=None))
