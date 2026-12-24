"""M1: ``read_book_from_snapshot`` on Memory and SQLite (docs/plans/strategies-explorer.md)."""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from polymake.events import BandSnapshot, FeedStatus
from polymake.events.book import BAND_LOOKBACK, BandBook, BandEvent, PriceLevel, book_at
from tests.conftest import RUN1, make_band_delta, make_band_snapshot, t
from tests.store.conftest import FullStore
from tests.store.helpers_book import R2, feed_status

BookState = tuple[UUID | None, tuple[PriceLevel, ...], tuple[PriceLevel, ...]] | None


def state(book: BandBook | None) -> BookState:
    return None if book is None else (book.run_id, book.bids(), book.asks())


def _price(cents: int) -> str:
    return str(Decimal(cents) / 100)


def generated(seed: int, snap_prob: float) -> tuple[list[BandEvent], list[FeedStatus]]:
    """~4 h of tokA and tokB band events over two runs (switching every ~200 events, with
    a few stray events of the other run), with equal-ts ties, local_seq gaps and feed
    breaks."""
    rng = random.Random(seed)
    seqs: dict[tuple[UUID, str], int] = {}
    band: list[BandEvent] = []
    ts = t(0)
    current = RUN1
    for _ in range(500):
        ts += timedelta(seconds=rng.choice([0, 1, 5, 30, 60]))
        if rng.random() < 0.005:
            current = R2 if current == RUN1 else RUN1
        run = current if rng.random() < 0.995 else (R2 if current == RUN1 else RUN1)
        token = "tokA" if rng.random() < 0.85 else "tokB"
        seq = seqs.get((run, token), 0) + (2 if rng.random() < 0.01 else 1)
        seqs[run, token] = seq
        mid = rng.randint(40, 60)
        if rng.random() < snap_prob:
            size = str(rng.choice([50, 100, 200]))
            band.append(
                make_band_snapshot(
                    ts=ts,
                    local_seq=seq,
                    token_id=token,
                    run_id=run,
                    bids=((_price(mid - 2), size), (_price(mid - 1), "100")),
                    asks=((_price(mid + 2), "100"), (_price(mid + 1), size)),
                )
            )
        else:
            side = rng.choice(["BUY", "SELL"])
            cents = mid - rng.randint(1, 3) if side == "BUY" else mid + rng.randint(1, 3)
            size = str(rng.choice([0, 50, 120]))
            band.append(
                make_band_delta(
                    ts=ts,
                    local_seq=seq,
                    token_id=token,
                    run_id=run,
                    changes=((side, _price(cents), size),),
                )
            )
    feeds = [
        feed_status(t(rng.randint(0, int((ts - t(0)).total_seconds()))), tokens=(tok,))
        for tok in rng.choices(["tokA", "tokB"], k=6)
    ]
    return band, feeds


@pytest.mark.parametrize(("seed", "snap_prob"), [(1, 0.05), (2, 0.03), (3, 0.1), (4, 0.2)])
async def test_from_snapshot_gives_the_same_book_as_the_full_window(
    store: FullStore, seed: int, snap_prob: float
) -> None:
    band, feeds = generated(seed, snap_prob)
    await store.append_many(band)
    rng = random.Random(seed)
    end = band[-1].ts
    snap_ts = [e.ts for e in band if isinstance(e, BandSnapshot) and e.payload.token_id == "tokA"]
    ats = [t(rng.randint(60, int((end - t(0)).total_seconds()) + 600)) for _ in range(20)]
    ats += snap_ts[:: max(1, len(snap_ts) // 5)]  # `at` exactly on a snapshot excludes it
    shortened = booked = 0
    for at in ats:
        full = [e async for e in store.read_book("tokA", start=at - BAND_LOOKBACK, end=at)]
        fast = [e async for e in store.read_book_from_snapshot("tokA", at=at)]
        snaps = [e.ts for e in full if isinstance(e, BandSnapshot)]
        assert fast == ([e for e in full if e.ts >= snaps[-1]] if snaps else [])
        got = state(book_at(fast, at=at, feed_events=feeds))
        assert got == state(book_at(full, at=at, feed_events=feeds))
        shortened += 0 < len(fast) < len(full)
        booked += got is not None
    assert shortened > 0
    assert booked >= len(ats) // 3, (booked, len(ats))


@pytest.mark.parametrize(
    ("token", "at", "lookback", "expected"),
    [
        ("tokA", t(200), BAND_LOOKBACK, [3, 4]),
        ("tokA", t(100), BAND_LOOKBACK, [1, 2]),  # `at` is exclusive
        ("tokA", t(101), BAND_LOOKBACK, [3]),
        ("tokA", t(200), timedelta(seconds=100), [3, 4]),  # `at - lookback` is inclusive
        ("tokA", t(200), timedelta(seconds=99), []),  # only deltas in the window
        ("tokA", t(0), BAND_LOOKBACK, []),
        ("tokA", t(1) + BAND_LOOKBACK, BAND_LOOKBACK, [3, 4]),
        ("tokA", t(101) + BAND_LOOKBACK, BAND_LOOKBACK, []),  # newest snapshot too old
        ("tokZ", t(200), BAND_LOOKBACK, []),
    ],
)
async def test_window_bounds(
    store: FullStore, token: str, at: datetime, lookback: timedelta, expected: list[int]
) -> None:
    await store.append_many(
        [
            make_band_snapshot(ts=t(0), local_seq=1),
            make_band_delta(ts=t(10), local_seq=2),
            make_band_snapshot(ts=t(100), local_seq=3),
            make_band_delta(ts=t(110), local_seq=4),
            make_band_snapshot(ts=t(120), local_seq=1, token_id="tokB"),
        ]
    )
    got = [e async for e in store.read_book_from_snapshot(token, at=at, lookback=lookback)]
    assert [e.payload.local_seq for e in got] == expected
    assert all(e.payload.token_id == token for e in got)


@pytest.mark.parametrize(
    "tie",
    [
        make_band_delta(ts=t(100), local_seq=2),  # same run, lower local_seq
        make_band_delta(ts=t(100), local_seq=7, run_id=R2),  # other run, numbered first
    ],
)
async def test_event_tied_with_the_snapshot_and_before_it_is_returned(
    store: FullStore, tie: BandEvent
) -> None:
    snap = make_band_snapshot(ts=t(100), local_seq=3)
    await store.append_many([tie, make_band_snapshot(ts=t(0), local_seq=1), snap])
    got = [e async for e in store.read_book_from_snapshot("tokA", at=t(200))]
    assert got == [tie, snap]
    expected = book_at([snap], at=t(200), feed_events=[])
    assert expected is not None
    assert state(book_at(got, at=t(200), feed_events=[])) == state(expected)


async def test_naive_at_is_rejected(store: FullStore) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        store.read_book_from_snapshot("tokA", at=datetime(2026, 11, 27))  # noqa: DTZ001
