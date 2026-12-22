"""``fixed@1``: $100 BUY at the smart vwap + 3c, sold 2 minutes before kickoff (PD6).

Constants are pinned for version "1"; changing one means a new version. The limit is
rounded half-up to the 0.01 tick before the 0.99 cap, and the size is floored to 2 dp,
so the notional never exceeds $100.

Plan: docs/plans/phase3-signals.md step T1.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal

from polymake.contracts.plugins import EntryOrder, RuleSkip
from polymake.events.market import MarketContext
from polymake.events.order import ExitPlan
from polymake.events.primitives import Side, exact_div
from polymake.events.signal import SmartFlowSignalPayload

__all__ = ["FixedV1"]

_NOTIONAL = Decimal(100)
_EDGE = Decimal("0.03")
_TICK = Decimal("0.01")
_MAX_LIMIT = Decimal("0.99")
_SIZE_STEP = Decimal("0.01")
_EXIT_LEAD = timedelta(minutes=2)


class FixedV1:
    @property
    def definition_id(self) -> str:
        return "fixed"

    @property
    def version(self) -> str:
        return "1"

    def entry(self, signal: SmartFlowSignalPayload, market: MarketContext) -> EntryOrder | RuleSkip:
        if signal.side is not Side.BUY:
            return RuleSkip("side")
        if market.kickoff_at is None:
            return RuleSkip("no_kickoff")
        limit = min((signal.trade_vwap + _EDGE).quantize(_TICK, ROUND_HALF_UP), _MAX_LIMIT)
        size = exact_div(_NOTIONAL, limit).quantize(_SIZE_STEP, ROUND_FLOOR)
        return EntryOrder(
            size=size,
            limit_price=limit,
            exit_plan=ExitPlan(exit_at=market.kickoff_at - _EXIT_LEAD),
        )
