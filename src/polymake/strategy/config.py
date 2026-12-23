"""Per-portfolio exit rules laid over a strategy's exit plan (PD4: off by default).

A target is the entry limit plus (take-profit) or minus (stop-loss) the configured cents,
clamped to the tradable range 0.01..0.99; a target that no longer lies on its side of the
limit after clamping is omitted, so the plan never exits at once.

Plan: docs/plans/phase4-paper.md step S1.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from polymake.events.order import ExitPlan

__all__ = ["ExitRules"]

_CENT = Decimal("0.01")
_MIN_PRICE = Decimal("0.01")
_MAX_PRICE = Decimal("0.99")


class ExitRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    take_profit_cents: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    stop_loss_cents: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)

    def overlay(self, plan: ExitPlan, limit: Decimal) -> ExitPlan:
        """``plan`` with the targets these rules set for an entry at ``limit``."""
        update: dict[str, Decimal | None] = {}
        if self.take_profit_cents is not None:
            tp = min(limit + self.take_profit_cents * _CENT, _MAX_PRICE)
            update["take_profit"] = tp if tp > limit else None
        if self.stop_loss_cents is not None:
            sl = max(limit - self.stop_loss_cents * _CENT, _MIN_PRICE)
            update["stop_loss"] = sl if sl < limit else None
        if not update:
            return plan
        return ExitPlan.model_validate({**plan.model_dump(), **update})
