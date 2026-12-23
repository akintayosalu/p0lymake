"""The risk gate's verdict on one order intent.

``approved`` keeps the requested size, ``resized`` shrinks it (never to zero, and to at
most 2 decimal places, like any entry size) and ``blocked`` sets it to zero; only
``resized`` and ``blocked`` carry reasons. The OMS acts on approved and resized decisions.

Plan: docs/plans/phase4-paper.md section 2.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polymake.events.base import EventBase
from polymake.events.primitives import PositiveSize, Size

__all__ = ["RiskDecision", "RiskDecisionPayload", "RiskReason", "RiskVerdict"]

_CENT = Decimal("0.01")

RiskVerdict = Literal["approved", "resized", "blocked"]
RiskReason = Literal[
    "per_market", "per_sport", "total", "open_positions", "daily_loss", "kill_switch", "min_size"
]


class RiskDecisionPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent_id: UUID
    portfolio: str = Field(min_length=1)
    verdict: RiskVerdict
    requested_size: PositiveSize
    approved_size: Size
    reasons: tuple[RiskReason, ...] = ()

    @model_validator(mode="after")
    def _size_matches_verdict(self) -> Self:
        if self.verdict == "approved" and (
            self.approved_size != self.requested_size or self.reasons
        ):
            raise ValueError("approved keeps the requested size and has no reasons")
        if self.verdict == "resized" and not (0 < self.approved_size < self.requested_size):
            raise ValueError("resized needs 0 < approved_size < requested_size")
        if self.verdict == "resized" and self.approved_size != self.approved_size.quantize(_CENT):
            raise ValueError("a resized entry has at most 2 decimal places")
        if self.verdict == "blocked" and self.approved_size != 0:
            raise ValueError("blocked has approved_size 0")
        if self.verdict != "approved" and not self.reasons:
            raise ValueError("resized and blocked need at least one reason")
        return self


class RiskDecision(EventBase):
    type: Literal["risk.decision"] = "risk.decision"
    schema_version: Literal[1] = 1
    payload: RiskDecisionPayload
