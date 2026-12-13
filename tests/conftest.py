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
from polymake.events.book import (
    BandDelta,
    BandDeltaPayload,
    BandSnapshot,
    BandSnapshotPayload,
    SideLevel,
)
from polymake.events.book import PriceLevel as BandPriceLevel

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


def make_discovered(
    n: int = 1,
    *,
    ts: datetime = T0,
    raw: str | None = None,
    neg_risk: bool | None = None,
) -> MarketDiscovered:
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
                neg_risk=neg_risk,
            ),
            raw=raw,
        ),
    )


# --- band events (book-storage plan E1, section 2.2) ---------------------------------

RUN1 = UUID(int=100)
"""Default market-data run id for the band factories."""


def make_band_snapshot(
    *,
    ts: datetime = T0,
    local_seq: int = 1,
    token_id: str = "tokA",
    run_id: UUID = RUN1,
    bids: tuple[tuple[str, str], ...] = (("0.48", "200"), ("0.5", "100")),
    asks: tuple[tuple[str, str], ...] = (("0.55", "100"), ("0.52", "150")),
    band_width: str = "0.05",
    exchange_timestamp_ms: int | None = 1795780800123,
    exchange_epoch: str | None = "P",
    exchange_seq: int | None = 1000,
) -> BandSnapshot:
    """A ``BandSnapshot`` built with ``create`` (its ``event_id`` is derived, BS5).

    Bids are ascending and asks descending, as the payload requires.
    """
    return BandSnapshot.create(
        ts,
        BandSnapshotPayload(
            token_id=token_id,
            condition_id="0xcond1",
            run_id=run_id,
            local_seq=local_seq,
            exchange_timestamp_ms=exchange_timestamp_ms,
            exchange_epoch=exchange_epoch,
            exchange_seq=exchange_seq,
            band_width=Decimal(band_width),
            bids=tuple(BandPriceLevel(price=Decimal(p), size=Decimal(s)) for p, s in bids),
            asks=tuple(BandPriceLevel(price=Decimal(p), size=Decimal(s)) for p, s in asks),
        ),
    )


def make_band_delta(
    *,
    ts: datetime = T0,
    local_seq: int = 2,
    token_id: str = "tokA",
    run_id: UUID = RUN1,
    changes: tuple[tuple[str, str, str], ...] = (("BUY", "0.48", "250"),),
    entered: tuple[tuple[str, str, str], ...] = (),
    best_bid: str | None = "0.5",
    best_ask: str | None = "0.52",
    exchange_timestamp_ms: int | None = 1795780800123,
    exchange_epoch: str | None = "P",
    exchange_seq: int | None = 1001,
) -> BandDelta:
    """A ``BandDelta`` built with ``create``; ``changes``/``entered`` are (side, price, size)."""

    def levels(raw: tuple[tuple[str, str, str], ...]) -> tuple[SideLevel, ...]:
        return tuple(SideLevel(side=Side(s), price=Decimal(p), size=Decimal(z)) for s, p, z in raw)

    return BandDelta.create(
        ts,
        BandDeltaPayload(
            token_id=token_id,
            condition_id="0xcond1",
            run_id=run_id,
            local_seq=local_seq,
            exchange_timestamp_ms=exchange_timestamp_ms,
            exchange_epoch=exchange_epoch,
            exchange_seq=exchange_seq,
            best_bid=None if best_bid is None else Decimal(best_bid),
            best_ask=None if best_ask is None else Decimal(best_ask),
            changes=levels(changes),
            entered=levels(entered),
        ),
    )
