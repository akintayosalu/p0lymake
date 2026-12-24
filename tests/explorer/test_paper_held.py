"""``PaperBook.held``: closed trades and open positions in exact money."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from polymake.explorer.paper import PaperBook
from tests.conftest import T0
from tests.explorer.paper_events import DEFAULT, LIMITS, W1, entry, exit_, market, settled, us_fee

D = Decimal
H = timedelta(hours=1)


def test_held_splits_entry_fees_from_every_fee_paid() -> None:
    events = [
        market(),
        *entry(),  # tokA: 100 at 0.40, fee 1.67
        *exit_(1, "40", "0.70", "0.58", T0 - H),  # sells 40: releases 40% of the entry fee
        *entry(token="tokB", n=1),
        settled("100", "1", T0 + 2 * H, token="tokB", n=1),
    ]
    closed, held = PaperBook(events, LIMITS, DEFAULT, us_fee).held("f1")
    assert (closed.token_id, closed.closed_at, closed.closed_by) == (
        "tokB",
        T0 + 2 * H,
        ("settled won",),
    )
    fee = D("1.67")
    assert (closed.shares, closed.cost, closed.entry_fees, closed.fees) == (100, 40, fee, fee)
    assert closed.realized == D("58.33")
    assert (held.token_id, held.closed_at, held.closed_by) == ("tokA", None, ("take_profit",))
    assert (held.shares, held.cost, held.entry_fees) == (60, 24, D("1.002"))
    assert held.fees == D("2.25")  # the entry fee and the partial exit's fee
    assert held.realized == D("10.752")  # 28 - 0.58 - 16 - 0.668
    assert (held.wallet, closed.wallet) == (W1, W1)
