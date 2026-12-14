"""Benchmark: book-store write throughput on synthetic Sunday-hour traffic (plan T4).

Offline. Builds one hour of synthetic market-data traffic (by default 220,000 band
deltas over 100 tokens, plus a band snapshot per token, trades, resyncs with fresh
snapshots, and ``feed.status`` events), then publishes it on an ``InProcessBus`` and
lets the real ``Recorder`` (default ``RecorderConfig``) write it into a store-format-2
``SqliteEventStore``. The timer covers publishing through ``Recorder.stop()``; building
the events is not timed.

The store lives in a fresh temporary directory, deleted on exit. ``--dir`` puts that
temporary directory under the given path (for example the external drive) instead of
the system temp location. Nothing else is written.

Usage:
  uv run python scripts/bench_book_store.py [--deltas N] [--tokens N] [--dir PATH]

Prints one line of ``key=value`` pairs, including ``rows_per_s`` (event rows stored per
second, all types) and ``deltas_per_s`` (the operator target is at least 2,000 on the
drive).
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from polymake.bus.inprocess import InProcessBus
from polymake.events import (
    BandDelta,
    BandDeltaPayload,
    BandSnapshot,
    BandSnapshotPayload,
    Component,
    EventBase,
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
    Side,
    SideLevel,
    TradeObserved,
    TradePayload,
)
from polymake.events.book import PriceLevel
from polymake.store.recorder import Recorder
from polymake.store.sqlite import SqliteEventStore

DEFAULT_DELTAS = 220_000
DEFAULT_TOKENS = 100
TRADE_EVERY = 20
"""One trade per this many deltas."""
RESYNC_EVERY = 10_000
"""One ``RESYNC_REQUESTED(SEQ_GAP)`` plus a fresh snapshot per this many deltas."""
TOKENS_PER_CONNECTION = 50
HOUR_START = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
"""A Sunday-evening hour (UTC)."""
RUN_ID = UUID(int=0xB0B)
TICK = Decimal("0.01")
BAND_WIDTH = Decimal("0.05")
BAND_TICKS = 5
SEED = 7


class _UtcClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass
class _Token:
    token_id: str
    condition_id: str
    best_bid: Decimal
    local_seq: int = 0
    exchange_seq: int = 1000

    @property
    def best_ask(self) -> Decimal:
        return self.best_bid + 2 * TICK

    def next_seq(self) -> int:
        self.local_seq += 1
        self.exchange_seq += 1
        return self.local_seq


def _token(i: int) -> _Token:
    # Token ids are long decimal strings and condition ids 0x-hex, as on the exchange.
    token_id = str(10**75 + i * 7_919_000_000_000_001)
    condition_id = "0x" + f"{i // 2:064x}"
    best_bid = Decimal("0.30") + (i % 40) * TICK
    return _Token(token_id=token_id, condition_id=condition_id, best_bid=best_bid)


def _size(rng: random.Random) -> Decimal:
    return Decimal(rng.randint(5, 50_000)) / 100


def _snapshot(tok: _Token, ts: datetime, rng: random.Random) -> BandSnapshot:
    bids = tuple(
        PriceLevel(price=tok.best_bid - k * TICK, size=_size(rng))
        for k in range(BAND_TICKS, -1, -1)
    )
    asks = tuple(
        PriceLevel(price=tok.best_ask + k * TICK, size=_size(rng))
        for k in range(BAND_TICKS, -1, -1)
    )
    payload = BandSnapshotPayload(
        token_id=tok.token_id,
        condition_id=tok.condition_id,
        run_id=RUN_ID,
        local_seq=tok.next_seq(),
        exchange_timestamp_ms=int(ts.timestamp() * 1000),
        exchange_epoch="P",
        exchange_seq=tok.exchange_seq,
        band_width=BAND_WIDTH,
        bids=bids,
        asks=asks,
    )
    return BandSnapshot.create(ts, payload)


def _delta(tok: _Token, ts: datetime, rng: random.Random) -> BandDelta:
    picked: set[tuple[Side, Decimal]] = set()
    changes: list[SideLevel] = []
    for _ in range(rng.choice((1, 1, 1, 2, 2, 3))):
        side = rng.choice((Side.BUY, Side.SELL))
        k = rng.randint(0, BAND_TICKS)
        price = tok.best_bid - k * TICK if side is Side.BUY else tok.best_ask + k * TICK
        if (side, price) in picked:
            continue
        picked.add((side, price))
        size = Decimal(0) if rng.random() < 0.15 else _size(rng)
        changes.append(SideLevel(side=side, price=price, size=size))
    entered: list[SideLevel] = []
    if rng.random() < 0.05:
        edge = (Side.BUY, tok.best_bid - (BAND_TICKS + 1) * TICK)
        if edge not in picked and edge[1] > 0:
            entered.append(SideLevel(side=edge[0], price=edge[1], size=_size(rng)))
    payload = BandDeltaPayload(
        token_id=tok.token_id,
        condition_id=tok.condition_id,
        run_id=RUN_ID,
        local_seq=tok.next_seq(),
        exchange_timestamp_ms=int(ts.timestamp() * 1000),
        exchange_epoch="P",
        exchange_seq=tok.exchange_seq,
        best_bid=tok.best_bid,
        best_ask=tok.best_ask,
        changes=tuple(changes),
        entered=tuple(entered),
    )
    return BandDelta.create(ts, payload)


def _trade(tok: _Token, ts: datetime, rng: random.Random, n: int) -> TradeObserved:
    side = rng.choice((Side.BUY, Side.SELL))
    price = tok.best_ask if side is Side.BUY else tok.best_bid
    raw = (
        f'{{"event_type":"last_trade_price","asset_id":"{tok.token_id}",'
        f'"market":"{tok.condition_id}","price":"{price}","side":"{side.value}",'
        f'"size":"{_size(rng)}","timestamp":"{int(ts.timestamp() * 1000)}"}}'
    )
    return TradeObserved(
        event_id=UUID(int=0x7AD0_0000_0000 + n),
        ts=ts,
        source=Component.MARKETDATA,
        payload=TradePayload(
            token_id=tok.token_id,
            condition_id=tok.condition_id,
            price=price,
            size=_size(rng),
            side=side,
            source_ts=ts,
            trade_id=None,
            maker_address=None,
            taker_address=None,
            tx_hash=None,
            origin="clob_ws",
            raw=raw,
        ),
    )


def _status(ts: datetime, n: int, payload: FeedStatusPayload) -> FeedStatus:
    return FeedStatus(
        event_id=UUID(int=0xFEED_0000_0000 + n),
        ts=ts,
        source=Component.MARKETDATA,
        payload=payload,
    )


def build_traffic(deltas: int, tokens: int) -> list[EventBase]:
    """One synthetic hour of market-data events, in publish order. Deterministic."""
    rng = random.Random(SEED)
    toks = [_token(i) for i in range(tokens)]
    statuses = 0

    def status(ts: datetime, **kw: object) -> FeedStatus:
        nonlocal statuses
        statuses += 1
        return _status(ts, statuses, FeedStatusPayload.model_validate({"run_id": RUN_ID, **kw}))

    out: list[EventBase] = [status(HOUR_START, kind=FeedStatusKind.STARTED)]
    for c in range(0, tokens, TOKENS_PER_CONNECTION):
        ids = tuple(sorted(t.token_id for t in toks[c : c + TOKENS_PER_CONNECTION]))
        conn = f"s1.c{c // TOKENS_PER_CONNECTION + 1}"
        out.append(
            status(HOUR_START, kind=FeedStatusKind.CONNECTED, connection_id=conn, token_ids=ids)
        )
    out.extend(_snapshot(t, HOUR_START, rng) for t in toks)

    step = timedelta(hours=1) / max(deltas, 1)
    trades = 0
    for i in range(deltas):
        ts = HOUR_START + step * (i + 1)
        tok = toks[rng.randrange(tokens)]
        if rng.random() < 0.01:  # the touch moves by a tick now and then
            tok.best_bid = min(
                max(tok.best_bid + rng.choice((-TICK, TICK)), Decimal("0.07")), Decimal("0.90")
            )
        out.append(_delta(tok, ts, rng))
        if (i + 1) % TRADE_EVERY == 0:
            trades += 1
            out.append(_trade(tok, ts, rng, trades))
        if (i + 1) % RESYNC_EVERY == 0:
            idx = toks.index(tok)
            conn = f"s1.c{idx // TOKENS_PER_CONNECTION + 1}"
            out.append(
                status(
                    ts,
                    kind=FeedStatusKind.RESYNC_REQUESTED,
                    connection_id=conn,
                    token_ids=(tok.token_id,),
                    reason=FeedReason.SEQ_GAP,
                    detail="gap",
                )
            )
            out.append(_snapshot(tok, ts, rng))
    end = HOUR_START + timedelta(hours=1)
    out.append(status(end, kind=FeedStatusKind.STOPPED, reason=FeedReason.SHUTDOWN))
    return out


@dataclass(frozen=True)
class Result:
    rows: int
    deltas: int
    level_rows: int
    elapsed_s: float
    db_bytes: int


async def run_bench(events: list[EventBase], directory: Path) -> Result:
    """Publish ``events`` on a bus recorded into a new store in ``directory``."""
    db = directory / "bench.db"
    store = await SqliteEventStore.open(db, clock=_UtcClock())
    try:
        bus = InProcessBus()
        recorder = Recorder(bus, store)
        await recorder.start()
        started = time.perf_counter()
        for event in events:
            await bus.publish(event)
        await bus.close(drain=True)
        await recorder.stop()
        elapsed = time.perf_counter() - started
        stats = dict(store.written_by_type)
    finally:
        await store.close()
    db_bytes = sum(p.stat().st_size for p in directory.iterdir() if p.name.startswith(db.name))
    delta_stats = stats.get("book.band_delta")
    return Result(
        rows=sum(s.events for s in stats.values()),
        deltas=0 if delta_stats is None else delta_stats.events,
        level_rows=sum(s.level_rows for s in stats.values()),
        elapsed_s=elapsed,
        db_bytes=db_bytes,
    )


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {value}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--deltas", type=_positive, default=DEFAULT_DELTAS)
    parser.add_argument("--tokens", type=_positive, default=DEFAULT_TOKENS)
    parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="parent directory for the temporary store (default: the system temp dir)",
    )
    args = parser.parse_args(argv)
    parent: Path | None = args.dir
    if parent is not None and not parent.is_dir():
        parser.error(f"--dir {parent} is not an existing directory")

    events = build_traffic(args.deltas, args.tokens)
    with tempfile.TemporaryDirectory(prefix="polymake-bench-", dir=parent) as tmp:
        result = asyncio.run(run_bench(events, Path(tmp)))
    secs = max(result.elapsed_s, 1e-9)
    print(
        f"rows_per_s={result.rows / secs:.1f} deltas_per_s={result.deltas / secs:.1f} "
        f"rows={result.rows} deltas={result.deltas} level_rows={result.level_rows} "
        f"events_published={len(events)} elapsed_s={result.elapsed_s:.3f} "
        f"db_bytes={result.db_bytes}"
    )
    if result.rows != len(events):
        print(f"error: stored {result.rows} of {len(events)} events", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
