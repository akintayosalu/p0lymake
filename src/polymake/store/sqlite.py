"""SQLite ``EventStore``, store format 2 (plan phase1-foundation S14, S15; ADR 0001;
plan phase1-book-storage section 3, BS1, BS10, T1; ADR 0002).

All database work runs on one dedicated thread: a single-worker executor that owns the
only connection (O2). The database is in WAL mode with ``synchronous=NORMAL`` and a
64 MiB page cache (BS10), and every write batch is one transaction.

Band events (``book.band_snapshot``, ``book.band_delta``) go to the ``book_event`` and
``book_level`` tables (integer micros, WITHOUT ROWID, no secondary indexes), with token,
run and exchange epoch replaced by numbers from the ``book_token``, ``book_run`` and
``book_epoch`` lookup tables. Every other event is canonical JSON in ``events``.
Triggers make ``events`` and the lookups append-only and block UPDATE on the book
tables (retention may DELETE book rows).

Retention (``delete_book_before``, plan T3) deletes old ``book_event`` rows and their
``book_level`` rows in bounded steps, one short transaction per step, each submitted to
the worker separately so appends interleave. Steps walk each token's primary key from
its oldest row (no extra index). Freed pages go to the freelist and are reused by later
writes; the file is never vacuumed.

The store opens format 2 only. An existing non-empty file is first checked through a
short-lived read-only (``mode=ro``) connection; any other format is refused with
``StoreFormatError`` before a read-write connection exists, so a refusal never modifies
the main database file (a read-only connection cannot write it or checkpoint a WAL).
Empty ``-wal``/``-shm`` side files may appear next to a WAL-mode file.

``open_read_only`` (plan phase2-wallets risk R4) reads an existing format-2 store, for
example a live recording store, through a ``mode=ro`` connection only: no journal mode
pragma, no schema setup, no write transaction, so it never writes the main file and
never checkpoints or deletes a ``-wal`` (SQLite refuses to checkpoint from a read-only
connection, ``SQLITE_READONLY``). Writes and retention raise ``RuntimeError`` before any
SQL. It takes no write lock, with one exception: when it is the first connection to a
crash image (a ``-wal`` with no valid ``-shm``), SQLite rebuilds the WAL index and
briefly holds the WAL write lock; a writer starting at that instant waits (busy
timeout), it does not fail. SQLite side files: opening a cleanly closed WAL-mode file
(no ``-wal``) creates an empty ``-wal`` and a ``-shm``, and a missing ``-shm`` next to a
``-wal`` (a crash image) is created; since the read-only connection cannot checkpoint,
it does not remove either on close, so they stay. A later read-write open and close
removes them. This needs write access to the directory unless both side files already
exist; otherwise the open raises ``sqlite3.OperationalError`` naming that cause.

``sqlite3.connect`` and ``dump_event`` are looked up as module attributes at call time
so tests can wrap them.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypeVar, cast
from uuid import UUID

from polymake.contracts.clock import Clock
from polymake.contracts.store import StoredEvent, StoreFormatError, WrittenStats
from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK, BandDelta, BandEvent, BandSnapshot
from polymake.events.registry import AnyEvent, dump_event, parse_event
from polymake.store._book import (
    StoredBandEvent,
    StoredLevel,
    band_event_from_rows,
    book_event_row,
    book_level_rows,
    record_size,
    reject_band_types,
)
from polymake.store._common import (
    I64_MIN,
    check_batch_size,
    check_max_rows_per_step,
    check_registered,
    from_us,
    log_conflict,
    logger,
    retention_cutoff_us,
    to_us,
    type_names,
    utc_aware,
    utc_bound,
)

__all__ = ["STORE_FORMAT_VERSION", "SqliteEventStore", "WrittenStats"]

STORE_FORMAT_VERSION = "2"
"""The only store format this code opens (RA2). Format 1: tag ``store-format-1``."""

_CACHE_SIZE_KIB = 65536
"""Page cache per connection, 64 MiB (BS10); ``PRAGMA cache_size`` takes ``-KiB``."""

_T = TypeVar("_T")

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS events (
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
    )
    """,
    "CREATE INDEX IF NOT EXISTS events_ts_seq ON events (ts_us, seq)",
    "CREATE INDEX IF NOT EXISTS events_type_ts_seq ON events (type, ts_us, seq)",
    """
    CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
    """,
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    # --- band book tables (plan section 3) ---
    """
    CREATE TABLE IF NOT EXISTS book_token (
        token_no INTEGER PRIMARY KEY,
        token_id TEXT NOT NULL UNIQUE,
        condition_id TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS book_run (
        run_no INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL UNIQUE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS book_epoch (
        epoch_no INTEGER PRIMARY KEY,
        epoch TEXT NOT NULL UNIQUE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS book_event (
        token_no INTEGER NOT NULL,
        ts_us INTEGER NOT NULL,
        run_no INTEGER NOT NULL,
        local_seq INTEGER NOT NULL,
        is_snapshot INTEGER NOT NULL,
        exch_ms INTEGER NULL,
        epoch_no INTEGER NULL,
        exch_seq INTEGER NULL,
        best_bid INTEGER NULL,
        best_ask INTEGER NULL,
        band_width INTEGER NULL,
        PRIMARY KEY (token_no, ts_us, run_no, local_seq)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS book_level (
        token_no INTEGER NOT NULL,
        ts_us INTEGER NOT NULL,
        run_no INTEGER NOT NULL,
        local_seq INTEGER NOT NULL,
        side INTEGER NOT NULL,
        price INTEGER NOT NULL,
        size INTEGER NOT NULL,
        kind INTEGER NOT NULL,
        PRIMARY KEY (token_no, ts_us, run_no, local_seq, side, price)
    ) WITHOUT ROWID
    """,
    *(
        f"""
        CREATE TRIGGER IF NOT EXISTS {table}_no_{op.lower()} BEFORE {op} ON {table}
        BEGIN SELECT RAISE(ABORT, '{message}'); END
        """
        for table, op, message in (
            ("book_event", "UPDATE", "book_event rows are never updated"),
            ("book_level", "UPDATE", "book_level rows are never updated"),
            ("book_token", "UPDATE", "book_token is append-only"),
            ("book_token", "DELETE", "book_token is append-only"),
            ("book_run", "UPDATE", "book_run is append-only"),
            ("book_run", "DELETE", "book_run is append-only"),
            ("book_epoch", "UPDATE", "book_epoch is append-only"),
            ("book_epoch", "DELETE", "book_epoch is append-only"),
        )
    ),
)

_INSERT_BOOK_EVENT = (
    "INSERT OR IGNORE INTO book_event (token_no, ts_us, run_no, local_seq, is_snapshot,"
    " exch_ms, epoch_no, exch_seq, best_bid, best_ask, band_width)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_INSERT_BOOK_LEVEL = (
    "INSERT INTO book_level (token_no, ts_us, run_no, local_seq, side, price, size, kind)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)


def _format_hint(path: Path) -> str:
    # Plain ``sqlite3 -readonly <path>`` fails on a cleanly closed WAL file (no -wal/-shm).
    return (
        f'read it with sqlite3 -readonly "file:{path}?immutable=1" (plain SQL) or check out'
        " git tag store-format-1; see docs/runbook-phase1.md section 9"
    )


def _format_error(path: Path, found: str | None) -> StoreFormatError:
    what = "no store format" if found is None else f"store format {found!r}"
    return StoreFormatError(
        f"{path} has {what}; this version opens store format {STORE_FORMAT_VERSION!r}"
        f" only and did not modify the file: {_format_hint(path)}"
    )


def _found_format(con: sqlite3.Connection) -> tuple[bool, str | None]:
    """(whether the database has any table, its ``store_format_version`` or ``None``)."""
    tables = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "meta" not in tables:
        return bool(tables), None
    row = con.execute("SELECT value FROM meta WHERE key = ?", ("store_format_version",)).fetchone()
    return True, None if row is None else str(row[0])


def _check_existing_format(path: Path) -> None:
    """Raise ``StoreFormatError`` unless ``path`` is missing, empty, or in store format 2.

    Uses a short-lived read-only (``mode=ro``) connection, closed before returning, so
    the main database file is never modified by a refusal: a read-only connection
    cannot write it or checkpoint a WAL. Empty ``-wal``/``-shm`` side files may appear
    next to a WAL-mode file.
    """
    if not path.exists() or path.stat().st_size == 0:
        return  # a new or empty file becomes format 2
    probe = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        has_tables, found = _found_format(probe)
    finally:
        probe.close()
    if has_tables and found != STORE_FORMAT_VERSION:
        raise _format_error(path, found)


_INSERT = (
    "INSERT INTO events (event_id, type, ts_us, recorded_at_us, source, schema_version,"
    " correlation_id, causation_id, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_Row = tuple[int, int, str, int]
"""(seq, recorded_at_us, body, ts_us) as fetched for replay."""

_I64_MAX = 2**63 - 1

_PAGE_COLUMNS = "seq, recorded_at_us, body, ts_us"

# ``+seq`` stops the planner from choosing a rowid range over the (ts_us, seq) or
# (type, ts_us, seq) index, so rows come out of the index already in replay order.
# The row-value comparison is the keyset cursor: strictly after the last row yielded.
# It also carries the start bound: the first page seeds the cursor with
# ``(start_us, 0)``, and because every seq is >= 1, ``(ts_us, seq) > (start_us, 0)`` is
# exactly ``ts_us >= start_us``. A separate ``ts_us >= ?`` term would be redundant.
_PAGE_FILTER = "+seq <= ? AND +seq > ? AND ts_us < ? AND (ts_us, seq) > (?, ?)"


def _page_sql(types_count: int) -> str:
    """The replay page query, with ``?`` placeholders (see ``_page_params``).

    ``types_count == 0`` means no type filter and reads the (ts_us, seq) index. With
    one or more types, each type gets its own ``type = ?`` arm reading the
    (type, ts_us, seq) index in order, and the arms are combined with ``UNION ALL``,
    which SQLite runs as an ordered merge, so no temporary sort b-tree is needed.

    Parameters, in order: for each arm, ``[type,] hwm, after_seq, end_us, cursor_ts_us,
    cursor_seq``; then ``limit``. The start bound travels in the cursor.
    """
    if types_count < 0:
        raise ValueError(f"types_count must be >= 0, got {types_count}")
    if types_count == 0:
        arms = [f"SELECT {_PAGE_COLUMNS} FROM events WHERE {_PAGE_FILTER}"]
    else:
        arm = f"SELECT {_PAGE_COLUMNS} FROM events WHERE type = ? AND {_PAGE_FILTER}"
        arms = [arm] * types_count
    return " UNION ALL ".join(arms) + " ORDER BY ts_us, seq LIMIT ?"


def _page_params(
    *,
    hwm: int,
    after_seq: int,
    start_us: int | None,
    end_us: int | None,
    names: Sequence[str] | None,
    cursor: tuple[int, int] | None,
    limit: int,
) -> list[Any]:
    """Bind values for ``_page_sql``; open bounds become int64 sentinels.

    With no cursor yet (the first page), the cursor is seeded with ``(start_us, 0)``,
    which, since seq >= 1, selects exactly the rows with ``ts_us >= start_us``.
    """
    cursor_ts, cursor_seq = (
        cursor if cursor is not None else (I64_MIN if start_us is None else start_us, 0)
    )
    filter_params: list[Any] = [
        hwm,
        after_seq,
        _I64_MAX if end_us is None else end_us,
        cursor_ts,
        cursor_seq,
    ]
    params: list[Any] = []
    if names is None:
        params.extend(filter_params)
    else:
        for name in names:
            params.append(name)
            params.extend(filter_params)
    params.append(limit)
    return params


# ``read_book`` (plan section 3, "keyset reads per token_no on (ts_us, run_no,
# local_seq)"). Both queries walk the primary key of their WITHOUT ROWID table in
# order (``token_no`` equality, then a row-value range), so no index or sort is needed.
# The cursor is strictly after the last row yielded; the first page seeds it with
# ``(start_us, 0, 0)``, and because every run_no and local_seq is >= 1 that is exactly
# ``ts_us >= start_us``. The run and epoch lookups are joined on their primary keys.
_BOOK_PAGE = (
    "SELECT e.ts_us, e.run_no, e.local_seq, e.is_snapshot, e.exch_ms, p.epoch, e.exch_seq,"
    " e.best_bid, e.best_ask, e.band_width, r.run_id"
    " FROM book_event AS e"
    " JOIN book_run AS r ON r.run_no = e.run_no"
    " LEFT JOIN book_epoch AS p ON p.epoch_no = e.epoch_no"
    " WHERE e.token_no = ? AND (e.ts_us, e.run_no, e.local_seq) > (?, ?, ?) AND e.ts_us < ?"
    " ORDER BY e.ts_us, e.run_no, e.local_seq LIMIT ?"
)
# The levels of one page: the closed key range from its first to its last event.
_BOOK_PAGE_LEVELS = (
    "SELECT ts_us, run_no, local_seq, side, price, size, kind FROM book_level"
    " WHERE token_no = ? AND (ts_us, run_no, local_seq) >= (?, ?, ?)"
    " AND (ts_us, run_no, local_seq) <= (?, ?, ?)"
    " ORDER BY ts_us, run_no, local_seq, side, price"
)

_BookCursor = tuple[int, int, int]
"""(ts_us, run_no, local_seq) of the last band event yielded."""

# ``read_book_from_snapshot``: walks the primary key backwards from ``at`` and stops at the
# first snapshot, so it reads only the ``book_event`` rows newer than that snapshot (no
# levels, no index; busy tokens get a snapshot about every 10 min).
_NEWEST_SNAPSHOT = (
    "SELECT ts_us FROM book_event"
    " WHERE token_no = ? AND ts_us >= ? AND ts_us < ? AND is_snapshot = 1"
    " ORDER BY ts_us DESC LIMIT 1"
)

# Retention (plan T3). Each token's old rows are a prefix of its primary key range, so a
# step deletes from the front: ``_BOOK_NTH_OLD`` finds the last key of the step (the
# ``limit``-th old row), and both tables are deleted up to that key, or below the cutoff
# when the token has no more than ``limit`` old rows. All of it is primary-key ranges.
# ``_NEXT_BOOK_TOKEN`` seeks ``book_event``'s primary key, so fully purged tokens are
# skipped; it returns the token's oldest row, so a token with no old rows costs nothing more.
_NEXT_BOOK_TOKEN = (
    "SELECT token_no, ts_us FROM book_event WHERE token_no >= ? ORDER BY token_no, ts_us LIMIT 1"
)
_BOOK_NTH_OLD = (
    "SELECT ts_us, run_no, local_seq FROM book_event WHERE token_no = ? AND ts_us < ?"
    " ORDER BY ts_us, run_no, local_seq LIMIT 1 OFFSET ?"
)
# ``newest_book_at``: one primary-key seek of ``book_event`` per stored token (the
# ``max`` of a ``token_no`` prefix), never a scan; purged tokens add a seek that finds none.
_NEWEST_BOOK = (
    "SELECT max((SELECT max(e.ts_us) FROM book_event AS e WHERE e.token_no = t.token_no))"
    " FROM book_token AS t"
)
_DELETE_BOOK_BEFORE = tuple(
    f"DELETE FROM {table} WHERE token_no = ? AND ts_us < ?"
    for table in ("book_level", "book_event")
)
_DELETE_BOOK_THROUGH = tuple(
    f"DELETE FROM {table} WHERE token_no = ? AND (ts_us, run_no, local_seq) <= (?, ?, ?)"
    for table in ("book_level", "book_event")
)


@dataclass(frozen=True)
class _BookRow:
    """One ``book_event`` row read for ``read_book``, with its levels and run id."""

    event: StoredBandEvent
    run_id: str
    levels: list[StoredLevel]


@dataclass(frozen=True)
class _Inserted:
    """One event actually written: its type and what it added (for ``WrittenStats``)."""

    type: str
    body_chars: int
    record_bytes: int
    level_rows: int


@dataclass(frozen=True)
class _WriteResult:
    seqs: list[int]
    conflicts: list[tuple[UUID, int]]
    inserted: list[_Inserted]
    book_duplicates: int


def _uuid_text(value: UUID | None) -> str | None:
    return None if value is None else str(value)


class _Lookup:
    """Cache of one lookup table (text key to DB-assigned number).

    Numbers learned inside a write transaction stay pending until it commits, so a
    rolled-back batch never leaves a number in the cache. A miss inserts the key with
    ``INSERT OR IGNORE`` and reads the number back only if the row already existed
    (after a reopen, or written by another connection). Hits run no SQL.
    """

    def __init__(self, table: str, number_col: str, key_col: str, *extra_cols: str) -> None:
        cols = (key_col, *extra_cols)
        marks = ", ".join("?" for _ in cols)
        self._insert = f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) VALUES ({marks})"
        self._select = f"SELECT {number_col} FROM {table} WHERE {key_col} = ?"
        self._known: dict[str, int] = {}
        self._pending: dict[str, int] = {}

    def number(self, con: sqlite3.Connection, key: str, *extra: str) -> int:
        found = self._known.get(key)
        if found is None:
            found = self._pending.get(key)
        if found is not None:
            return found
        cursor = con.execute(self._insert, (key, *extra))
        number = cursor.lastrowid if cursor.rowcount == 1 else None
        if number is None:
            row = con.execute(self._select, (key,)).fetchone()
            if row is None:
                raise RuntimeError(f"lookup row for {key!r} is missing after insert")
            number = int(row[0])
        self._pending[key] = number
        return number

    def commit(self) -> None:
        self._known.update(self._pending)
        self._pending.clear()

    def rollback(self) -> None:
        self._pending.clear()


def _side_file_error(path: Path, exc: sqlite3.OperationalError) -> sqlite3.OperationalError:
    """A clearer error when a ``mode=ro`` open fails because SQLite cannot create side files."""
    if "readonly database" not in str(exc):
        return exc
    missing = [s for s in ("-wal", "-shm") if not Path(f"{path}{s}").exists()]
    if not missing:
        return exc
    return sqlite3.OperationalError(
        f"cannot open {path} read-only: SQLite must create {' and '.join(missing)} next to"
        f" it and the directory is not writable ({exc})"
    )


class _Db:
    """Connection-owning logic. Every method runs on the store's dedicated thread."""

    def __init__(self, path: Path, clock: Clock, *, read_only: bool = False) -> None:
        self._path = path
        self.read_only = read_only
        self._clock = clock
        self._con: sqlite3.Connection | None = None
        self._tokens = _Lookup("book_token", "token_no", "token_id", "condition_id")
        self._runs = _Lookup("book_run", "run_no", "run_id")
        self._epochs = _Lookup("book_epoch", "epoch_no", "epoch")

    @property
    def con(self) -> sqlite3.Connection:
        if self._con is None:
            raise RuntimeError("SQLite connection is not open")
        return self._con

    def open(self) -> None:
        # Refuse a foreign format before any read-write connection exists.
        _check_existing_format(self._path)
        con = sqlite3.connect(self._path, isolation_level=None)
        self._con = con
        try:
            mode = con.execute("PRAGMA journal_mode=WAL").fetchone()
            if mode is None or str(mode[0]).lower() != "wal":
                raise StoreFormatError(f"could not enable WAL mode on {self._path}")
            con.execute("PRAGMA synchronous=NORMAL")
            con.execute(f"PRAGMA cache_size=-{_CACHE_SIZE_KIB}")
            con.execute("BEGIN IMMEDIATE")
            try:
                for statement in _SCHEMA:
                    con.execute(statement)
                con.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                    ("store_format_version", STORE_FORMAT_VERSION),
                )
                # Backstop for a file created by another connection since the probe.
                _, version = _found_format(con)
                if version != STORE_FORMAT_VERSION:
                    raise _format_error(self._path, version)
                con.execute("COMMIT")
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
        except BaseException:
            self.close()
            raise

    def open_read_only(self) -> None:
        """Open a ``mode=ro`` connection to an existing format-2 store; writes nothing."""
        if not self._path.is_file():
            raise FileNotFoundError(f"no store file at {self._path}")
        uri = f"{self._path.resolve().as_uri()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, isolation_level=None)
        self._con = con
        try:
            try:
                con.execute(f"PRAGMA cache_size=-{_CACHE_SIZE_KIB}")  # connection-local
                _, found = _found_format(con)
            except sqlite3.OperationalError as exc:
                raise _side_file_error(self._path, exc) from exc
            if found != STORE_FORMAT_VERSION:
                raise _format_error(self._path, found)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._con is not None:
            con, self._con = self._con, None
            con.close()

    def last_seq(self) -> int:
        row = self.con.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return 0 if row is None else int(row[0])

    def append_many(self, events: Sequence[EventBase]) -> _WriteResult:
        con = self.con
        seqs: list[int] = []
        conflicts: list[tuple[UUID, int]] = []
        inserted: list[_Inserted] = []
        book_duplicates = 0
        lookups = (self._tokens, self._runs, self._epochs)
        con.execute("BEGIN IMMEDIATE")
        try:
            for event in events:
                if isinstance(event, BandSnapshot | BandDelta):
                    written = self._append_band(con, event)
                    if written is None:
                        book_duplicates += 1
                    else:
                        inserted.append(written)
                    seqs.append(0)
                    continue
                body = dump_event(event)
                existing = con.execute(
                    "SELECT seq, body FROM events WHERE event_id = ?", (str(event.event_id),)
                ).fetchone()
                if existing is not None:
                    seq = int(existing[0])
                    if str(existing[1]) != body:
                        conflicts.append((event.event_id, seq))
                    seqs.append(seq)
                    continue
                row = (
                    str(event.event_id),
                    event.type,
                    to_us(event.ts),
                    to_us(self._clock.now()),
                    str(event.source),
                    event.schema_version,
                    _uuid_text(event.correlation_id),
                    _uuid_text(event.causation_id),
                    body,
                )
                cursor = con.execute(_INSERT, row)
                seq = cursor.lastrowid
                if seq is None:
                    raise RuntimeError("SQLite returned no rowid for an insert")
                seqs.append(seq)
                # ``seq`` is the rowid alias: the record stores it as NULL.
                inserted.append(_Inserted(event.type, len(body), record_size((None, *row)), 0))
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            for lookup in lookups:
                lookup.rollback()
            raise
        for lookup in lookups:
            lookup.commit()
        return _WriteResult(
            seqs=seqs, conflicts=conflicts, inserted=inserted, book_duplicates=book_duplicates
        )

    def _append_band(self, con: sqlite3.Connection, event: BandEvent) -> _Inserted | None:
        """Write one band event to the book tables; ``None`` if its key is already stored.

        A duplicate key is never content-compared (plan section 3, ``INSERT OR IGNORE``).
        A duplicate carrying an unseen exchange epoch still records that epoch in
        ``book_epoch`` (harmless; avoiding it would need a per-event SELECT, which T1
        criterion 6 forbids).
        """
        p = event.payload
        token_no = self._tokens.number(con, p.token_id, p.condition_id)
        run_no = self._runs.number(con, str(p.run_id))
        epoch_no = None if p.exchange_epoch is None else self._epochs.number(con, p.exchange_epoch)
        row = book_event_row(event, token_no=token_no, run_no=run_no, epoch_no=epoch_no)
        if con.execute(_INSERT_BOOK_EVENT, row).rowcount != 1:
            return None
        levels = book_level_rows(p, row[:4])
        if levels:
            con.executemany(_INSERT_BOOK_LEVEL, levels)
        size = record_size(row) + sum(record_size(level) for level in levels)
        return _Inserted(event.type, 0, size, len(levels))

    def delete_book_step(
        self, *, cutoff_us: int, token_from: int, limit: int
    ) -> tuple[int, int | None]:
        """One retention step: delete up to ``limit`` old ``book_event`` rows in one transaction.

        Walks the tokens with ``token_no >= token_from`` that still have band events, in
        order. Returns the number of ``book_event`` rows deleted and the ``token_from`` for
        the next step, or ``None`` once every token is done. Level rows go in the same
        transaction as their events.
        """
        con = self.con
        deleted = 0
        next_from: int | None = token_from
        con.execute("BEGIN IMMEDIATE")
        try:
            while deleted < limit:
                row = con.execute(_NEXT_BOOK_TOKEN, (next_from,)).fetchone()
                if row is None:
                    next_from = None
                    break
                token_no = int(row[0])
                if int(row[1]) >= cutoff_us:  # its oldest row is new: nothing to delete
                    next_from = token_no + 1
                    continue
                budget = limit - deleted
                n = self._delete_token_rows(con, token_no, cutoff_us, budget)
                deleted += n
                # Fewer than the budget means the token has no old rows left.
                next_from = token_no + 1 if n < budget else token_no
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        return deleted, next_from

    @staticmethod
    def _delete_token_rows(
        con: sqlite3.Connection, token_no: int, cutoff_us: int, limit: int
    ) -> int:
        """Delete up to ``limit`` of ``token_no``'s oldest rows with ``ts_us < cutoff_us``."""
        last = con.execute(_BOOK_NTH_OLD, (token_no, cutoff_us, limit - 1)).fetchone()
        if last is None:  # no more than ``limit`` old rows: take them all
            statements, params = _DELETE_BOOK_BEFORE, (token_no, cutoff_us)
        else:
            statements, params = _DELETE_BOOK_THROUGH, (token_no, *last)
        con.execute(statements[0], params)
        return int(con.execute(statements[1], params).rowcount)

    def fetch_page(
        self,
        *,
        hwm: int,
        after_seq: int,
        start_us: int | None,
        end_us: int | None,
        names: Sequence[str] | None,
        cursor: tuple[int, int] | None,
        limit: int,
    ) -> list[_Row]:
        sql = _page_sql(0 if names is None else len(names))
        params = _page_params(
            hwm=hwm,
            after_seq=after_seq,
            start_us=start_us,
            end_us=end_us,
            names=names,
            cursor=cursor,
            limit=limit,
        )
        rows = self.con.execute(sql, params).fetchall()
        return [(int(r[0]), int(r[1]), str(r[2]), int(r[3])) for r in rows]

    def fetch_written(
        self, *, after_seq: int, hwm: int, skip: Sequence[str], limit: int
    ) -> list[_Row]:
        sql = (
            f"SELECT {_PAGE_COLUMNS} FROM events WHERE seq > ? AND seq <= ?"
            f" AND type NOT IN ({', '.join('?' * len(skip))}) ORDER BY seq LIMIT ?"
        )
        rows = self.con.execute(sql, (after_seq, hwm, *skip, limit)).fetchall()
        return [(int(r[0]), int(r[1]), str(r[2]), int(r[3])) for r in rows]

    def fetch_rows(self, seqs: Sequence[int]) -> list[_Row]:
        sql = f"SELECT {_PAGE_COLUMNS} FROM events WHERE seq = ?"
        rows = [self.con.execute(sql, (seq,)).fetchone() for seq in seqs]
        return [(int(r[0]), int(r[1]), str(r[2]), int(r[3])) for r in rows if r is not None]

    def book_token(self, token_id: str) -> tuple[int, str] | None:
        """(``token_no``, ``condition_id``) of a stored token; never inserts."""
        row = self.con.execute(
            "SELECT token_no, condition_id FROM book_token WHERE token_id = ?", (token_id,)
        ).fetchone()
        return None if row is None else (int(row[0]), str(row[1]))

    def newest_book_us(self) -> int | None:
        row = self.con.execute(_NEWEST_BOOK).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def newest_snapshot_us(self, *, token_no: int, start_us: int, end_us: int) -> int | None:
        row = self.con.execute(_NEWEST_SNAPSHOT, (token_no, start_us, end_us)).fetchone()
        return None if row is None else int(row[0])

    def fetch_book_page(
        self, *, token_no: int, cursor: _BookCursor, end_us: int, limit: int
    ) -> list[_BookRow]:
        """Up to ``limit`` band events of ``token_no`` after ``cursor`` and before ``end_us``.

        Both queries run in one read transaction, so the levels match the events.
        """
        con = self.con
        con.execute("BEGIN")
        try:
            heads = con.execute(_BOOK_PAGE, (token_no, *cursor, end_us, limit)).fetchall()
            levels: dict[_BookCursor, list[StoredLevel]] = {}
            if heads:
                first = (int(heads[0][0]), int(heads[0][1]), int(heads[0][2]))
                last = (int(heads[-1][0]), int(heads[-1][1]), int(heads[-1][2]))
                for r in con.execute(_BOOK_PAGE_LEVELS, (token_no, *first, *last)):
                    key = (int(r[0]), int(r[1]), int(r[2]))
                    level = (int(r[3]), int(r[4]), int(r[5]), int(r[6]))
                    levels.setdefault(key, []).append(level)
        finally:
            con.execute("COMMIT")
        page: list[_BookRow] = []
        for r in heads:
            event: StoredBandEvent = (
                int(r[0]),
                int(r[1]),
                int(r[2]),
                int(r[3]),
                _opt_int(r[4]),
                None if r[5] is None else str(r[5]),
                _opt_int(r[6]),
                _opt_int(r[7]),
                _opt_int(r[8]),
                _opt_int(r[9]),
            )
            page.append(_BookRow(event, str(r[10]), levels.get(event[:3], [])))
        return page


def _stored(row: _Row) -> StoredEvent:
    seq, recorded_at_us, body, _ = row
    event = cast("AnyEvent", parse_event(body))
    return StoredEvent(seq=seq, recorded_at=from_us(recorded_at_us), event=event)


def _opt_int(value: object) -> int | None:
    return None if value is None else int(cast("int", value))


class SqliteEventStore:
    """Append-only event store in a single SQLite file. Build with ``await open(...)``.

    Thread safety: the injected ``Clock``'s ``now()`` is called on the store's worker
    thread (once per inserted row, to stamp ``recorded_at``), not on the event loop
    thread. The clock must therefore be safe to call from another thread.
    """

    def __init__(self, db: _Db, executor: ThreadPoolExecutor) -> None:
        self._db = db
        self._executor = executor
        self._conflicts = 0
        self._book_duplicates = 0
        self._written: dict[str, WrittenStats] = {}
        self._closed = False

    @classmethod
    async def open(cls, path: Path | str, *, clock: Clock) -> SqliteEventStore:
        return await cls._open(_Db(Path(path), clock))

    @classmethod
    async def open_read_only(cls, path: Path | str, *, clock: Clock) -> SqliteEventStore:
        """Open an existing format-2 store for reading only (plan phase2-wallets R4).

        ``replay``, ``read_book`` and ``last_seq`` work as usual and see rows a live
        writer has committed, including rows still only in its ``-wal``. ``append``,
        ``append_many`` and ``delete_book_before`` raise ``RuntimeError``. A missing
        file raises ``FileNotFoundError`` and is not created; any other format raises
        ``StoreFormatError``. The main file is never written and no write lock is taken,
        except that the first connection to a crash image (a ``-wal`` with no valid
        ``-shm``) briefly holds the WAL write lock while SQLite rebuilds the WAL index
        (a writer starting then waits on its busy timeout). See the module docstring for
        the ``-wal``/``-shm`` side files SQLite may create.
        """
        return await cls._open(_Db(Path(path), clock, read_only=True))

    @classmethod
    async def _open(cls, db: _Db) -> SqliteEventStore:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="polymake-store")
        opener = db.open_read_only if db.read_only else db.open
        try:
            await asyncio.get_running_loop().run_in_executor(executor, opener)
        except BaseException:
            executor.shutdown(wait=True)
            raise
        return cls(db, executor)

    def _check_writable(self) -> None:
        if self._db.read_only:
            raise RuntimeError("SqliteEventStore was opened read-only; writes are refused")

    async def _run(self, fn: Callable[[], _T]) -> _T:
        if self._closed:
            raise RuntimeError("SqliteEventStore is closed")
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn)

    @property
    def duplicate_conflicts(self) -> int:
        return self._conflicts

    @property
    def book_duplicates(self) -> int:
        """Band events this instance ignored because their book key was already stored."""
        return self._book_duplicates

    @property
    def written_by_type(self) -> Mapping[str, WrittenStats]:
        """Read-only snapshot: rows this instance inserted since ``open``, by event type.

        Duplicates, conflicts and rolled-back batches are not counted (RN6).
        ``record_bytes`` is ``record_size`` of each inserted row (``_book.record_size``):
        the ``events`` row, or the ``book_event`` row plus its ``book_level`` rows.
        """
        return MappingProxyType(dict(self._written))

    async def append(self, event: EventBase) -> int:
        (seq,) = await self.append_many([event])
        return seq

    async def append_many(self, events: Sequence[EventBase]) -> list[int]:
        batch = list(events)
        if self._closed:
            raise RuntimeError("SqliteEventStore is closed")
        self._check_writable()
        if not batch:
            return []
        check_registered(batch)
        result = await self._run(lambda: self._db.append_many(batch))
        for event_id, seq in result.conflicts:
            self._conflicts += 1
            log_conflict(event_id, seq)
        self._book_duplicates += result.book_duplicates
        for row in result.inserted:
            old = self._written.get(row.type, WrittenStats(events=0, body_chars=0, record_bytes=0))
            self._written[row.type] = WrittenStats(
                events=old.events + 1,
                body_chars=old.body_chars + row.body_chars,
                record_bytes=old.record_bytes + row.record_bytes,
                level_rows=old.level_rows + row.level_rows,
            )
        return result.seqs

    def replay(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        types: Sequence[type[EventBase]] | None = None,
        after_seq: int = 0,
        batch_size: int = 1000,
    ) -> AsyncIterator[StoredEvent]:
        if self._closed:
            raise RuntimeError("SqliteEventStore is closed")
        start = utc_bound(start, "start")
        end = utc_bound(end, "end")
        check_batch_size(batch_size)
        names = type_names(types)
        reject_band_types(names)
        return self._replay(
            after_seq=after_seq,
            start_us=None if start is None else to_us(start),
            end_us=None if end is None else to_us(end),
            names=None if names is None else sorted(names),
            batch_size=batch_size,
        )

    async def _replay(
        self,
        *,
        after_seq: int,
        start_us: int | None,
        end_us: int | None,
        names: list[str] | None,
        batch_size: int,
    ) -> AsyncIterator[StoredEvent]:
        if names is not None and not names:
            return
        # Snapshot the high-water mark from the database when iteration starts, so
        # rows written by any connection before then are seen and later ones are not.
        hwm = await self._run(self._db.last_seq)
        cursor: tuple[int, int] | None = None
        while True:
            fetch = partial(
                self._db.fetch_page,
                hwm=hwm,
                after_seq=after_seq,
                start_us=start_us,
                end_us=end_us,
                names=names,
                cursor=cursor,
                limit=batch_size,
            )
            rows = await self._run(fetch)
            for row in rows:
                cursor = (row[3], row[0])
                # Decode on the loop thread, row by row, so rows before a bad one are
                # still yielded (S15.3).
                yield _stored(row)
            if len(rows) < batch_size:
                return

    async def replay_written(
        self, *, skip: Sequence[type[EventBase]] = (), batch_size: int = 1000
    ) -> AsyncIterator[StoredEvent]:
        """Yield the stored events in write (``seq``) order, without the ``skip`` types.

        ``replay`` orders by ``ts``; rebuilding state needs the order things happened in.
        """
        check_batch_size(batch_size)
        names = sorted(type_names(skip) or ())
        hwm, seq = await self._run(self._db.last_seq), 0
        while True:
            page = partial(
                self._db.fetch_written, after_seq=seq, hwm=hwm, skip=names, limit=batch_size
            )
            rows = await self._run(page)
            for row in rows:
                yield _stored(row)
            if len(rows) < batch_size:
                return
            seq = rows[-1][0]

    async def read_events(self, seqs: Sequence[int]) -> list[StoredEvent]:
        """The events with these ``seq``s, in the order asked for; unknown ones are left out."""
        return [_stored(row) for row in await self._run(partial(self._db.fetch_rows, seqs))]

    def read_book(
        self,
        token_id: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        batch_size: int = 1000,
    ) -> AsyncIterator[BandEvent]:
        """Yield the band events of ``token_id`` ordered by (``ts``, ``run_no``, ``local_seq``).

        ``start`` is inclusive and ``end`` exclusive (aware datetimes only). Keyset
        pages of ``batch_size`` rows on the ``book_event`` primary key, so rows with
        equal ``ts`` are never skipped or repeated. An unknown token yields nothing.
        """
        if self._closed:
            raise RuntimeError("SqliteEventStore is closed")
        start = utc_bound(start, "start")
        end = utc_bound(end, "end")
        check_batch_size(batch_size)
        return self._read_book(
            token_id,
            start_us=None if start is None else to_us(start),
            end_us=None if end is None else to_us(end),
            batch_size=batch_size,
        )

    async def _read_book(
        self, token_id: str, *, start_us: int | None, end_us: int | None, batch_size: int
    ) -> AsyncIterator[BandEvent]:
        found = await self._run(partial(self._db.book_token, token_id))
        if found is None:
            return
        token_no, condition_id = found
        cursor: _BookCursor = (I64_MIN if start_us is None else start_us, 0, 0)
        while True:
            fetch = partial(
                self._db.fetch_book_page,
                token_no=token_no,
                cursor=cursor,
                end_us=_I64_MAX if end_us is None else end_us,
                limit=batch_size,
            )
            page = await self._run(fetch)
            for row in page:
                cursor = row.event[:3]
                # Build on the loop thread, row by row, as replay does.
                yield band_event_from_rows(
                    row.event,
                    row.levels,
                    ts=from_us(row.event[0]),
                    token_id=token_id,
                    condition_id=condition_id,
                    run_id=UUID(row.run_id),
                )
            if len(page) < batch_size:
                return

    def read_book_from_snapshot(
        self, token_id: str, *, at: datetime, lookback: timedelta = BAND_LOOKBACK
    ) -> AsyncIterator[BandEvent]:
        """Band events in ``[s, at)``, ``s`` the ``ts`` of the newest snapshot in
        ``[at - lookback, at)``; nothing without one. An unknown token yields nothing."""
        if self._closed:
            raise RuntimeError("SqliteEventStore is closed")
        end = utc_aware(at, "at")
        return self._read_book_from_snapshot(
            token_id, start_us=to_us(end - lookback), end_us=to_us(end)
        )

    async def _read_book_from_snapshot(
        self, token_id: str, *, start_us: int, end_us: int
    ) -> AsyncIterator[BandEvent]:
        found = await self._run(partial(self._db.book_token, token_id))
        if found is None:
            return
        find = partial(
            self._db.newest_snapshot_us, token_no=found[0], start_us=start_us, end_us=end_us
        )
        snapshot_us = await self._run(find)
        if snapshot_us is None:
            return
        async for event in self._read_book(
            token_id, start_us=snapshot_us, end_us=end_us, batch_size=1000
        ):
            yield event

    async def delete_book_before(self, cutoff: datetime, *, max_rows_per_step: int = 20_000) -> int:
        """Delete band events with ``ts`` before ``cutoff`` (exclusive) in bounded steps.

        A naive ``cutoff`` or a ``max_rows_per_step`` below 1 raises ``ValueError``
        before anything is touched. Each step is one short transaction deleting at most
        ``max_rows_per_step`` ``book_event`` rows with their ``book_level`` rows, and
        is submitted to the worker on its own, so appends and reads run between steps.
        Returns the number of ``book_event`` rows deleted. Lookup rows and ``events``
        are never deleted. A read-only store raises ``RuntimeError``.
        """
        self._check_writable()
        cutoff_us = retention_cutoff_us(cutoff)
        check_max_rows_per_step(max_rows_per_step)
        total = 0
        token_from: int | None = I64_MIN
        while token_from is not None:
            step = partial(
                self._db.delete_book_step,
                cutoff_us=cutoff_us,
                token_from=token_from,
                limit=max_rows_per_step,
            )
            deleted, token_from = await self._run(step)
            total += deleted
        logger.debug("deleted %d band events before %s", total, cutoff.isoformat())
        return total

    async def newest_book_at(self) -> datetime | None:
        us = await self._run(self._db.newest_book_us)
        return None if us is None else from_us(us)

    async def last_seq(self) -> int:
        return await self._run(self._db.last_seq)

    async def close(self) -> None:
        if self._closed:
            return
        try:
            await self._run(self._db.close)
        finally:
            self._closed = True
            self._executor.shutdown(wait=True)
