"""Shared test helpers: injected clocks and deterministic event factories.

Plan: docs/plans/phase1-foundation.md section 3 (Conventions) and section 4.
Factories take prices and sizes as ``str`` for readability and convert to ``Decimal``
before calling the model constructors (which accept ``Decimal`` only for pyright).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from polymake.events import (
    BookDelta,
    BookDeltaPayload,
    BookSnapshot,
    BookSnapshotPayload,
    Component,
    LevelChange,
    LifecyclePayload,
    LifecycleState,
    MarketDiscovered,
    MarketDiscoveredPayload,
    MarketInfo,
    MarketLifecycleChanged,
    OutcomeToken,
    PriceLevel,
    Side,
    Sport,
    TradeObserved,
    TradePayload,
)

# Session-wide network block (hard rule 3): hooks live in tests/_netblock.py.
from ._netblock import (
    pytest_configure as pytest_configure,
)
from ._netblock import (
    pytest_runtest_protocol as pytest_runtest_protocol,
)
from ._netblock import (
    pytest_unconfigure as pytest_unconfigure,
)

T0 = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)


def t(n: int) -> datetime:
    """Tn = T0 + n seconds."""
    return T0 + timedelta(seconds=n)


class FixedClock:
    def __init__(self, now: datetime = T0) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def set(self, now: datetime) -> None:
        self._now = now


class StepClock:
    """Returns ``start`` first, then advances 1 microsecond per ``now()`` call."""

    def __init__(self, start: datetime = T0) -> None:
        self._next = start

    def now(self) -> datetime:
        current = self._next
        self._next = current + timedelta(microseconds=1)
        return current


def make_trade(
    n: int = 1,
    *,
    ts: datetime = T0,
    price: str = "0.535",
    size: str = "10",
    side: Any = "BUY",
    token_id: str = "tokA",
    causation_id: UUID | None = None,
    raw: str | None = None,
) -> TradeObserved:
    side_value = None if side is None else Side(side)
    return TradeObserved(
        event_id=UUID(int=n),
        ts=ts,
        source=Component.MARKETDATA,
        causation_id=causation_id,
        payload=TradePayload(
            token_id=token_id,
            condition_id="0xcond1",
            price=Decimal(price),
            size=Decimal(size),
            side=side_value,
            source_ts=None,
            trade_id=None,
            maker_address=None,
            taker_address=None,
            tx_hash=None,
            origin="clob_ws",
            raw=raw,
        ),
    )


def make_snapshot(
    n: int = 1,
    *,
    ts: datetime = T0,
    local_seq: int = 1,
    token_id: str = "tokA",
    bids: tuple[tuple[str, str], ...] = (("0.08", "100"), ("0.09", "250")),
    asks: tuple[tuple[str, str], ...] = (("0.99", "80"), ("0.98", "40")),
    raw: str | None = None,
) -> BookSnapshot:
    return BookSnapshot(
        event_id=UUID(int=n),
        ts=ts,
        source=Component.MARKETDATA,
        payload=BookSnapshotPayload(
            token_id=token_id,
            condition_id="0xcond1",
            local_seq=local_seq,
            bids=tuple(PriceLevel(price=Decimal(p), size=Decimal(s)) for p, s in bids),
            asks=tuple(PriceLevel(price=Decimal(p), size=Decimal(s)) for p, s in asks),
            raw=raw,
        ),
    )


def make_delta(
    n: int = 1,
    *,
    ts: datetime = T0,
    local_seq: int = 2,
    token_id: str = "tokA",
    changes: tuple[tuple[str, str, str], ...] = (("SELL", "0.52", "0"),),
    raw: str | None = None,
) -> BookDelta:
    return BookDelta(
        event_id=UUID(int=n),
        ts=ts,
        source=Component.MARKETDATA,
        payload=BookDeltaPayload(
            token_id=token_id,
            condition_id="0xcond1",
            local_seq=local_seq,
            changes=tuple(
                LevelChange(side=Side(s), price=Decimal(p), size=Decimal(z)) for s, p, z in changes
            ),
            raw=raw,
        ),
    )


def make_lifecycle(
    n: int = 1,
    *,
    ts: datetime = T0,
    from_state: Any = None,
    to_state: Any = "discovered",
    **extra: Any,
) -> MarketLifecycleChanged:
    return MarketLifecycleChanged(
        event_id=UUID(int=n),
        ts=ts,
        source=Component.DISCOVERY,
        payload=LifecyclePayload(
            market_id="m1",
            condition_id="0xcond1",
            from_state=None if from_state is None else LifecycleState(from_state),
            to_state=LifecycleState(to_state),
            **extra,
        ),
    )


def make_discovered(n: int = 1, *, ts: datetime = T0, raw: str | None = None) -> MarketDiscovered:
    return MarketDiscovered(
        event_id=UUID(int=n),
        ts=ts,
        source=Component.DISCOVERY,
        payload=MarketDiscoveredPayload(
            market=MarketInfo(
                market_id="m1",
                condition_id="0xcond1",
                slug=None,
                question="Arsenal vs Chelsea?",
                sport=Sport.SOCCER,
                outcomes=(
                    OutcomeToken(token_id="tokA", outcome="Arsenal"),
                    OutcomeToken(token_id="tokB", outcome="Chelsea"),
                ),
                game_start_at=T0,
                liquidity=None,
                event_slug=None,
                accepting_orders=None,
            ),
            raw=raw,
        ),
    )
