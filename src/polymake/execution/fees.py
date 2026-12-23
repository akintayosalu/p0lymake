"""Taker fee models: ``theta x sum(size x p x (1 - p))`` over a fill's levels.

One fill is rounded once, half-even, to the venue's places (US: the cent; International:
5 dp). Sources: docs/polymarket/phase3-signals-backtest.md, docs/polymarket/phase4-paper.md.

Plan: docs/plans/phase4-paper.md step E1 (PD8).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Final

from polymake.events.order import FillLevel

__all__ = ["INTL_TAKER", "US_TAKER", "FeeModel"]


@dataclass(frozen=True)
class FeeModel:
    theta: Decimal
    places: int

    def fee(self, levels: Iterable[FillLevel]) -> Decimal:
        raw = self.theta * sum((lv.size * lv.price * (1 - lv.price) for lv in levels), Decimal(0))
        return raw.quantize(Decimal(1).scaleb(-self.places), rounding=ROUND_HALF_EVEN)


US_TAKER: Final = FeeModel(Decimal("0.0695"), 2)
INTL_TAKER: Final = FeeModel(Decimal("0.05"), 5)
