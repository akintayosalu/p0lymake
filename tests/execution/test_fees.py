"""Taker fee models (plan docs/plans/phase4-paper.md, E1)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from polymake.events.order import FillLevel
from polymake.execution.fees import INTL_TAKER, US_TAKER, FeeModel

D = Decimal


@pytest.mark.parametrize(
    ("model", "levels", "fee"),
    [
        (US_TAKER, [("0.50", "100")], "1.74"),  # 1.7375
        (US_TAKER, [("0.50", "40")], "0.70"),  # 0.695: half to even, up
        (US_TAKER, [("0.50", "120")], "2.08"),  # 2.085: half to even, down
        (US_TAKER, [("0.01", "1")], "0.00"),  # tiny trades round to zero
        # Rounded once per fill: per level would be 1.74 + 2.61 = 4.35.
        (US_TAKER, [("0.49", "100"), ("0.50", "150")], "4.34"),
        (INTL_TAKER, [("0.50", "100")], "1.25000"),
        (INTL_TAKER, [("0.90", "100")], "0.45000"),
        (INTL_TAKER, [("0.25", "1")], "0.00938"),  # 0.009375: half to even, up
        (INTL_TAKER, [("0.25", "3")], "0.02812"),  # 0.028125: half to even, down
        (INTL_TAKER, [("0.25", "1"), ("0.25", "2")], "0.02812"),
        (FeeModel(D("0.0695"), 2), [], "0.00"),
    ],
)
def test_fee_is_theta_p_one_minus_p_rounded_half_even(
    model: FeeModel, levels: list[tuple[str, str]], fee: str
) -> None:
    got = model.fee(FillLevel(price=D(p), size=D(s)) for p, s in levels)
    assert (got, str(got)) == (D(fee), fee)
