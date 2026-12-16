"""T3: band book retention (``BookStore.delete_book_before``), Memory and SQLite.

Plan phase1-book-storage 0.2 (OQ2), 0.4a, 2.4, section 3 (retention in bounded steps),
BS11, R9 and the T3 criteria:

1. Only band rows with ``ts < cutoff`` are deleted (the cutoff itself is kept).
2. A repeat call returns 0, and a naive cutoff raises ``ValueError``.
3. With a step of 10, appends interleave (SQLite).
4. Pages are reused: the freelist gets the freed pages and later writes take them.
5. Memory parity.

A ``book_event`` row and its ``book_level`` rows go in the same transaction, so a reader
running between steps never sees a snapshot without levels or a delta without changes.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Awaitable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypeVar, cast
from uuid import UUID

import pytest
import pytest_asyncio

from polymake.events import BandDelta, BandSnapshot
from polymake.events.book import BandEvent
from polymake.store.memory import MemoryEventStore
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import (
    RUN1,
    StepClock,
    make_band_delta,
    make_band_snapshot,
    make_trade,
    t,
)
from tests.store.conftest import FullStore
from tests.store.helpers_book import capture_connections

R2 = UUID(int=200)
_T = TypeVar("_T")


async def guard(aw: Awaitable[_T]) -> _T:
    """Hang guard only (no sleeping): fail instead of blocking forever."""
    return await asyncio.wait_for(aw, timeout=10)


async def read(store: FullStore, token_id: str = "tokA") -> list[BandEvent]:
    async def go() -> list[BandEvent]:
        return [e async for e in store.read_book(token_id)]

    return await guard(go())


def deltas(
    n: int, *, first: int = 1, token_id: str = "tokA", run_id: UUID = RUN1
) -> list[BandDelta]:
    """``n`` deltas at ts t(first) .. t(first + n - 1); local_seq follows the ts."""
    return [
        make_band_delta(
            ts=t(i),
            local_seq=i,
            token_id=token_id,
            run_id=run_id,
            exchange_seq=1000 + i,
            changes=(("BUY", "0.48", "250"), ("SELL", "0.55", "100")),
            entered=(("BUY", "0.44", "300"),),
        )
        for i in range(first, first + n)
    ]


def has_levels(event: BandEvent) -> bool:
    if isinstance(event, BandSnapshot):
        return bool(event.payload.bids or event.payload.asks)
    assert isinstance(event, BandDelta)
    return bool(event.payload.changes or event.payload.entered)


# --- criterion 1: only ts < cutoff -------------------------------------------------


async def test_deletes_strictly_before_cutoff_and_keeps_the_boundary(store: FullStore) -> None:
    await store.append_many(deltas(5))
    assert await guard(store.delete_book_before(t(3))) == 2
    assert [e.ts for e in await read(store)] == [t(3), t(4), t(5)]


async def test_cutoff_before_everything_deletes_nothing(store: FullStore) -> None:
    evs = deltas(3, first=10)
    await store.append_many(evs)
    assert await guard(store.delete_book_before(t(10))) == 0
    assert await read(store) == evs


async def test_cutoff_after_everything_deletes_all(store: FullStore) -> None:
    await store.append_many([make_band_snapshot(ts=t(1), local_seq=1), *deltas(4, first=2)])
    assert await guard(store.delete_book_before(t(100))) == 5
    assert await read(store) == []


async def test_returns_book_event_rows_not_level_rows(store: FullStore) -> None:
    # One snapshot with 4 levels and one delta with 3 changes: 2 events, not 7 rows.
    await store.append_many(
        [
            make_band_snapshot(ts=t(1), local_seq=1),
            make_band_delta(
                ts=t(2),
                local_seq=2,
                changes=(("BUY", "0.48", "1"), ("BUY", "0.49", "2")),
                entered=(("SELL", "0.55", "3"),),
            ),
        ]
    )
    assert await guard(store.delete_book_before(t(10))) == 2


async def test_all_tokens_and_runs_are_cut_and_later_rows_kept(store: FullStore) -> None:
    old_a = deltas(2, first=1, token_id="tokA")
    old_b = deltas(2, first=1, token_id="tokB", run_id=R2)
    new_a = deltas(2, first=20, token_id="tokA")
    new_b = deltas(1, first=21, token_id="tokB", run_id=R2)
    await store.append_many([*old_a, *old_b, *new_a, *new_b])
    assert await guard(store.delete_book_before(t(10))) == 4
    assert await read(store, "tokA") == new_a
    assert await read(store, "tokB") == new_b


async def test_cutting_a_base_leaves_the_later_deltas_readable(store: FullStore) -> None:
    # R9: retention may delete the snapshot a later delta depends on.
    snap = make_band_snapshot(ts=t(1), local_seq=1)
    later = deltas(3, first=5)
    await store.append_many([snap, *later])
    assert await guard(store.delete_book_before(t(4))) == 1
    got = await read(store)
    assert got == later
    assert all(has_levels(e) for e in got)


async def test_trades_and_sequence_numbers_survive(store: FullStore) -> None:
    trades = [make_trade(1, ts=t(1)), make_trade(2, ts=t(2))]
    await store.append_many([trades[0], *deltas(3), trades[1]])
    assert await guard(store.delete_book_before(t(100))) == 3

    async def go() -> list[tuple[int, object]]:
        return [(x.seq, x.event) async for x in store.replay()]

    assert await guard(go()) == [(1, trades[0]), (2, trades[1])]
    assert await store.last_seq() == 2
    assert await store.append(make_trade(3, ts=t(3))) == 3


# --- criterion 2: repeat returns 0, naive raises ------------------------------------


async def test_repeat_call_returns_zero(store: FullStore) -> None:
    await store.append_many(deltas(6))
    assert await guard(store.delete_book_before(t(5))) == 4
    assert await guard(store.delete_book_before(t(5))) == 0
    assert await guard(store.delete_book_before(t(3))) == 0
    assert [e.ts for e in await read(store)] == [t(5), t(6)]


async def test_empty_store_returns_zero(store: FullStore) -> None:
    assert await guard(store.delete_book_before(t(5))) == 0


@pytest.mark.parametrize(
    "naive", [t(10).replace(tzinfo=None), t(0).replace(tzinfo=None, year=1970)]
)
async def test_naive_cutoff_raises_and_deletes_nothing(store: FullStore, naive: datetime) -> None:
    evs = deltas(3)
    await store.append_many(evs)
    with pytest.raises(ValueError):
        await guard(store.delete_book_before(naive))
    assert await read(store) == evs


async def test_naive_cutoff_raises_on_empty_store(store: FullStore) -> None:
    with pytest.raises(ValueError):
        await guard(store.delete_book_before(t(10).replace(tzinfo=None)))


async def test_aware_non_utc_cutoff_is_compared_as_an_instant(store: FullStore) -> None:
    await store.append_many(deltas(5))
    plus5 = timezone(timedelta(hours=5))
    cutoff = t(3).astimezone(plus5)  # same instant as t(3), different wall clock
    assert cutoff.utcoffset() == timedelta(hours=5)
    assert await guard(store.delete_book_before(cutoff)) == 2
    assert [e.ts for e in await read(store)] == [t(3), t(4), t(5)]


# --- steps, dedup and reuse after a delete ------------------------------------------


@pytest.mark.parametrize("step", [1, 3, 10, 20_000])
async def test_total_is_independent_of_step_size(store: FullStore, step: int) -> None:
    await store.append_many(deltas(25))
    keep = deltas(2, first=100)
    await store.append_many(keep)
    assert await guard(store.delete_book_before(t(50), max_rows_per_step=step)) == 25
    assert await read(store) == keep


async def test_deleted_keys_can_be_appended_again_and_are_not_duplicates(
    store: FullStore,
) -> None:
    evs = deltas(3)
    await store.append_many(evs)
    await guard(store.delete_book_before(t(100)))
    await store.append_many(evs)
    assert store.book_duplicates == 0
    assert await read(store) == evs
    await store.append(evs[0])
    assert store.book_duplicates == 1


async def test_retained_rows_still_dedupe(store: FullStore) -> None:
    evs = deltas(4)
    await store.append_many(evs)
    await guard(store.delete_book_before(t(3)))
    await store.append(evs[3])
    assert store.book_duplicates == 1
    assert await read(store) == evs[2:]


async def test_a_reader_between_steps_never_sees_half_an_event(store: FullStore) -> None:
    """Event rows and their level rows are deleted together (same transaction)."""
    evs: list[BandEvent] = [make_band_snapshot(ts=t(1), local_seq=1)]
    evs += deltas(80, first=2)
    await store.append_many(evs)
    task = asyncio.create_task(store.delete_book_before(t(60), max_rows_per_step=1))
    seen = 0
    while not task.done():
        for e in await read(store):
            assert has_levels(e)
            seen += 1
        await asyncio.sleep(0)  # yield only; no real waiting
    assert await guard(task) == 59
    assert seen > 0
    assert [e.ts for e in await read(store)] == [t(i) for i in range(60, 82)]


# --- SQLite specifics ---------------------------------------------------------------


@pytest_asyncio.fixture
async def sqlite_store(tmp_path: Path) -> AsyncIterator[SqliteEventStore]:
    s = await SqliteEventStore.open(tmp_path / "events.db", clock=StepClock(t(1000)))
    yield s
    await s.close()


def ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def count(path: Path, table: str) -> int:
    with ro(path) as con:
        (n,) = con.execute(f"SELECT count(*) FROM {table}").fetchone()
        return int(n)


_HALF_EVENTS = """
SELECT
  (SELECT count(*) FROM book_level l WHERE NOT EXISTS (
     SELECT 1 FROM book_event e WHERE e.token_no = l.token_no AND e.ts_us = l.ts_us
       AND e.run_no = l.run_no AND e.local_seq = l.local_seq))
+ (SELECT count(*) FROM book_event e WHERE NOT EXISTS (
     SELECT 1 FROM book_level l WHERE e.token_no = l.token_no AND e.ts_us = l.ts_us
       AND e.run_no = l.run_no AND e.local_seq = l.local_seq))
"""


def half_events(path: Path) -> int:
    with ro(path) as con:
        (n,) = con.execute(_HALF_EVENTS).fetchone()
        return int(n)


async def test_sqlite_level_rows_go_with_their_events(
    sqlite_store: SqliteEventStore, tmp_path: Path
) -> None:
    path = tmp_path / "events.db"
    old = deltas(5)  # 3 level rows each
    keep = deltas(2, first=50)
    await sqlite_store.append_many([*old, *keep])
    assert count(path, "book_level") == 21
    assert await guard(sqlite_store.delete_book_before(t(10), max_rows_per_step=2)) == 5
    assert count(path, "book_event") == 2
    assert count(path, "book_level") == 6
    assert half_events(path) == 0


async def test_sqlite_lookup_rows_are_never_deleted(
    sqlite_store: SqliteEventStore, tmp_path: Path
) -> None:
    path = tmp_path / "events.db"
    await sqlite_store.append_many(
        [*deltas(2, token_id="tokA"), *deltas(2, token_id="tokB", run_id=R2)]
    )
    before = {tb: count(path, tb) for tb in ("book_token", "book_run", "book_epoch")}
    assert before == {"book_token": 2, "book_run": 2, "book_epoch": 1}
    assert await guard(sqlite_store.delete_book_before(t(100))) == 4
    assert count(path, "book_event") == 0
    assert count(path, "book_level") == 0
    assert {tb: count(path, tb) for tb in before} == before


async def test_sqlite_events_table_is_untouched(
    sqlite_store: SqliteEventStore, tmp_path: Path
) -> None:
    path = tmp_path / "events.db"
    await sqlite_store.append_many([make_trade(1, ts=t(1)), *deltas(3), make_trade(2, ts=t(2))])
    before = count(path, "events")
    assert before == 2
    await guard(sqlite_store.delete_book_before(t(100)))
    assert count(path, "events") == before


async def test_sqlite_survives_reopen_after_retention(tmp_path: Path) -> None:
    path = tmp_path / "events.db"
    keep = deltas(2, first=50)
    first: FullStore = await SqliteEventStore.open(path, clock=StepClock(t(1000)))
    await first.append_many([*deltas(5), *keep])
    await guard(first.delete_book_before(t(10)))
    await first.close()
    again: FullStore = await SqliteEventStore.open(path, clock=StepClock(t(2000)))
    try:
        assert await read(again) == keep
    finally:
        await again.close()


async def test_sqlite_appends_interleave_between_steps(
    sqlite_store: SqliteEventStore, tmp_path: Path
) -> None:
    """With a step of 10 the deletion yields between steps, so an append is not starved."""
    path = tmp_path / "events.db"
    await sqlite_store.append_many(deltas(100))
    new = deltas(3, first=500)
    task = asyncio.create_task(sqlite_store.delete_book_before(t(200), max_rows_per_step=10))
    await asyncio.sleep(0)  # let the first step get queued; no real waiting
    await guard(sqlite_store.append_many(new))
    # 10 steps are needed and the append ran inside them, so the deletion is still going.
    assert not task.done()
    assert await guard(task) == 100
    got = await read(sqlite_store)
    assert got == new
    assert half_events(path) == 0
    assert count(path, "book_event") == 3
    assert count(path, "book_level") == 9


async def test_old_ts_rows_appended_mid_deletion_are_deleted_in_the_same_pass(
    store: FullStore,
) -> None:
    # Late rows for the same token land after the deletion cursor, so the same call
    # removes them; no corruption and no duplicate.
    await store.append_many(deltas(60))
    task = asyncio.create_task(store.delete_book_before(t(200), max_rows_per_step=10))
    await asyncio.sleep(0)  # yield only: the first step runs, then the task yields
    await guard(store.append_many(deltas(2, first=70)))
    assert await guard(task) == 62
    assert await guard(store.delete_book_before(t(200))) == 0
    assert await read(store) == []


@pytest.mark.parametrize("bad", [0, -1])
async def test_max_rows_per_step_below_one_rejected(store: FullStore, bad: int) -> None:
    evs = deltas(3)
    await store.append_many(evs)
    with pytest.raises(ValueError):
        await guard(store.delete_book_before(t(100), max_rows_per_step=bad))
    assert await read(store) == evs


async def test_equal_ts_tie_across_runs_is_cut_exactly_at_every_step_boundary(
    store: FullStore,
) -> None:
    tie = [
        make_band_delta(ts=t(5), local_seq=seq, run_id=run, exchange_seq=seq)
        for run in (RUN1, R2)
        for seq in (1, 2)
    ]
    keep = make_band_delta(ts=t(6), local_seq=3, run_id=RUN1, exchange_seq=3)
    await store.append_many([*tie, keep])
    assert await guard(store.delete_book_before(t(5), max_rows_per_step=1)) == 0
    assert len(await read(store)) == 5
    assert await guard(store.delete_book_before(t(6), max_rows_per_step=1)) == 4
    assert await read(store) == [keep]
    assert await guard(store.delete_book_before(t(6), max_rows_per_step=1)) == 0


async def test_sqlite_equal_ts_tie_leaves_no_orphans(
    sqlite_store: SqliteEventStore, tmp_path: Path
) -> None:
    path = tmp_path / "events.db"
    await sqlite_store.append_many(
        [
            make_band_delta(ts=t(5), local_seq=seq, run_id=run, exchange_seq=seq)
            for run in (RUN1, R2)
            for seq in (1, 2)
        ]
    )
    assert await guard(sqlite_store.delete_book_before(t(6), max_rows_per_step=1)) == 4
    assert count(path, "book_event") == 0
    assert count(path, "book_level") == 0
    assert half_events(path) == 0


async def test_sqlite_reader_connection_never_sees_half_an_event_between_steps(
    sqlite_store: SqliteEventStore, tmp_path: Path
) -> None:
    path = tmp_path / "events.db"
    await sqlite_store.append_many([make_band_snapshot(ts=t(1), local_seq=1), *deltas(80, first=2)])
    task = asyncio.create_task(sqlite_store.delete_book_before(t(70), max_rows_per_step=1))
    polls = 0
    while not task.done():
        assert half_events(path) == 0
        polls += 1
        await asyncio.sleep(0)
    assert await guard(task) == 69
    assert polls > 0
    assert half_events(path) == 0


def pragma(path: Path, name: str) -> int:
    with ro(path) as con:
        (n,) = con.execute(f"PRAGMA {name}").fetchone()
        return int(n)


async def test_sqlite_freed_pages_go_to_the_freelist_and_are_reused(
    sqlite_store: SqliteEventStore, tmp_path: Path
) -> None:
    path = tmp_path / "events.db"
    n = 3000
    await sqlite_store.append_many(deltas(n))
    grown = pragma(path, "page_count")
    assert pragma(path, "freelist_count") == 0

    assert await guard(sqlite_store.delete_book_before(t(n + 1))) == n
    freed = pragma(path, "freelist_count")
    assert freed > 0
    assert pragma(path, "page_count") >= grown - 1  # the file is not shrunk (no vacuum)

    # The same volume again, with newer timestamps, comes out of the freelist.
    await sqlite_store.append_many(deltas(n, first=10_000))
    assert pragma(path, "freelist_count") < freed
    assert pragma(path, "page_count") <= grown + max(5, grown // 20)


# --- TR6: retention skips tokens that are fully purged -----------------------------------------


def _token_deltas(token_id: str, ts_n: int) -> BandDelta:
    return make_band_delta(
        ts=t(ts_n),
        local_seq=1,
        token_id=token_id,
        exchange_seq=1000 + ts_n,
        changes=(("BUY", "0.48", "1"),),
    )


async def test_tr6_total_deleted_is_the_same_across_many_tokens(store: FullStore) -> None:
    await store.append_many([_token_deltas(f"tok{i:03d}", 1) for i in range(50)])
    await store.append_many([_token_deltas("tok000", 50)])
    assert await guard(store.delete_book_before(t(10), max_rows_per_step=7)) == 50
    assert await guard(store.delete_book_before(t(10), max_rows_per_step=7)) == 0
    assert [e.ts for e in await read(store, "tok000")] == [t(50)]


async def test_tr6_second_pass_over_500_purged_tokens_runs_few_statements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cons = capture_connections(monkeypatch)
    s = await SqliteEventStore.open(tmp_path / "events.db", clock=StepClock(t(1000)))
    try:
        await s.append_many([_token_deltas(f"tok{i:03d}", 1) for i in range(500)])
        assert await guard(s.delete_book_before(t(10))) == 500
        await s.append_many([_token_deltas("tok250", 50)])
        con = cons[-1]
        statements: list[str] = []
        con.set_trace_callback(statements.append)
        assert await guard(s.delete_book_before(t(10))) == 0
        con.set_trace_callback(None)
        assert [e.ts for e in await read(s, "tok250")] == [t(50)]
    finally:
        await s.close()
    real = [st for st in statements if st.strip()]
    assert len(real) <= 6, real


async def test_tr6_memory_store_drops_empty_token_books() -> None:
    s = MemoryEventStore(StepClock(t(1000)))
    await s.append_many([_token_deltas(f"tok{i:03d}", 1) for i in range(20)])
    await s.append_many([_token_deltas("tok005", 50)])
    assert await guard(s.delete_book_before(t(10))) == 20
    books = cast("dict[str, object]", vars(s)["_books"])
    assert set(books) == {"tok005"}
    assert [e.ts for e in await read(s, "tok005")] == [t(50)]
