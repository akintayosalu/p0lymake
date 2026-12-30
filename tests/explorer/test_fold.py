"""The compact wallets fold equals ``wallets.history.fold`` as the views read it, and stays flat."""

from __future__ import annotations

import asyncio
import gc
import tracemalloc
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import fields
from datetime import timedelta
from decimal import Decimal
from typing import Any

from polymake.events.base import EventBase
from polymake.events.primitives import Component
from polymake.events.wallet import (
    SmartWalletSet,
    WalletPosition,
    WalletPositionsFetched,
    WalletPositionsPayload,
)
from polymake.explorer.fold import Fill, Holding, Ledger, fold_wallets
from polymake.wallets import history
from tests.conftest import T0
from tests.explorer import golden


async def _stream(events: Iterable[EventBase]) -> AsyncIterator[EventBase]:
    for e in events:
        yield e


def _fold(events: Iterable[EventBase]) -> Ledger:
    return asyncio.run(fold_wallets(_stream(events)))


def _values(row: object, kind: type[Any]) -> list[object]:
    return [getattr(row, f.name) for f in fields(kind)]


def test_the_ledger_is_the_history_with_only_the_latest_positions() -> None:
    """The golden events hold a position fetched three times, a trade fetched twice, two
    trades that differ only in ``tx_hash``, a capped wallet and an empty fetch."""
    events = golden.wallet_events()
    ledger, full = _fold(events), history.fold(events)
    trades = [(w, [_values(t, Fill) for t in ts]) for w, ts in ledger.trades.items()]
    assert trades == [(w, [_values(t, Fill) for t in ts]) for w, ts in full.trades.items()]
    held = [
        (w, [(tok, _values(p, Holding)) for tok, p in by_token.items()])
        for w, by_token in ledger.positions.items()
    ]
    assert held == [
        (w, [(tok, _values(versions[-1], Holding)) for tok, versions in by_token.items()])
        for w, by_token in full.positions.items()
    ]
    assert ledger.capped == full.capped
    assert list(ledger.sets) == [e for e in events if isinstance(e, SmartWalletSet)]


def _daily_fetches(days: int) -> Iterable[EventBase]:
    """20 wallets' 20 positions, every price changed every day."""
    for day in range(days):
        for w in range(20):
            rows = tuple(
                WalletPosition(
                    token_id=f"token-{w}-{i}",
                    condition_id=f"0xcond-{w}-{i}",
                    outcome_index=0,
                    run="CLOSED",
                    current_price=Decimal(day * 400 + w * 20 + i) / 100_000,
                    avg_price=Decimal("0.5"),
                    total_size=Decimal(10),
                    realized_pnl=Decimal(0),
                    total_pnl=Decimal(day * 400 + w * 20 + i) / 100,
                    entry_fees_usdc=Decimal(0),
                    first_entry_at=None,
                    last_event_at=T0,
                    end_date=None,
                    slug="nba-lal-bos-2026-12-01",
                    event_slug="nba-lal-bos-2026-12-01",
                    negative_risk=False,
                )
                for i in range(20)
            )
            payload = WalletPositionsPayload(
                wallet=f"0x{w:040x}", since=None, capped=False, positions=rows
            )
            ts = T0 + timedelta(days=day)
            yield WalletPositionsFetched(ts=ts, source=Component.WALLETS, payload=payload)


def _retained(fold: Callable[[Iterable[EventBase]], object], days: int) -> int:
    gc.collect()
    tracemalloc.start()
    try:
        kept = fold(_daily_fetches(days))
        gc.collect()
        size, _ = tracemalloc.get_traced_memory()
        del kept
        return size
    finally:
        tracemalloc.stop()


def test_a_refetched_position_takes_no_more_memory() -> None:
    folds: Sequence[Callable[[Iterable[EventBase]], object]] = (_fold, history.fold)
    compact, full = (_retained(f, 30) / _retained(f, 1) for f in folds)
    assert compact < 1.1
    assert full > 5  # the measure does see the growth
