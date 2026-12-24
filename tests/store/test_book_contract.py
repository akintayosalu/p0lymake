"""T2: the band parts of the store contract, run against Memory and SQLite.

Plan phase1-book-storage T2 criteria 1 to 4, section 2.4 (``BookStore``), 2.5 (BR1 to
BR4) and the section 4 worked example. Both stores must behave identically: routing
(seq 0), never replayed, ``replay(types=[band])`` raises, dedup by book key with
``book_duplicates``, and ``read_book`` ordering and bounds.

Order of equal ``ts`` across runs follows ``run_no``, the first-sight order of the run
ids in that store (plan section 3); local_seq breaks the remaining ties.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

import pytest

from polymake.contracts.store import STORE_LOGGER_NAME
from polymake.events import BandDelta, BandSnapshot, TradeObserved
from polymake.events.base import EventBase
from polymake.events.book import BandBook, BandEvent
from polymake.events.registry import dump_event
from tests.conftest import (
    RUN1,
    StepClock,
    make_band_delta,
    make_band_snapshot,
    make_trade,
    t,
)
from tests.store.conftest import FullStore

R2 = UUID(int=200)
_T = TypeVar("_T")


async def guard(aw: Awaitable[_T]) -> _T:
    """Hang guard only (no sleeping): fail instead of blocking forever."""
    return await asyncio.wait_for(aw, timeout=10)


async def read(
    store: FullStore,
    token_id: str = "tokA",
    **kwargs: Any,
) -> list[BandEvent]:
    async def go() -> list[BandEvent]:
        return [e async for e in store.read_book(token_id, **kwargs)]

    return await guard(go())


async def replayed(store: FullStore) -> list[object]:
    async def go() -> list[object]:
        return [x.event async for x in store.replay()]

    return await guard(go())


def local_seqs(events: list[BandEvent]) -> list[int]:
    return [e.payload.local_seq for e in events]


# --- criterion 1: read back equal, in key order ------------------------------------


async def test_events_read_back_equal_with_ids_and_exchange_fields(store: FullStore) -> None:
    snap = make_band_snapshot(ts=t(1), local_seq=1, exchange_epoch="P", exchange_seq=1000)
    delta = make_band_delta(
        ts=t(2),
        local_seq=2,
        changes=(("BUY", "0.48", "250"), ("SELL", "0.55", "0")),
        entered=(("BUY", "0.44", "300"),),
        exchange_epoch="P",
        exchange_seq=1001,
    )
    await store.append_many([snap, delta])
    got = await read(store)
    assert got == [snap, delta]
    assert [e.event_id for e in got] == [snap.event_id, delta.event_id]
    assert [e.payload.exchange_epoch for e in got] == ["P", "P"]
    assert [e.payload.exchange_seq for e in got] == [1000, 1001]
    assert type(got[0]) is BandSnapshot
    assert type(got[1]) is BandDelta


async def test_unsequenced_and_sentinel_fields_round_trip(store: FullStore) -> None:
    snap = make_band_snapshot(
        ts=t(1), exchange_epoch=None, exchange_seq=None, exchange_timestamp_ms=None
    )
    empty = make_band_snapshot(ts=t(2), local_seq=2, bids=(), asks=(), exchange_seq=1)
    nobest = make_band_delta(ts=t(3), local_seq=3, best_bid=None, best_ask=None, exchange_seq=2)
    await store.append_many([snap, empty, nobest])
    assert await read(store) == [snap, empty, nobest]


async def test_micro_precision_round_trips_exactly(store: FullStore) -> None:
    delta = make_band_delta(
        ts=t(1),
        changes=(("BUY", "0.123457", "0.000001"),),
        entered=(("SELL", "0.999999", "123456789.123456"),),
        best_bid="0.123457",
        best_ask="0.999999",
    )
    await store.append(delta)
    (got,) = await read(store)
    assert got == delta
    assert isinstance(got, BandDelta)
    assert str(got.payload.changes[0].price) == str(delta.payload.changes[0].price)


async def test_ordered_by_ts_then_local_seq_regardless_of_append_order(store: FullStore) -> None:
    a = make_band_snapshot(ts=t(5), local_seq=1)
    b = make_band_delta(ts=t(1), local_seq=7, exchange_seq=1)
    c = make_band_delta(ts=t(3), local_seq=3, exchange_seq=2)
    d = make_band_delta(ts=t(3), local_seq=2, exchange_seq=3)
    await store.append_many([a, b, c])
    await store.append(d)
    got = await read(store)
    assert [(e.ts, e.payload.local_seq) for e in got] == [
        (t(1), 7),
        (t(3), 2),
        (t(3), 3),
        (t(5), 1),
    ]


async def test_equal_ts_ordered_by_run_first_seen_then_local_seq(store: FullStore) -> None:
    r2_first = make_band_delta(ts=t(1), local_seq=1, run_id=R2, exchange_seq=1)
    r1_late = make_band_delta(ts=t(1), local_seq=1, run_id=RUN1, exchange_seq=2)
    r1_next = make_band_delta(ts=t(1), local_seq=2, run_id=RUN1, exchange_seq=3)
    # R2 is the first run the store sees, so it has the lower run_no.
    await store.append_many([r2_first, r1_next])
    await store.append(r1_late)
    got = await read(store)
    assert [(e.payload.run_id, e.payload.local_seq) for e in got] == [
        (R2, 1),
        (RUN1, 1),
        (RUN1, 2),
    ]


async def test_only_the_requested_token_is_returned(store: FullStore) -> None:
    a = make_band_snapshot(ts=t(1), token_id="tokA")
    b = make_band_snapshot(ts=t(1), token_id="tokB")
    a2 = make_band_delta(ts=t(2), token_id="tokA")
    await store.append_many([a, b, a2])
    assert await read(store, "tokA") == [a, a2]
    assert await read(store, "tokB") == [b]


async def test_trades_and_feed_events_never_appear_in_read_book(store: FullStore) -> None:
    snap = make_band_snapshot(ts=t(1))
    await store.append_many([make_trade(1, ts=t(1)), snap, make_trade(2, ts=t(2))])
    assert await read(store) == [snap]


async def test_bandbook_over_read_book_matches_worked_example(store: FullStore) -> None:
    snap = make_band_snapshot(
        ts=t(1),
        local_seq=1,
        bids=(("0.48", "250"), ("0.5", "100")),
        asks=(("0.55", "100"), ("0.52", "150")),
        exchange_seq=1002,
    )
    delta = make_band_delta(
        ts=t(2),
        local_seq=2,
        changes=(("BUY", "0.5", "0"),),
        entered=(("BUY", "0.44", "300"),),
        best_bid="0.48",
        best_ask="0.52",
        exchange_seq=1003,
    )
    await store.append_many([delta, snap])
    book = BandBook()
    for e in await read(store):
        book.apply(e)
    assert [(str(lv.price), str(lv.size)) for lv in book.bids()] == [
        ("0.44", "300"),
        ("0.48", "250"),
    ]
    assert book.has_base
    assert str(book.best_bid()) == "0.48"
    assert str(book.best_ask()) == "0.52"
    assert [str(lv.price) for lv in book.bids()] == ["0.44", "0.48"]


# --- criterion 2: bounds, paging, unknown token ------------------------------------


async def _seed(store: FullStore) -> list[BandEvent]:
    evs: list[BandEvent] = [make_band_snapshot(ts=t(0), local_seq=1, exchange_seq=1)]
    for n in range(1, 6):
        evs.append(make_band_delta(ts=t(n), local_seq=n + 1, exchange_seq=n + 1))
    await store.append_many(list(evs))
    return evs


async def test_start_inclusive_end_exclusive(store: FullStore) -> None:
    await _seed(store)
    assert local_seqs(await read(store, start=t(2), end=t(4))) == [3, 4]
    assert local_seqs(await read(store, start=t(4))) == [5, 6]
    assert local_seqs(await read(store, end=t(2))) == [1, 2]
    assert len(await read(store, start=None, end=None)) == 6
    assert await read(store, start=t(3), end=t(3)) == []
    assert await read(store, start=t(9)) == []
    assert await read(store, end=t(0)) == []


async def test_bounds_equal_in_other_timezones(store: FullStore) -> None:
    await _seed(store)
    plus5 = timezone(timedelta(hours=5))
    start = t(2).astimezone(plus5)
    assert start.utcoffset() == timedelta(hours=5)
    assert local_seqs(await read(store, start=start, end=t(4).astimezone(UTC))) == [3, 4]


@pytest.mark.parametrize("which", ["start", "end"])
async def test_naive_bound_rejected(store: FullStore, which: str) -> None:
    await _seed(store)
    naive = datetime(2026, 11, 27, 12, 0, 1)  # noqa: DTZ001 (deliberately naive)
    with pytest.raises(ValueError):
        await read(store, "tokA", **{which: naive})


@pytest.mark.parametrize("bad", [0, -1])
async def test_batch_size_below_one_rejected(store: FullStore, bad: int) -> None:
    await _seed(store)
    with pytest.raises(ValueError):
        await read(store, batch_size=bad)


@pytest.mark.parametrize("batch_size", [1, 2, 3, 6, 1000])
async def test_paging_returns_everything_once_in_order(store: FullStore, batch_size: int) -> None:
    seeded = await _seed(store)
    assert await read(store, batch_size=batch_size) == seeded


async def test_paging_across_equal_ts_ties(store: FullStore) -> None:
    evs: list[BandEvent] = [
        make_band_delta(ts=t(1), local_seq=1, run_id=RUN1, exchange_seq=1),
        make_band_delta(ts=t(1), local_seq=2, run_id=RUN1, exchange_seq=2),
        make_band_delta(ts=t(1), local_seq=1, run_id=R2, exchange_seq=1),
        make_band_delta(ts=t(1), local_seq=2, run_id=R2, exchange_seq=2),
        make_band_delta(ts=t(2), local_seq=3, run_id=R2, exchange_seq=3),
    ]
    await store.append_many(list(evs))  # RUN1 is seen first
    expected = await read(store, batch_size=1000)
    assert expected == evs
    for size in (1, 2, 3):
        assert await read(store, batch_size=size) == expected


async def test_paging_with_bounds(store: FullStore) -> None:
    await _seed(store)
    assert local_seqs(await read(store, start=t(1), end=t(5), batch_size=2)) == [2, 3, 4, 5]


async def test_unknown_token_yields_nothing_and_registers_nothing(store: FullStore) -> None:
    assert await read(store, "nope") == []
    await _seed(store)
    assert await read(store, "nope") == []
    assert await read(store, "nope", start=t(1), end=t(3)) == []
    assert store.book_duplicates == 0
    assert await read(store, "tokA") != []


async def test_empty_store_read_book_is_empty(store: FullStore) -> None:
    assert await read(store) == []


@pytest.mark.parametrize(
    ("events", "purge", "newest"),
    [
        ([], False, None),
        ([make_trade()], False, None),
        (
            [
                make_band_snapshot(ts=t(5)),
                make_band_delta(ts=t(9), local_seq=2, token_id="tokB"),
                make_band_snapshot(ts=t(7), local_seq=3),
            ],
            False,
            t(9),
        ),
        # tokens stay registered after retention purges their books
        ([make_band_snapshot(ts=t(5))], True, None),
    ],
)
async def test_newest_book_at_is_the_newest_band_event_across_tokens(
    store: FullStore, events: list[EventBase], purge: bool, newest: datetime | None
) -> None:
    if events:
        await store.append_many(events)
    if purge:
        await store.delete_book_before(t(50))
    assert await store.newest_book_at() == newest


async def test_read_book_after_close_raises(store: FullStore) -> None:
    await store.append(make_band_snapshot(ts=t(1)))
    await store.close()
    with pytest.raises(RuntimeError):
        await read(store)


# --- criterion 3: routing, seq 0, never replayed ------------------------------------


async def test_append_returns_zero_and_consumes_no_seq(store: FullStore) -> None:
    assert await store.append(make_band_snapshot(ts=t(1))) == 0
    assert await store.append(make_band_delta(ts=t(2))) == 0
    assert await store.last_seq() == 0
    assert await store.append(make_trade(1)) == 1
    assert await store.append(make_band_delta(ts=t(3), local_seq=3, exchange_seq=1002)) == 0
    assert await store.append(make_trade(2)) == 2
    assert await store.last_seq() == 2


async def test_append_many_mixed_batch_seqs(store: FullStore) -> None:
    out = await store.append_many(
        [
            make_trade(1, ts=t(1)),
            make_band_delta(ts=t(2), local_seq=2),
            make_trade(2, ts=t(3)),
            make_band_snapshot(ts=t(4), local_seq=3),
        ]
    )
    assert out == [1, 0, 2, 0]
    assert await store.last_seq() == 2
    out = await store.append_many(
        [make_band_delta(ts=t(5), local_seq=4), make_trade(1, ts=t(1)), make_trade(3, ts=t(6))]
    )
    assert out == [0, 1, 3]
    assert store.duplicate_conflicts == 0


async def test_replay_never_yields_band_events(store: FullStore) -> None:
    await store.append_many(
        [
            make_trade(1, ts=t(1)),
            make_band_snapshot(ts=t(1)),
            make_band_delta(ts=t(2)),
            make_trade(2, ts=t(3)),
        ]
    )
    got = await replayed(store)
    assert [type(e) for e in got] == [TradeObserved, TradeObserved]
    only_trades = [x.event async for x in store.replay(types=[TradeObserved])]
    assert len(only_trades) == 2


@pytest.mark.parametrize("band_type", [BandDelta, BandSnapshot])
async def test_replay_of_a_band_type_raises(store: FullStore, band_type: type) -> None:
    await store.append(make_trade(1))
    with pytest.raises(ValueError):
        async for _ in store.replay(types=[band_type]):
            pass
    with pytest.raises(ValueError):
        async for _ in store.replay(types=[TradeObserved, band_type]):
            pass


async def test_band_only_store_replays_empty(store: FullStore) -> None:
    await store.append_many([make_band_snapshot(ts=t(1)), make_band_delta(ts=t(2))])
    assert await replayed(store) == []


async def test_band_events_do_not_touch_recorded_at_clock(
    store: FullStore, clock: StepClock
) -> None:
    await store.append(make_band_snapshot(ts=t(1)))
    await store.append(make_trade(1))
    (se,) = [x async for x in store.replay()]
    assert se.recorded_at == t(100)  # band events consumed no clock tick


# --- duplicates by book key ---------------------------------------------------------


async def test_duplicate_band_event_is_noop_returning_zero(
    store: FullStore, caplog: pytest.LogCaptureFixture
) -> None:
    snap = make_band_snapshot(ts=t(1), local_seq=1)
    delta = make_band_delta(ts=t(2), local_seq=2)
    await store.append_many([snap, delta])
    assert store.book_duplicates == 0
    with caplog.at_level(logging.DEBUG, logger=STORE_LOGGER_NAME):
        assert await store.append(delta) == 0
    assert store.book_duplicates == 1
    assert store.duplicate_conflicts == 0
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert await read(store) == [snap, delta]


async def test_duplicates_within_one_batch_count_each(store: FullStore) -> None:
    d = make_band_delta(ts=t(1), local_seq=2)
    out = await store.append_many([d, d, make_trade(1), d])
    assert out == [0, 0, 1, 0]
    assert store.book_duplicates == 2
    assert await read(store) == [d]


async def test_same_key_different_content_is_not_compared_or_a_conflict(
    store: FullStore,
) -> None:
    first = make_band_delta(ts=t(1), local_seq=2, changes=(("BUY", "0.48", "250"),))
    other = make_band_delta(ts=t(1), local_seq=2, changes=(("BUY", "0.48", "999"),))
    assert first.event_id == other.event_id
    await store.append(first)
    assert await store.append(other) == 0
    assert store.duplicate_conflicts == 0
    assert store.book_duplicates == 1
    assert await read(store) == [first]


async def test_key_includes_ts_run_and_token(store: FullStore) -> None:
    base = make_band_delta(ts=t(1), local_seq=2, exchange_seq=1)
    same_seq_later_ts = make_band_delta(ts=t(2), local_seq=2, exchange_seq=2)
    other_run = make_band_delta(ts=t(1), local_seq=2, run_id=R2, exchange_seq=3)
    other_token = make_band_delta(ts=t(1), local_seq=2, token_id="tokB", exchange_seq=4)
    await store.append_many([base, same_seq_later_ts, other_run, other_token])
    assert store.book_duplicates == 0
    assert await read(store, "tokA") == [base, other_run, same_seq_later_ts]
    assert await read(store, "tokB") == [other_token]


async def test_snapshot_and_delta_with_same_key_are_duplicates(store: FullStore) -> None:
    snap = make_band_snapshot(ts=t(1), local_seq=5)
    delta = make_band_delta(ts=t(1), local_seq=5)
    await store.append(snap)
    assert await store.append(delta) == 0
    assert store.book_duplicates == 1
    assert await read(store) == [snap]


async def test_band_duplicates_do_not_disturb_trade_duplicate_rules(store: FullStore) -> None:
    await store.append(make_trade(1, size="10"))
    await store.append(make_band_delta(ts=t(1)))
    await store.append(make_band_delta(ts=t(1)))
    await store.append(make_trade(1, size="99"))
    assert store.duplicate_conflicts == 1
    assert store.book_duplicates == 1


# --- persistence (SQLite only) -------------------------------------------------------


async def test_sqlite_reopen_reads_back_and_still_dedups(tmp_path: Path) -> None:
    from polymake.store.sqlite import SqliteEventStore

    path = tmp_path / "reopen.db"
    evs: list[BandEvent] = [
        make_band_snapshot(ts=t(1), local_seq=1),
        make_band_delta(ts=t(2), local_seq=2),
    ]
    s = await SqliteEventStore.open(path, clock=StepClock(t(100)))
    await s.append_many(list(evs))
    await s.close()
    s2 = await SqliteEventStore.open(path, clock=StepClock(t(100)))
    try:
        assert await read(s2) == evs
        assert await s2.append(evs[1]) == 0
        assert s2.book_duplicates == 1
        assert await read(s2) == evs
    finally:
        await s2.close()


# --- criterion 4 and the Delete -------------------------------------------------------


# --- E1b / OQ13: a stored band event reads back equal to the published one -----------


async def test_non_canonical_level_order_round_trips_equal(store: FullStore) -> None:
    snap = make_band_snapshot(ts=t(1), local_seq=1)
    delta = make_band_delta(
        ts=t(2),
        local_seq=2,
        changes=(
            ("SELL", "0.52", "7"),
            ("BUY", "0.48", "250"),
            ("SELL", "0.55", "0"),
            ("BUY", "0.44", "10"),
        ),
        entered=(
            ("SELL", "0.53", "9"),
            ("BUY", "0.47", "6"),
            ("SELL", "0.54", "8"),
            ("BUY", "0.46", "5"),
        ),
    )
    await store.append_many([snap, delta])
    got = await read(store)
    assert got == [snap, delta]
    stored = got[1]
    assert isinstance(stored, BandDelta)
    assert stored.payload == delta.payload
    assert [(x.side.value, str(x.price)) for x in stored.payload.changes] == [
        ("BUY", "0.44"),
        ("BUY", "0.48"),
        ("SELL", "0.55"),
        ("SELL", "0.52"),
    ]


async def test_trailing_zero_numbers_round_trip_equal(store: FullStore) -> None:
    delta = make_band_delta(
        ts=t(2),
        local_seq=2,
        changes=(("BUY", "0.480", "250.00"),),
        entered=(("BUY", "0.4400", "100.000"),),
        best_bid="0.50",
        best_ask="0.520",
    )
    snap = make_band_snapshot(
        ts=t(1), local_seq=1, band_width="0.050", bids=(("0.480", "200.0"),), asks=()
    )
    await store.append_many([snap, delta])
    got = await read(store)
    assert got == [snap, delta]
    assert [dump_event(e) for e in got] == [dump_event(snap), dump_event(delta)]
