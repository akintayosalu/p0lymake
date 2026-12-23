"""Replay driver and synthetic ticks (phase3-signals B1, phase4-paper B1)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from polymake.backtest.replay import SimClock, TimeTravelError, orders_seen, run, ticks
from polymake.events.base import EventBase
from polymake.events.primitives import Component, Side
from polymake.events.signal import WalletTradeSeen, WalletTradeSeenPayload
from polymake.events.wallet import WalletTrade
from tests.conftest import T0, make_discovered, make_lifecycle, make_trade

W = "0x" + "a" * 40
W2 = "0x" + "b" * 40
S = timedelta(seconds=1)


def _fill(at: datetime, tx: str = "0x1", size: str = "10") -> WalletTrade:
    return WalletTrade(
        token_id="t1",
        condition_id="c1",
        outcome_index=0,
        side=Side.BUY,
        price=Decimal("0.5"),
        size=Decimal(size),
        at=at,
        event_slug="e",
        tx_hash=tx,
    )


def _seen(ts: datetime, tx: str = "0x1") -> WalletTradeSeen:
    payload = WalletTradeSeenPayload(wallet=W, fills=(_fill(T0 - 3600 * S, tx),), seen_at=ts)
    return WalletTradeSeen(ts=ts, source=Component.BACKTEST, payload=payload)


class _Handler:
    def __init__(
        self,
        clock: SimClock,
        accepts: tuple[type[EventBase], ...] = (WalletTradeSeen,),
        react: Callable[[EventBase], Sequence[EventBase]] = lambda _e: (),
    ) -> None:
        self._accepts = accepts
        self._clock = clock
        self._react = react
        self.seen: list[tuple[EventBase, datetime]] = []

    @property
    def accepts(self) -> tuple[type[EventBase], ...]:
        return self._accepts

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        self.seen.append((event, self._clock.now()))
        return self._react(event)


# ---------------------------------------------------------------- orders_seen


def test_orders_seen_groups_fills_and_delays() -> None:
    trades = {W: [_fill(T0, size="4"), _fill(T0 - 2 * S, size="6")]}
    out = orders_seen(trades, delay=170 * S, start=T0, end=T0 + 3600 * S)

    assert len(out) == 1
    ev = out[0]
    assert ev.ts == ev.payload.seen_at == T0 + 170 * S
    assert ev.source is Component.BACKTEST
    assert ev.payload.wallet == W and ev.payload.size == Decimal(10)
    again = orders_seen(trades, delay=170 * S, start=T0, end=T0 + 3600 * S)
    assert [e.event_id for e in again] == [ev.event_id]


@pytest.mark.parametrize(
    ("start", "end", "kept"),
    [
        (T0 + 60 * S, T0 + 61 * S, True),  # inclusive at start
        (T0, T0 + 60 * S, False),  # exclusive at end
        (T0 + 61 * S, T0 + 120 * S, False),
    ],
)
def test_orders_seen_window(start: datetime, end: datetime, kept: bool) -> None:
    out = orders_seen({W: [_fill(T0)]}, delay=60 * S, start=start, end=end)
    assert len(out) == (1 if kept else 0)


def test_orders_seen_ids_differ_by_wallet_and_delay() -> None:
    trades = {W: [_fill(T0)], W2: [_fill(T0)]}
    a = orders_seen(trades, delay=0 * S, start=T0, end=T0 + 3600 * S)
    b = orders_seen(trades, delay=60 * S, start=T0, end=T0 + 3600 * S)
    ids = {e.event_id for e in a} | {e.event_id for e in b}
    assert len(ids) == 4


# ---------------------------------------------------------------- run


async def test_run_dispatches_in_ts_order_and_keeps_ties_in_input_order() -> None:
    clock = SimClock(T0)
    handler = _Handler(clock)
    late, tie_a, tie_b = _seen(T0 + 20 * S), _seen(T0 + 10 * S, "0xa"), _seen(T0 + 10 * S, "0xb")
    other = make_trade(ts=T0 + 5 * S)  # not accepted: dispatched, not delivered

    out = await run([late, tie_a, other, tie_b], [handler], clock=clock)

    assert out == [other, tie_a, tie_b, late]
    assert [e for e, _ in handler.seen] == [tie_a, tie_b, late]
    assert all(now == e.ts for e, now in handler.seen)


async def test_run_delivers_scheduled_output_after_earlier_inputs() -> None:
    clock = SimClock(T0)
    exit_at = _seen(T0 + 3600 * S, "0xexit")
    entry = _Handler(clock, react=lambda e: [exit_at] if e.ts == T0 else ())
    later_input = _seen(T0 + 1800 * S, "0xmid")

    out = await run([_seen(T0), later_input], [entry], clock=clock)

    assert out[1:] == [later_input, exit_at]
    assert [e for e, _ in entry.seen][1:] == [later_input, exit_at]
    assert clock.now() == exit_at.ts


async def test_run_routes_by_accepts_to_every_matching_handler() -> None:
    clock = SimClock(T0)
    a = _Handler(clock)
    b = _Handler(clock, accepts=(EventBase,))
    trade = make_trade(ts=T0)

    await run([_seen(T0), trade], [a, b], clock=clock)

    assert len(a.seen) == 1 and len(b.seen) == 2


async def test_run_rejects_output_dated_before_its_cause() -> None:
    clock = SimClock(T0)
    handler = _Handler(clock, react=lambda e: [_seen(e.ts - S, "0xpast")])

    with pytest.raises(TimeTravelError):
        await run([_seen(T0)], [handler], clock=clock)


# ---------------------------------------------------------------- ticks

M = 60 * S
K = T0  # make_discovered's kickoff


def _moved(to: datetime) -> EventBase:
    return make_lifecycle(
        2,
        from_state="watching",
        to_state="watching",
        previous_game_start_at=K,
        new_game_start_at=to,
    )


@pytest.mark.parametrize(
    ("start", "end", "markets", "expected"),
    [
        # every minute in [start, end), plus K - 2m outside the grid
        (K - 4 * M - 30 * S, K - 2 * M, [make_discovered()], [-270, -210, -150, -120]),
        # a kickoff tick on the grid is not repeated; one after end is kept
        (K - 3 * M, K, [make_discovered()], [-180, -120, -60]),
        (K - 5 * M, K - 4 * M, [make_discovered()], [-300, -120]),
        # before start: dropped; a moved kickoff gets its own tick
        (K, K + 1 * M, [make_discovered(), _moved(K + 30 * M)], [0, 28 * 60]),
    ],
)
def test_ticks_on_the_grid_and_before_every_kickoff(
    start: datetime, end: datetime, markets: list[EventBase], expected: list[int]
) -> None:
    out = ticks(markets, start=start, end=end, every=M)
    assert [int((t.ts - K).total_seconds()) for t in out] == expected
    assert all(t.source is Component.BACKTEST for t in out)
    again = ticks(markets, start=start, end=end, every=M)
    assert [t.event_id for t in again] == [t.event_id for t in out]
    assert len({t.event_id for t in out}) == len(out)
