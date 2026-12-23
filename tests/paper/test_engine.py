"""Paper engine: serial dispatch end to end, restore from the store, kill file, status."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from polymake.events.base import EventBase
from polymake.events.order import OrderFilled, OrderIntent
from polymake.events.position import PositionSettled
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal
from polymake.paper import file_kill_switch, format_status, status
from tests.paper.scenario import (
    W2,
    Harness,
    config,
    market,
    resolved,
    seen,
    smart_set,
    tick,
)

D = Decimal
ENTRY_FLOW = [SmartFlowSignal, OrderIntent, RiskDecision, OrderFilled]
# fixed@2: 1% of 10_000 at limit 0.43 is 232.55 shares, filled at the 0.42 ask (cost 97.671);
# US taker fee 0.0695 x 232.55 x 0.42 x 0.58 = 3.94.
COST, ENTRY_FEE = D("97.671"), D("3.94")


def kinds(events: list[EventBase]) -> list[type[EventBase]]:
    return [type(e) for e in events]


async def open_position(h: Harness) -> None:
    await h.feed(market(), smart_set())
    assert kinds(await h.feed(seen(1))) == ENTRY_FLOW


@pytest.mark.parametrize(
    ("extra", "after_tick", "after_result", "realized"),
    [
        # hold to the result: 232.55 x 1 - cost - fee
        ({}, [], [PositionSettled], D("130.939")),
        # take-profit at 0.48: sold at the 0.50 bid, exit fee 4.04
        (
            {"portfolio": {"take_profit_cents": 5}},
            [OrderIntent, RiskDecision, OrderFilled],
            [],
            D("116.275") - D("4.04") - COST - ENTRY_FEE,
        ),
    ],
)
async def test_flow_from_signal_to_close(
    tmp_path: Path,
    extra: dict[str, object],
    after_tick: list[type[EventBase]],
    after_result: list[type[EventBase]],
    realized: Decimal,
) -> None:
    h = Harness(config(tmp_path, **extra))
    await open_position(h)
    book = h.engine.strategy.portfolio("f1")
    (pos,) = book.positions.values()
    assert (pos.shares, pos.cost, pos.fees) == (D("232.55"), COST, ENTRY_FEE)
    h.quotes.bid = "0.50"
    assert kinds(await h.feed(tick(20))) == after_tick
    assert kinds(await h.feed(resolved())) == after_result
    assert (book.realized, book.open_count) == (realized, 0)


async def test_output_dated_before_its_cause_is_refused(tmp_path: Path) -> None:
    h = Harness(config(tmp_path))
    await h.feed(market(), smart_set())

    class Backwards:
        accepts = (SmartFlowSignal,)

        async def handle(self, event: EventBase) -> list[EventBase]:
            return [event.model_copy(update={"ts": event.ts.replace(year=2020)})]

    h.engine._handlers = (*h.engine._handlers, Backwards())  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RuntimeError, match="caused by"):
        await h.feed(seen(1))


async def test_restore_reproduces_status_and_continues(tmp_path: Path) -> None:
    cfg = config(tmp_path, portfolio={"take_profit_cents": 5})
    live = Harness(cfg)
    await open_position(live)

    restored = Harness(cfg)
    assert await restored.engine.restore(live.stored) == len(live.stored)
    assert restored.quotes.calls == 0  # nothing placed, nothing quoted
    assert format_status(status(restored.engine)) == format_status(status(live.engine))

    # the wallet's repeat is remembered (no signal) and the token is held (no second entry)
    assert kinds(await restored.feed(seen(1), seen(2, W2))) == [SmartFlowSignal]
    assert restored.engine.strategy.counts["held"] == 1
    restored.quotes.bid = "0.50"
    out = await restored.feed(tick(20))
    assert kinds(out) == [OrderIntent, RiskDecision, OrderFilled]
    assert isinstance(out[0], OrderIntent) and out[0].payload.reason == "take_profit"
    assert restored.engine.strategy.portfolio("f1").open_count == 0
    assert restored.engine.risk.counts["approved"] == 2


async def test_restore_adopts_a_stored_block_under_new_limits(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    killed = Harness(cfg, kill=lambda: True)
    await killed.feed(market(), smart_set())
    assert kinds(await killed.feed(seen(1))) == [SmartFlowSignal, OrderIntent, RiskDecision]

    h = Harness(cfg)  # kill switch now off
    await h.engine.restore(killed.stored)
    st = status(h.engine)
    assert st.risk == {"blocked": 1, "kill_switch": 1}
    assert st.portfolios[0].positions == ()
    # the block freed the token: another wallet's buy now enters
    assert kinds(await h.feed(seen(2, W2))) == ENTRY_FLOW


async def test_kill_file_toggles_and_sells_open_positions(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    switch = file_kill_switch(cfg.kill_path)
    h = Harness(cfg, kill=switch)
    await open_position(h)
    assert not switch()
    assert await h.feed(tick(20)) == []

    cfg.kill_path.touch()
    assert switch()
    out = await h.feed(tick(21))
    assert isinstance(out[0], OrderIntent) and out[0].payload.reason == "kill"
    assert kinds(await h.feed(seen(2, W2))) == [SmartFlowSignal]  # token still held

    cfg.kill_path.unlink()
    assert not switch()


async def test_status_text(tmp_path: Path) -> None:
    h = Harness(config(tmp_path))
    await open_position(h)
    text = format_status(status(h.engine, {"tokA": D("0.45")}))
    for line in (
        "kill switch: off",
        "== f1",
        # unrealized 3.04 = 232.55 x 0.45 - 97.67 cost - 3.94 entry fee;
        # if sold now -0.96 = 3.04 - 4.00 US fee to sell 232.55 at 0.45
        "bankroll 10,000.00  equity 10,000.00  realized 0.00  unrealized 3.04 "
        "(if sold now -0.96)  fees 3.94",
        "exposure 97.67 / 5,000.00  open 1 / 25",
        "  soccer: 97.67 / 2,500.00",
        "risk: approved=1",
    ):
        assert line in text.splitlines(), text
    assert "0.450" in text and "hold" in text

    await h.feed(resolved())
    text = format_status(status(h.engine))
    assert "realized by day: 2026-11-27 130.94" in text
    assert "watchers: settled=1" in text
