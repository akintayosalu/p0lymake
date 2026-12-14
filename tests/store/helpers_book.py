"""Shared helpers for the format-2 store tests (plan phase1-book-storage T1).

``sqlite_record_size`` is an independent reference for the SQLite record format
(header plus body, https://www.sqlite.org/fileformat2.html#record_format). The plan says
the store's ``record_bytes`` counters "match the SQLite format" (T1 criterion 8); the
tests compare them with this reference over rows read back from the file.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from polymake.events import (
    Component,
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
R1 = UUID(int=100)  # tests.conftest.RUN1
R2 = UUID(int=200)


def us(dt: datetime) -> int:
    return (dt - EPOCH) // timedelta(microseconds=1)


def rows(path: Path, sql: str, *args: Any) -> list[tuple[Any, ...]]:
    """Read-only query on a store file (never modifies it)."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def capture_connections(monkeypatch: pytest.MonkeyPatch) -> list[sqlite3.Connection]:
    """Make the store's connection(s) usable from the test thread, and return them."""
    real = sqlite3.connect
    seen: list[sqlite3.Connection] = []

    def connect(*a: Any, **k: Any) -> sqlite3.Connection:
        k["check_same_thread"] = False
        con = real(*a, **k)
        seen.append(con)
        return con

    monkeypatch.setattr(sqlite3, "connect", connect)
    return seen


def feed_status(
    ts: datetime,
    kind: FeedStatusKind = FeedStatusKind.RESYNC_REQUESTED,
    tokens: tuple[str, ...] = ("tokA", "tokB"),
    reason: FeedReason | None = FeedReason.SEQ_GAP,
    run_id: UUID = R1,
) -> FeedStatus:
    return FeedStatus(
        ts=ts,
        source=Component.MARKETDATA,
        payload=FeedStatusPayload(
            run_id=run_id,
            kind=kind,
            connection_id="s0.c1",
            token_ids=tokens,
            reason=reason,
            detail="gap" if reason is FeedReason.SEQ_GAP else None,
        ),
    )


# --- SQLite record format reference ---------------------------------------------


def _varint_len(n: int) -> int:
    length = 1
    while n >= 128 and length < 9:
        n >>= 7
        length += 1
    return length


def _int_serial(v: int) -> tuple[int, int]:
    """(serial type, content bytes) of an integer, schema format 4 (0 and 1 are 0 bytes)."""
    if v == 0:
        return 8, 0
    if v == 1:
        return 9, 0
    for typ, nbytes in ((1, 1), (2, 2), (3, 3), (4, 4), (5, 6), (6, 8)):
        if -(1 << (8 * nbytes - 1)) <= v < (1 << (8 * nbytes - 1)):
            return typ, nbytes
    raise ValueError(f"not an int64: {v}")


def sqlite_record_size(values: Sequence[Any]) -> int:
    """Bytes of the SQLite record (header + body) holding ``values``."""
    types: list[int] = []
    body = 0
    for v in values:
        if v is None:
            types.append(0)
        elif isinstance(v, int):
            typ, n = _int_serial(v)
            types.append(typ)
            body += n
        elif isinstance(v, str):
            n = len(v.encode("utf-8"))
            types.append(13 + 2 * n)
            body += n
        else:
            raise TypeError(f"unsupported value {v!r}")
    header = sum(_varint_len(t) for t in types)
    header += _varint_len(header + 1)  # the header size counts itself
    return header + body


def events_record_bytes(path: Path, type_name: str) -> int:
    """Reference ``record_bytes`` of the ``events`` rows of one type (seq is the rowid)."""
    got = rows(
        path,
        "SELECT seq, event_id, type, ts_us, recorded_at_us, source, schema_version,"
        " correlation_id, causation_id, body FROM events WHERE type = ?",
        type_name,
    )
    return sum(sqlite_record_size((None, *r[1:])) for r in got)


def book_record_bytes(path: Path, *, snapshot: bool) -> tuple[int, int, int]:
    """Reference (``book_event`` rows, ``level_rows``, ``record_bytes``) for one band type."""
    events = rows(path, "SELECT * FROM book_event WHERE is_snapshot = ?", int(snapshot))
    keys = {r[:4] for r in events}
    levels = [r for r in rows(path, "SELECT * FROM book_level") if r[:4] in keys]
    total = sum(sqlite_record_size(r) for r in events) + sum(sqlite_record_size(r) for r in levels)
    return len(events), len(levels), total
