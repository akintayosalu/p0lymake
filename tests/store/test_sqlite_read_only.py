"""Read-only open of an existing SqliteEventStore (plan phase2 risk R4).

Assumed interface: ``await SqliteEventStore.open_read_only(path, *, clock)``. A read-only
store never changes the main file (an empty -wal/-shm may be created next to a cleanly
closed store), never checkpoints, takes no write lock,
refuses writes and retention, and refuses a missing or non-format-2 file without
creating it. Real SQLite files in tmp_path; no network, no sleeps.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from polymake.contracts.store import StoreFormatError
from polymake.events import EventBase
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import (
    StepClock,
    make_band_delta,
    make_band_snapshot,
    make_trade,
    t,
)

READ_ONLY_MATCH = r"(?i)read[- ]only"


def events() -> list[EventBase]:
    return [
        make_trade(1, ts=t(1)),
        make_band_snapshot(ts=t(2), local_seq=1),
        make_band_delta(ts=t(3), local_seq=2),
        make_trade(2, ts=t(4)),
    ]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def build(path: Path) -> None:
    s = await SqliteEventStore.open(path, clock=StepClock(t(100)))
    await s.append_many(events())
    await s.close()


async def open_ro(path: Path) -> SqliteEventStore:
    return await SqliteEventStore.open_read_only(path, clock=StepClock(t(100)))


async def drain(store: SqliteEventStore) -> tuple[list[Any], list[Any]]:
    replayed = [e async for e in store.replay()]
    book = [e async for e in store.read_book("tokA")]
    return replayed, book


async def test_clean_store_untouched(tmp_path: Path) -> None:
    db = tmp_path / "events.db"
    await build(db)
    before_sha, before_mtime = sha(db), db.stat().st_mtime_ns
    assert not (tmp_path / "events.db-wal").exists()

    s = await open_ro(db)
    replayed, book = await drain(s)
    await s.close()

    assert len(replayed) == 2 and len(book) == 2
    assert sha(db) == before_sha
    assert db.stat().st_mtime_ns == before_mtime
    wal = tmp_path / "events.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0  # empty side file is harmless


async def test_wal_rows_visible_and_wal_unchanged(tmp_path: Path) -> None:
    live = tmp_path / "live"
    live.mkdir()
    crashed = tmp_path / "crashed"
    crashed.mkdir()
    # A writer that is still open (never checkpointed): snapshot its files as a crash image.
    w = await SqliteEventStore.open(live / "events.db", clock=StepClock(t(100)))
    await w.append_many(events())
    shutil.copy(live / "events.db", crashed / "events.db")
    shutil.copy(live / "events.db-wal", crashed / "events.db-wal")
    await w.close()

    db, wal = crashed / "events.db", crashed / "events.db-wal"
    assert wal.stat().st_size > 0
    main_before, wal_before = sha(db), sha(wal)
    mtime_before = db.stat().st_mtime_ns

    s = await open_ro(db)
    replayed, book = await drain(s)
    await s.close()

    assert len(replayed) == 2 and len(book) == 2  # rows that exist only in the WAL
    assert sha(db) == main_before
    assert db.stat().st_mtime_ns == mtime_before
    assert wal.exists() and sha(wal) == wal_before


async def test_not_blocked_by_open_write_transaction(tmp_path: Path) -> None:
    db = tmp_path / "events.db"
    await build(db)
    writer = sqlite3.connect(db, isolation_level=None, timeout=0)
    writer.execute("BEGIN IMMEDIATE")
    try:
        s = await asyncio.wait_for(open_ro(db), timeout=2)
        replayed, book = await asyncio.wait_for(drain(s), timeout=2)
        await s.close()
        assert len(replayed) == 2 and len(book) == 2
    finally:
        writer.execute("ROLLBACK")
        writer.close()


async def test_writes_and_retention_raise(tmp_path: Path) -> None:
    db = tmp_path / "events.db"
    await build(db)
    before = sha(db)
    s = await open_ro(db)
    last = await s.last_seq()
    with pytest.raises(RuntimeError, match=READ_ONLY_MATCH):
        await s.append(make_trade(9, ts=t(9)))
    with pytest.raises(RuntimeError, match=READ_ONLY_MATCH):
        await s.append_many([make_trade(9, ts=t(9))])
    with pytest.raises(RuntimeError, match=READ_ONLY_MATCH):
        await s.delete_book_before(t(1000))
    assert await s.last_seq() == last  # nothing was written
    assert len([e async for e in s.replay()]) == 2  # still usable afterwards
    await s.close()
    assert sha(db) == before


async def test_missing_and_foreign_format_refused(tmp_path: Path) -> None:
    missing = tmp_path / "nope.db"
    with pytest.raises(FileNotFoundError):
        await open_ro(missing)
    assert not missing.exists()
    assert not (tmp_path / "nope.db-wal").exists()

    old = tmp_path / "old.db"
    await build(old)
    con = sqlite3.connect(old)
    con.execute("UPDATE meta SET value = '1' WHERE key = 'store_format_version'")
    con.commit()
    con.close()
    before = sha(old)
    with pytest.raises(StoreFormatError):
        await open_ro(old)
    assert sha(old) == before


async def test_results_match_normal_open(tmp_path: Path) -> None:
    db = tmp_path / "events.db"
    await build(db)
    normal = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    expected = await drain(normal)
    expected_last = await normal.last_seq()
    await normal.close()

    s = await open_ro(db)
    got = await drain(s)
    got_last = await s.last_seq()
    await s.close()

    assert got == expected
    assert got_last == expected_last
