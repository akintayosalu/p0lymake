"""T1: SQLite store format 2, band append routing, refusal of other formats.

Plan docs/plans/phase1-book-storage.md section 3 (schema), section 4 (worked example),
T1 criteria 1 to 9, ADR 0002. Raw ``sqlite3`` connections only inspect or tamper.
Time is injected (StepClock); there are no sleeps and no network.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from polymake.contracts.store import StoreFormatError
from polymake.events import (
    BandDelta,
    BandSnapshot,
    FeedStatus,
    TradeObserved,
)
from polymake.store.sqlite import STORE_FORMAT_VERSION, SqliteEventStore
from tests.conftest import (
    StepClock,
    make_band_delta,
    make_band_snapshot,
    make_trade,
    t,
)
from tests.store.helpers_book import (
    R1,
    R2,
    capture_connections,
    feed_status,
    rows,
    us,
)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "events.db"


async def open_store(db: Path) -> SqliteEventStore:
    return await SqliteEventStore.open(db, clock=StepClock(t(100)))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- criterion 1: schema ---------------------------------------------------------

_COLUMNS = {
    "book_token": ["token_no", "token_id", "condition_id"],
    "book_run": ["run_no", "run_id"],
    "book_epoch": ["epoch_no", "epoch"],
    "book_event": [
        "token_no",
        "ts_us",
        "run_no",
        "local_seq",
        "is_snapshot",
        "exch_ms",
        "epoch_no",
        "exch_seq",
        "best_bid",
        "best_ask",
        "band_width",
    ],
    "book_level": [
        "token_no",
        "ts_us",
        "run_no",
        "local_seq",
        "side",
        "price",
        "size",
        "kind",
    ],
}

_PK = {
    "book_event": ["token_no", "ts_us", "run_no", "local_seq"],
    "book_level": ["token_no", "ts_us", "run_no", "local_seq", "side", "price"],
}


async def test_new_file_has_format_2_schema(db: Path) -> None:
    s = await open_store(db)
    await s.close()
    for table, cols in _COLUMNS.items():
        info = rows(db, f"PRAGMA table_info({table})")
        assert [r[1] for r in info] == cols, table
    for table, pk in _PK.items():
        info = rows(db, f"PRAGMA table_info({table})")
        by_pos = sorted((r[5], r[1]) for r in info if r[5] > 0)
        assert [name for _, name in by_pos] == pk, table
        (sql,) = rows(db, "SELECT sql FROM sqlite_master WHERE name = ?", table)[0]
        assert "WITHOUT ROWID" in sql.upper(), table
    # Lookup tables: INTEGER PRIMARY KEY (a rowid alias) plus one UNIQUE text column.
    for table, key, uniq in (
        ("book_token", "token_no", "token_id"),
        ("book_run", "run_no", "run_id"),
        ("book_epoch", "epoch_no", "epoch"),
    ):
        info = {r[1]: r for r in rows(db, f"PRAGMA table_info({table})")}
        assert info[key][2].upper() == "INTEGER" and info[key][5] == 1
        unique_cols = [
            [c[2] for c in rows(db, f"PRAGMA index_info({idx[1]})")]
            for idx in rows(db, f"PRAGMA index_list({table})")
            if idx[2] == 1
        ]
        assert [uniq] in unique_cols, table
    assert rows(db, "SELECT value FROM meta WHERE key = 'store_format_version'") == [("2",)]


async def test_book_tables_have_no_secondary_index(db: Path) -> None:
    s = await open_store(db)
    await s.close()
    for table in ("book_event", "book_level"):
        for _seq, name, _unique, origin, _partial in rows(db, f"PRAGMA index_list({table})"):
            assert origin == "pk", f"{table} has non-PK index {name}"
    explicit = rows(
        db,
        "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
        " AND tbl_name IN ('book_event', 'book_level')",
    )
    assert explicit == []
    # The events table keeps its two replay indexes (unchanged by format 2).
    names = {r[0] for r in rows(db, "SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"events_ts_seq", "events_type_ts_seq"} <= names


async def test_pragmas_synchronous_normal_and_64mib_cache(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cons = capture_connections(monkeypatch)
    s = await open_store(db)
    try:
        con = cons[-1]  # the one long-lived working connection (a refusal probe is closed)
        assert con.execute("PRAGMA synchronous").fetchone() == (1,)
        assert con.execute("PRAGMA cache_size").fetchone() == (-65536,)
        assert con.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    finally:
        await s.close()


def test_store_format_version_is_2() -> None:
    assert STORE_FORMAT_VERSION == "2"


async def test_reopening_format_2_file_works(db: Path) -> None:
    s = await open_store(db)
    await s.append(make_trade(1))
    await s.close()
    s2 = await open_store(db)
    try:
        assert await s2.last_seq() == 1
    finally:
        await s2.close()


async def test_empty_preexisting_file_becomes_format_2(db: Path) -> None:
    sqlite3.connect(db).close()  # a zero-table file, as a fresh sqlite file
    s = await open_store(db)
    await s.close()
    assert rows(db, "SELECT value FROM meta WHERE key = 'store_format_version'") == [("2",)]


async def test_closed_store_file_readable_read_only(db: Path) -> None:
    s = await open_store(db)
    await s.append_many([make_band_snapshot(ts=t(1)), make_trade(1, ts=t(1))])
    await s.close()
    assert rows(db, "SELECT count(*) FROM book_event") == [(1,)]
    assert rows(db, "SELECT count(*) FROM events") == [(1,)]


# --- criterion 2: refusal of other formats ----------------------------------------


def build_format_1_file(path: Path) -> None:
    """A format-1 store built with raw SQL (rollback journal, so the bytes are static)."""
    con = sqlite3.connect(path)
    try:
        con.executescript(
            """
            CREATE TABLE events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                type TEXT NOT NULL,
                ts_us INTEGER NOT NULL,
                recorded_at_us INTEGER NOT NULL,
                source TEXT NOT NULL,
                schema_version INTEGER NOT NULL,
                correlation_id TEXT NULL,
                causation_id TEXT NULL,
                body TEXT NOT NULL
            );
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta (key, value) VALUES ('store_format_version', '1');
            INSERT INTO events (event_id, type, ts_us, recorded_at_us, source,
                schema_version, body)
            VALUES ('00000000-0000-0000-0000-000000000001', 'book.legacy_type', 1, 1,
                'marketdata', 1, '{}');
            """
        )
        con.commit()
    finally:
        con.close()


async def test_format_1_file_refused_and_left_unchanged(db: Path) -> None:
    build_format_1_file(db)
    before = db.read_bytes()
    listing = sorted(p.name for p in db.parent.iterdir())
    with pytest.raises(StoreFormatError) as info:
        await open_store(db)
    msg = str(info.value)
    assert str(db) in msg
    assert "'1'" in msg
    assert "sqlite3 -readonly" in msg
    assert f'"file:{db}?immutable=1"' in msg  # plain -readonly fails on a closed WAL file
    assert "docs/runbook-phase1.md" in msg
    assert "store-format-1" in msg
    assert db.read_bytes() == before
    assert sorted(p.name for p in db.parent.iterdir()) == listing  # no -wal / -shm / journal
    # Still plain format 1: nothing of format 2 was added.
    assert rows(db, "SELECT value FROM meta WHERE key = 'store_format_version'") == [("1",)]
    tables = {r[0] for r in rows(db, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not tables & {"book_event", "book_level", "book_token", "book_run", "book_epoch"}


async def test_format_1_refused_every_time_not_upgraded(db: Path) -> None:
    build_format_1_file(db)
    for _ in range(2):
        with pytest.raises(StoreFormatError):
            await open_store(db)
    assert rows(db, "SELECT value FROM meta") == [("1",)]


async def test_format_99_refused_naming_path_and_format(db: Path) -> None:
    s = await open_store(db)
    await s.close()
    con = sqlite3.connect(db)
    con.execute("UPDATE meta SET value = '99' WHERE key = 'store_format_version'")
    con.commit()
    con.close()
    with pytest.raises(StoreFormatError) as info:
        await open_store(db)
    assert str(db) in str(info.value)
    assert "'99'" in str(info.value)
    assert rows(db, "SELECT value FROM meta") == [("99",)]


async def test_wal_mode_format_1_store_refused_without_touching_main_file(
    tmp_path: Path,
) -> None:
    """S1: a real WAL-mode format-1 store (rows still only in the -wal) is not checkpointed."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    live = src / "events.db"
    writer = sqlite3.connect(live, isolation_level=None)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.executescript(
            """
            CREATE TABLE events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                type TEXT NOT NULL,
                ts_us INTEGER NOT NULL,
                recorded_at_us INTEGER NOT NULL,
                source TEXT NOT NULL,
                schema_version INTEGER NOT NULL,
                correlation_id TEXT NULL,
                causation_id TEXT NULL,
                body TEXT NOT NULL
            );
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta (key, value) VALUES ('store_format_version', '1');
            """
        )
        for n in range(1, 51):
            writer.execute(
                "INSERT INTO events (event_id, type, ts_us, recorded_at_us, source,"
                " schema_version, body) VALUES (?, 'book.old', ?, ?, 'marketdata', 1, '{}')",
                (f"00000000-0000-0000-0000-{n:012d}", n, n),
            )
        copy = dst / "events.db"
        shutil.copyfile(live, copy)
        wal = live.with_name(live.name + "-wal")
        assert wal.stat().st_size > 0  # the rows live only in the WAL
        shutil.copyfile(wal, copy.with_name(copy.name + "-wal"))
    finally:
        writer.close()
    before = copy.read_bytes()
    with pytest.raises(StoreFormatError) as info:
        await open_store(copy)
    assert "'1'" in str(info.value)
    assert copy.read_bytes() == before  # side files may appear; the main file must not change


async def test_file_without_meta_refused_unchanged(db: Path) -> None:
    """S2: a table but no ``meta`` table: refused, "no store format", bytes unchanged."""
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, body TEXT)")
    con.execute("INSERT INTO events (body) VALUES ('x')")
    con.commit()
    con.close()
    before = db.read_bytes()
    with pytest.raises(StoreFormatError, match="no store format"):
        await open_store(db)
    assert db.read_bytes() == before


async def test_file_with_meta_table_but_no_format_row_refused_unchanged(db: Path) -> None:
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, body TEXT)")
    con.commit()
    con.close()
    before = db.read_bytes()
    with pytest.raises(StoreFormatError, match="no store format"):
        await open_store(db)
    assert db.read_bytes() == before


async def test_refusal_leaves_no_executor_thread_behind(db: Path) -> None:
    import threading

    build_format_1_file(db)
    before = {th.name for th in threading.enumerate()}
    with pytest.raises(StoreFormatError):
        await open_store(db)
    after = {th.name for th in threading.enumerate()}
    assert not {n for n in after - before if "polymake-store" in n}


def test_old_test_files_no_longer_use_legacy_book_delta() -> None:
    """T1 deletes: the legacy delta-type use in test_sqlite_written.py."""
    text = (Path(__file__).parent / "test_sqlite_written.py").read_text()
    assert "make_delta(" not in text
    assert "book." + "delta" not in text


# --- criterion 3: routing and atomicity --------------------------------------------


def mixed_batch() -> list[Any]:
    return [
        make_trade(1, ts=t(1)),
        make_band_delta(ts=t(2), local_seq=42, exchange_epoch="P", exchange_seq=1002),
        feed_status(t(3)),
        make_band_snapshot(ts=t(4), local_seq=44, exchange_epoch=None, exchange_seq=None),
    ]


async def test_append_many_routes_band_events_with_zero_seq(db: Path) -> None:
    s = await open_store(db)
    try:
        assert await s.append_many(mixed_batch()) == [1, 0, 2, 0]
        assert await s.last_seq() == 2
        assert [x.seq for x in [y async for y in s.replay()]] == [1, 2]
    finally:
        await s.close()
    assert rows(db, "SELECT seq, type FROM events ORDER BY seq") == [
        (1, "trade.observed"),
        (2, "feed.status"),
    ]
    assert rows(db, "SELECT epoch_no, epoch FROM book_epoch") == [(1, "P")]
    assert rows(db, "SELECT count(*) FROM book_event") == [(2,)]
    # The unsequenced snapshot has no epoch, no seq.
    assert rows(
        db, "SELECT is_snapshot, epoch_no, exch_seq FROM book_event ORDER BY local_seq"
    ) == [
        (0, 1, 1002),
        (1, None, None),
    ]


async def test_append_single_band_event_returns_zero(db: Path) -> None:
    s = await open_store(db)
    try:
        assert await s.append(make_band_snapshot(ts=t(1))) == 0
        assert await s.append(make_band_delta(ts=t(2))) == 0
        assert await s.last_seq() == 0
        assert [x async for x in s.replay()] == []
    finally:
        await s.close()


async def test_band_only_batch_and_duplicate_trade_seq_in_same_batch(db: Path) -> None:
    s = await open_store(db)
    try:
        assert await s.append_many([make_trade(1), make_trade(2)]) == [1, 2]
        out = await s.append_many(
            [make_band_snapshot(ts=t(1)), make_trade(1), make_band_delta(ts=t(2), local_seq=2)]
        )
        assert out == [0, 1, 0]  # an existing trade keeps its seq; band events are 0
        assert s.duplicate_conflicts == 0
    finally:
        await s.close()


async def test_replay_never_yields_band_events_and_refuses_band_types(db: Path) -> None:
    s = await open_store(db)
    try:
        await s.append_many(mixed_batch())
        got = [x.event async for x in s.replay()]
        assert [type(e) for e in got] == [TradeObserved, FeedStatus]
        for band_type in (BandDelta, BandSnapshot):
            with pytest.raises(ValueError):
                async for _ in s.replay(types=[band_type]):
                    pass
        with pytest.raises(ValueError):
            async for _ in s.replay(types=[TradeObserved, BandDelta]):
                pass
    finally:
        await s.close()


async def test_failed_batch_rolls_back_book_and_lookup_rows(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import polymake.store.sqlite as mod

    s = await open_store(db)
    try:
        real = mod.dump_event
        calls = {"n": 0}

        def flaky(event: Any) -> str:
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("codec boom")
            return real(event)

        monkeypatch.setattr(mod, "dump_event", flaky)
        delta = make_band_delta(ts=t(1), local_seq=1, exchange_epoch="P")
        snap = make_band_snapshot(ts=t(2), token_id="tokB", local_seq=1, run_id=R2)
        with pytest.raises(Exception, match="codec boom"):
            await s.append_many([delta, snap, make_trade(1), make_trade(2)])
        monkeypatch.setattr(mod, "dump_event", real)
        for table in ("book_event", "book_level", "book_token", "book_run", "book_epoch", "events"):
            assert rows(db, f"SELECT count(*) FROM {table}") == [(0,)], table
        assert s.book_duplicates == 0
        assert dict(s.written_by_type) == {}
        # The lookup caches must not remember ids from the rolled-back transaction.
        assert await s.append_many([make_band_delta(ts=t(3), token_id="tokB", local_seq=1)]) == [0]
        assert rows(db, "SELECT token_no, token_id FROM book_token") == [(1, "tokB")]
        assert rows(db, "SELECT token_no FROM book_event") == [(1,)]
        assert rows(db, "SELECT run_no, run_id FROM book_run") == [(1, str(R1))]
    finally:
        await s.close()


# --- criterion 4: the section 4 worked example --------------------------------------

E1, E2, E6, E8 = 1795780801001, 1795780802002, 1795780806006, 1795780808008


def worked_example_events() -> list[Any]:
    f1 = make_band_delta(
        ts=t(1),
        local_seq=42,
        changes=(("BUY", "0.48", "250"),),
        best_bid="0.5",
        best_ask="0.52",
        exchange_timestamp_ms=E1,
        exchange_epoch="P",
        exchange_seq=1002,
    )
    f2 = make_band_delta(
        ts=t(2),
        local_seq=43,
        changes=(("BUY", "0.50", "0"),),
        entered=(("BUY", "0.44", "300"),),
        best_bid="0.48",
        best_ask="0.52",
        exchange_timestamp_ms=E2,
        exchange_epoch="P",
        exchange_seq=1003,
    )
    trade_b = make_trade(7, ts=t(3), token_id="tokB", price="0.50", size="100", side="BUY")
    snap = make_band_snapshot(
        ts=t(6),
        local_seq=44,
        bids=(("0.44", "320"), ("0.48", "250")),
        asks=(("0.55", "100"), ("0.52", "150")),
        band_width="0.05",
        exchange_timestamp_ms=E6,
        exchange_epoch=None,
        exchange_seq=None,
    )
    r2_snap = make_band_snapshot(
        ts=t(8),
        local_seq=1,
        run_id=R2,
        bids=(("0.4", "10"),),
        asks=(("0.6", "10"),),
        exchange_timestamp_ms=E8,
        exchange_epoch=None,
        exchange_seq=None,
    )
    return [f1, f2, trade_b, snap, r2_snap]


async def test_worked_example_rows_are_written_exactly(db: Path) -> None:
    s = await open_store(db)
    try:
        out = await s.append_many(worked_example_events())
        assert out == [0, 0, 1, 0, 0]
    finally:
        await s.close()
    assert rows(db, "SELECT * FROM book_token") == [(1, "tokA", "0xcond1")]
    assert rows(db, "SELECT * FROM book_run ORDER BY run_no") == [(1, str(R1)), (2, str(R2))]
    assert rows(db, "SELECT * FROM book_epoch") == [(1, "P")]
    T = us
    assert rows(db, "SELECT * FROM book_event ORDER BY ts_us") == [
        (1, T(t(1)), 1, 42, 0, E1, 1, 1002, 500000, 520000, None),
        (1, T(t(2)), 1, 43, 0, E2, 1, 1003, 480000, 520000, None),
        (1, T(t(6)), 1, 44, 1, E6, None, None, None, None, 50000),
        (1, T(t(8)), 2, 1, 1, E8, None, None, None, None, 50000),
    ]
    assert rows(db, "SELECT * FROM book_level ORDER BY ts_us, side, price") == [
        (1, T(t(1)), 1, 42, 0, 480000, 250000000, 0),
        (1, T(t(2)), 1, 43, 0, 440000, 300000000, 1),
        (1, T(t(2)), 1, 43, 0, 500000, 0, 0),
        (1, T(t(6)), 1, 44, 0, 440000, 320000000, 2),
        (1, T(t(6)), 1, 44, 0, 480000, 250000000, 2),
        (1, T(t(6)), 1, 44, 1, 520000, 150000000, 2),
        (1, T(t(6)), 1, 44, 1, 550000, 100000000, 2),
        (1, T(t(8)), 2, 1, 0, 400000, 10000000, 2),
        (1, T(t(8)), 2, 1, 1, 600000, 10000000, 2),
    ]


async def test_trade_on_other_token_writes_only_events_row(db: Path) -> None:
    s = await open_store(db)
    try:
        await s.append(make_band_snapshot(ts=t(1)))
        before = {
            tb: rows(db, f"SELECT * FROM {tb}")
            for tb in ("book_event", "book_level", "book_token", "book_run", "book_epoch")
        }
        await s.append(make_trade(7, ts=t(3), token_id="tokB", price="0.50", size="100"))
        after = {tb: rows(db, f"SELECT * FROM {tb}") for tb in before}
    finally:
        await s.close()
    assert after == before  # a trade neither mirrors nor adds a token_no
    assert rows(db, "SELECT count(*) FROM events WHERE type = 'trade.observed'") == [(1,)]


async def test_run_restart_with_same_ts_and_local_seq_does_not_conflict(db: Path) -> None:
    s = await open_store(db)
    try:
        out = await s.append_many(
            [
                make_band_snapshot(ts=t(5), local_seq=1, run_id=R1),
                make_band_snapshot(ts=t(5), local_seq=1, run_id=R2),
            ]
        )
        assert out == [0, 0]
        assert s.book_duplicates == 0
    finally:
        await s.close()
    assert rows(db, "SELECT token_no, run_no, local_seq FROM book_event ORDER BY run_no") == [
        (1, 1, 1),
        (1, 2, 1),
    ]


async def test_same_ts_and_local_seq_on_two_tokens_do_not_conflict(db: Path) -> None:
    s = await open_store(db)
    try:
        await s.append_many(
            [
                make_band_delta(ts=t(5), local_seq=3, token_id="tokA"),
                make_band_delta(ts=t(5), local_seq=3, token_id="tokB"),
            ]
        )
        assert s.book_duplicates == 0
    finally:
        await s.close()
    assert rows(db, "SELECT token_no, run_no FROM book_event ORDER BY token_no") == [
        (1, 1),
        (2, 1),
    ]
    assert rows(db, "SELECT token_no, token_id FROM book_token ORDER BY token_no") == [
        (1, "tokA"),
        (2, "tokB"),
    ]


async def test_exact_micros_and_sentinels(db: Path) -> None:
    ts = t(1) + timedelta(microseconds=123456)
    delta = make_band_delta(
        ts=ts,
        local_seq=2,
        changes=(("BUY", "0.0001", "0.000001"), ("SELL", "0.9999", "1234567.123456")),
        best_bid="0",
        best_ask="1",
        exchange_timestamp_ms=0,
    )
    nones = make_band_delta(
        ts=t(2),
        local_seq=3,
        changes=(("BUY", "0.4800", "1.50"),),
        best_bid=None,
        best_ask=None,
        exchange_timestamp_ms=None,
        exchange_epoch=None,
        exchange_seq=None,
    )
    s = await open_store(db)
    try:
        await s.append_many([delta, nones])
    finally:
        await s.close()
    assert rows(db, "SELECT ts_us, exch_ms, best_bid, best_ask FROM book_event ORDER BY ts_us") == [
        (us(ts), 0, 0, 1000000),
        (us(t(2)), None, None, None),
    ]
    assert us(ts) % 1_000_000 == 123456
    assert rows(db, "SELECT side, price, size FROM book_level ORDER BY ts_us, side") == [
        (0, 100, 1),
        (1, 999900, 1234567123456),
        (0, 480000, 1500000),
    ]
    assert rows(db, "SELECT epoch_no, exch_seq FROM book_event WHERE ts_us = ?", us(t(2))) == [
        (None, None)
    ]


async def test_snapshot_with_empty_sides_stores_event_without_levels(db: Path) -> None:
    s = await open_store(db)
    try:
        await s.append(make_band_snapshot(ts=t(1), bids=(), asks=(("0.52", "5"),)))
        await s.append(make_band_snapshot(ts=t(2), local_seq=2, bids=(), asks=()))
    finally:
        await s.close()
    assert rows(db, "SELECT local_seq, band_width FROM book_event ORDER BY ts_us") == [
        (1, 50000),
        (2, 50000),
    ]
    assert rows(db, "SELECT local_seq, side, price FROM book_level") == [(1, 1, 520000)]


async def test_sequenced_snapshot_keeps_epoch_and_seq(db: Path) -> None:
    s = await open_store(db)
    try:
        await s.append(make_band_snapshot(ts=t(1), exchange_epoch="Q", exchange_seq=77))
    finally:
        await s.close()
    assert rows(db, "SELECT is_snapshot, epoch_no, exch_seq FROM book_event") == [(1, 1, 77)]
    assert rows(db, "SELECT epoch FROM book_epoch WHERE epoch_no = 1") == [("Q",)]


# --- criterion 5: duplicates -----------------------------------------------------------


async def test_duplicate_band_event_adds_nothing_and_counts(db: Path) -> None:
    s = await open_store(db)
    try:
        d = make_band_delta(ts=t(1), local_seq=2, changes=(("BUY", "0.48", "250"),))
        assert await s.append(d) == 0
        before = {tb: rows(db, f"SELECT * FROM {tb}") for tb in ("book_event", "book_level")}
        assert s.book_duplicates == 0
        assert await s.append(d) == 0
        assert s.book_duplicates == 1
        # Same key, different content: still a no-op, never a content conflict.
        other = make_band_delta(
            ts=t(1), local_seq=2, changes=(("BUY", "0.40", "9"), ("SELL", "0.53", "1"))
        )
        assert await s.append(other) == 0
        assert s.book_duplicates == 2
        assert s.duplicate_conflicts == 0
        after = {tb: rows(db, f"SELECT * FROM {tb}") for tb in before}
        assert after == before
        # Snapshots count too, and duplicates inside one batch.
        snap = make_band_snapshot(ts=t(2), local_seq=3)
        assert await s.append_many([snap, snap]) == [0, 0]
        assert s.book_duplicates == 3
        assert rows(db, "SELECT count(*) FROM book_event") == [(2,)]
    finally:
        await s.close()


async def test_book_duplicates_counts_per_instance_and_survives_reopen_as_noop(db: Path) -> None:
    d = make_band_delta(ts=t(1), local_seq=2)
    s = await open_store(db)
    await s.append(d)
    await s.close()
    s2 = await open_store(db)
    try:
        assert s2.book_duplicates == 0
        assert await s2.append(d) == 0
        assert s2.book_duplicates == 1
        assert rows(db, "SELECT count(*) FROM book_event") == [(1,)]
    finally:
        await s2.close()


# --- criterion 6: cached appends run no SELECT, one transaction -------------------------


async def test_1000_cached_deltas_run_no_select_and_one_transaction(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cons = capture_connections(monkeypatch)
    s = await open_store(db)
    try:
        await s.append(make_band_snapshot(ts=t(1), local_seq=1))  # warms token, run, epoch
        con = cons[-1]  # the one long-lived working connection (a refusal probe is closed)
        statements: list[str] = []
        con.set_trace_callback(statements.append)
        batch = [
            make_band_delta(
                ts=t(2) + timedelta(milliseconds=n),
                local_seq=n + 1,
                exchange_seq=1000 + n,
                changes=(("BUY", "0.48", str(n + 1)),),
            )
            for n in range(1000)
        ]
        assert await s.append_many(batch) == [0] * 1000
        con.set_trace_callback(None)
    finally:
        await s.close()
    kinds = [st.lstrip().split(None, 1)[0].upper() for st in statements if st.strip()]
    assert "SELECT" not in kinds, [st for st in statements if st.lstrip().upper().startswith("SEL")]
    assert kinds.count("BEGIN") == 1
    assert kinds.count("COMMIT") == 1
    assert "ROLLBACK" not in kinds
    assert rows(db, "SELECT count(*) FROM book_event") == [(1001,)]


# --- criterion 7: lookups survive a reopen ------------------------------------------------


async def test_lookup_ids_survive_reopen_and_are_never_reassigned(db: Path) -> None:
    s = await open_store(db)
    await s.append_many(
        [
            make_band_delta(ts=t(1), token_id="tokA", run_id=R1, exchange_epoch="P"),
            make_band_delta(ts=t(2), token_id="tokB", run_id=R1, local_seq=2, exchange_epoch="P"),
        ]
    )
    await s.close()

    s2 = await open_store(db)
    try:
        await s2.append_many(
            [
                # Known token, run and epoch keep their numbers.
                make_band_delta(ts=t(3), token_id="tokB", run_id=R1, local_seq=3),
                make_band_delta(ts=t(4), token_id="tokA", run_id=R1, local_seq=4),
                # New token, run and epoch get the next numbers.
                make_band_delta(
                    ts=t(5), token_id="tokC", run_id=R2, local_seq=1, exchange_epoch="Q"
                ),
            ]
        )
    finally:
        await s2.close()
    assert rows(db, "SELECT token_no, token_id FROM book_token ORDER BY token_no") == [
        (1, "tokA"),
        (2, "tokB"),
        (3, "tokC"),
    ]
    assert rows(db, "SELECT run_no, run_id FROM book_run ORDER BY run_no") == [
        (1, str(R1)),
        (2, str(R2)),
    ]
    assert rows(db, "SELECT epoch_no, epoch FROM book_epoch ORDER BY epoch_no") == [
        (1, "P"),
        (2, "Q"),
    ]
    assert rows(db, "SELECT token_no, run_no, epoch_no FROM book_event ORDER BY ts_us") == [
        (1, 1, 1),
        (2, 1, 1),
        (2, 1, 1),
        (1, 1, 1),
        (3, 2, 2),
    ]


async def test_token_numbers_follow_first_sight_order_within_a_batch(db: Path) -> None:
    s = await open_store(db)
    try:
        await s.append_many(
            [
                make_band_delta(ts=t(1), token_id="tokZ"),
                make_band_delta(ts=t(2), token_id="tokA"),
                make_band_delta(ts=t(3), token_id="tokZ", local_seq=3),
            ]
        )
    finally:
        await s.close()
    assert rows(db, "SELECT token_no, token_id FROM book_token ORDER BY token_no") == [
        (1, "tokZ"),
        (2, "tokA"),
    ]


async def test_condition_id_recorded_once_per_token(db: Path) -> None:
    s = await open_store(db)
    try:
        await s.append_many([make_band_delta(ts=t(1)), make_band_delta(ts=t(2), local_seq=3)])
    finally:
        await s.close()
    assert rows(db, "SELECT token_id, condition_id FROM book_token") == [("tokA", "0xcond1")]


# --- criterion 9: triggers ------------------------------------------------------------------


async def seeded(db: Path) -> None:
    s = await open_store(db)
    await s.append_many([make_trade(1), *worked_example_events()[:2]])
    await s.close()


@pytest.mark.parametrize("table", ["book_event", "book_level"])
async def test_update_blocked_on_book_tables(db: Path, table: str) -> None:
    await seeded(db)
    before = rows(db, f"SELECT * FROM {table}")
    con = sqlite3.connect(db)
    try:
        col = "local_seq"
        with pytest.raises(sqlite3.DatabaseError):
            con.execute(f"UPDATE {table} SET {col} = {col} + 1")
    finally:
        con.close()
    assert rows(db, f"SELECT * FROM {table}") == before


@pytest.mark.parametrize(
    ("table", "col"),
    [("book_token", "token_id"), ("book_run", "run_id"), ("book_epoch", "epoch")],
)
async def test_update_and_delete_blocked_on_lookups(db: Path, table: str, col: str) -> None:
    await seeded(db)
    before = rows(db, f"SELECT * FROM {table}")
    assert before
    con = sqlite3.connect(db)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            con.execute(f"DELETE FROM {table}")
        with pytest.raises(sqlite3.DatabaseError):
            con.execute(f"UPDATE {table} SET {col} = 'x'")
    finally:
        con.close()
    assert rows(db, f"SELECT * FROM {table}") == before


async def test_delete_allowed_on_book_event_and_level_for_retention(db: Path) -> None:
    await seeded(db)
    con = sqlite3.connect(db)
    try:
        con.execute("DELETE FROM book_level")
        con.execute("DELETE FROM book_event")
        con.commit()
    finally:
        con.close()
    assert rows(db, "SELECT count(*) FROM book_event") == [(0,)]


async def test_events_table_still_append_only(db: Path) -> None:
    await seeded(db)
    con = sqlite3.connect(db)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            con.execute("UPDATE events SET type = 'x'")
        with pytest.raises(sqlite3.DatabaseError):
            con.execute("DELETE FROM events")
    finally:
        con.close()


# --- ADR 0002 (Appendix A, committed in T1) --------------------------------------------------


def test_adr_0002_exists_with_the_decision() -> None:
    adr = Path(__file__).parents[2] / "docs" / "adr" / "0002-compact-book-storage.md"
    assert adr.is_file()
    text = adr.read_text()
    assert text.startswith("# ADR 0002")
    for needle in (
        "Compact band storage",
        "store format 2 only",
        "ADR 0001",
        "store-format-1",
        "book_token",
        "book_event",
        "book_level",
        "WITHOUT ROWID",
        "local_seq",
        "Revisit when",
    ):
        assert needle in text, needle
