"""Risk limits per paper portfolio.

Exposure limits are fractions of current equity; ``daily_loss`` is a fraction of the
bankroll.

Plan: docs/plans/phase4-paper.md step R1 (PD5).
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["PortfolioRisk", "RiskLimits"]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class RiskLimits(BaseModel):
    model_config = _FROZEN

    per_market: Decimal = Field(default=Decimal("0.03"), ge=0)
    per_sport: Decimal = Field(default=Decimal("0.25"), ge=0)
    total: Decimal = Field(default=Decimal("0.50"), ge=0)
    max_open: int = Field(default=25, ge=0)
    daily_loss: Decimal = Field(default=Decimal("0.05"), ge=0)
    """Realized loss on one UTC day that stops new entries for the rest of it."""
    min_shares: Decimal = Field(default=Decimal(5), gt=0)
    """Smallest entry the gate resizes to; below it the entry is blocked."""


class PortfolioRisk(BaseModel):
    model_config = _FROZEN

    bankroll: Decimal = Field(default=Decimal(10000), gt=0)
    limits: RiskLimits = RiskLimits()
