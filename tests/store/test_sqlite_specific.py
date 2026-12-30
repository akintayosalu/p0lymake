"""S14/S15: SQLite-specific behaviour (plan S14 criteria 2-9, S15 criteria 2-5).

S14.1 and S15.1 (the shared contract) are covered by test_store_contract.py running
against SQLite. Raw ``sqlite3`` connections here only inspect or tamper with the file.

Assumption (plan S14 schema is silent on column names): ``meta(key, value)``.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from polymake.events import TradeObserved
from polymake.events.registry import UnknownEventTypeError, event_type_of
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import StepClock, make_discovered, make_trade, t

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def us(dt: datetime) -> int:
    return (dt - EPOCH) // timedelta(microseconds=1)


def rows(path: Path, sql: str, *args: Any) -> list[tuple[Any, ...]]:
    con = sqlite3.connect(path)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "events.db"


# S14.2
async def test_persistence_and_duplicates_across_reopen(db: Path) -> None:
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    e1 = make_trade(1)
    await s.append(e1)
    await s.append(make_trade(2))
    await s.append(make_trade(3))
    await s.close()

    s2 = await SqliteEventStore.open(db, clock=StepClock(t(200)))
    try:
        assert await s2.last_seq() == 3
        assert await s2.append(e1) == 1
        assert s2.duplicate_conflicts == 0
        assert await s2.append(make_trade(4)) == 4
        assert len([x async for x in s2.replay()]) == 4
    finally:
        await s2.close()


# S14.3
async def test_update_and_delete_blocked_by_triggers(db: Path) -> None:
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    await s.append(make_trade(1))
    await s.close()
    before = rows(db, "SELECT * FROM events ORDER BY seq")
    con = sqlite3.connect(db)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            con.execute("UPDATE events SET type = 'x'")
        with pytest.raises(sqlite3.DatabaseError):
            con.execute("DELETE FROM events")
    finally:
        con.close()
    assert rows(db, "SELECT * FROM events ORDER BY seq") == before


# S14.4
async def test_append_many_atomic_when_codec_fails(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import polymake.store.sqlite as mod

    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    try:
        await s.append(make_trade(1))
        real = mod.dump_event
        calls = {"n": 0}

        def flaky(event: Any) -> str:
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("codec boom")
            return real(event)

        monkeypatch.setattr(mod, "dump_event", flaky)
        with pytest.raises(Exception, match="codec boom"):
            await s.append_many([make_trade(2), make_trade(3), make_trade(4)])
        monkeypatch.setattr(mod, "dump_event", real)
        assert await s.last_seq() == 1
        assert [x.event.event_id.int async for x in s.replay()] == [1]
        assert await s.append(make_trade(2)) == 2
    finally:
        await s.close()


async def test_format_version_recorded_as_2(db: Path) -> None:
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    await s.close()
    assert rows(db, "SELECT value FROM meta WHERE key = 'store_format_version'") == [("2",)]


async def test_replay_written_keeps_write_order_across_pages_and_skips_types(db: Path) -> None:
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    try:
        later_first = [make_trade(n, ts=t(50 - n)) for n in range(2, 7)]
        await s.append_many([*later_first, make_discovered()])
        got = [se async for se in s.replay_written(batch_size=2)]
        assert [se.seq for se in got] == [1, 2, 3, 4, 5, 6]
        assert [se.event for se in got[:5]] == later_first
        rest = [se async for se in s.replay_written(skip=[TradeObserved], batch_size=2)]
        assert rest == got[5:]
    finally:
        await s.close()


async def test_read_events_follows_the_asked_order_and_skips_unknown_numbers(db: Path) -> None:
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    try:
        await s.append_many([make_trade(n) for n in (1, 2, 3)])
        stored = {se.seq: se async for se in s.replay()}
        assert await s.read_events([3, 99, 1]) == [stored[3], stored[1]]
        assert await s.read_events([]) == []
    finally:
        await s.close()


# S14.6
async def test_wal_mode(db: Path) -> None:
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    try:
        assert rows(db, "PRAGMA journal_mode") == [("wal",)]
    finally:
        await s.close()


# S14.7
async def test_ts_and_recorded_at_microseconds(db: Path) -> None:
    ts = datetime(2026, 11, 27, 12, 0, 0, 1, tzinfo=UTC)
    clock = StepClock(t(100) + timedelta(microseconds=7))
    s = await SqliteEventStore.open(db, clock=clock)
    await s.append(make_trade(1, ts=ts))
    await s.close()
    ((ts_us, rec_us),) = rows(db, "SELECT ts_us, recorded_at_us FROM events")
    assert ts_us == 1795780800000001
    assert rec_us == us(t(100) + timedelta(microseconds=7))


# S14.8
async def test_body_keeps_decimal_strings_and_raw(db: Path) -> None:
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    await s.append(make_trade(1, raw='{"raw":"msg"}'))
    await s.append(make_trade(2, price="0.535"))
    await s.close()
    bodies = [json.loads(r[0]) for r in rows(db, "SELECT body FROM events ORDER BY seq")]
    assert bodies[0]["payload"]["raw"] == '{"raw":"msg"}'
    assert bodies[0]["payload"]["price"] == "0.535"
    assert bodies[1]["payload"]["price"] == "0.535"


# S14.9
class _ThreadRecordingConnection:
    def __init__(self, inner: sqlite3.Connection, seen: set[int]) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_seen", seen)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if callable(attr):

            def wrapper(*a: Any, **k: Any) -> Any:
                self._seen.add(threading.get_ident())
                return attr(*a, **k)

            return wrapper
        self._seen.add(threading.get_ident())
        return attr

    def __setattr__(self, name: str, value: Any) -> None:
        self._seen.add(threading.get_ident())
        setattr(self._inner, name, value)

    def __enter__(self) -> Any:
        self._seen.add(threading.get_ident())
        return self._inner.__enter__()

    def __exit__(self, *a: Any) -> Any:
        self._seen.add(threading.get_ident())
        return self._inner.__exit__(*a)


async def test_all_sqlite_calls_on_one_dedicated_thread(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: set[int] = set()
    real_connect = sqlite3.connect

    def connect(*a: Any, **k: Any) -> Any:
        con = real_connect(*a, **k)
        seen.add(threading.get_ident())
        return _ThreadRecordingConnection(con, seen)

    monkeypatch.setattr(sqlite3, "connect", connect)
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    for n in range(1, 21):
        await s.append(make_trade(n, ts=t(n)))
    assert len([x async for x in s.replay(batch_size=7)]) == 20
    await s.close()
    assert len(seen) == 1
    assert threading.get_ident() not in seen


# S15.2
async def test_5000_events_replay_in_order_across_batches(db: Path) -> None:
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    try:
        events = [make_trade(n, ts=t((n * 7) % 97)) for n in range(1, 5001)]
        for i in range(0, len(events), 500):
            await s.append_many(events[i : i + 500])
        expected = [e.event_id.int for e in sorted(events, key=lambda e: (e.ts, e.event_id.int))]
        got = [x.event.event_id.int async for x in s.replay(batch_size=1000)]
        assert len(got) == 5000
        assert got == expected  # seq == event_id.int here, so ties break by seq
    finally:
        await s.close()


# S15.3
async def test_unknown_type_row_raises_after_earlier_rows(db: Path) -> None:
    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    await s.append(make_trade(1, ts=t(0)))
    await s.append(make_trade(2, ts=t(1)))
    await s.append(make_trade(4, ts=t(3)))
    await s.close()
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO events (event_id, type, ts_us, recorded_at_us, source, schema_version,"
        " correlation_id, causation_id, body) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            "00000000-0000-0000-0000-0000000000ff",
            "nope.unknown",
            us(t(2)),
            us(t(100)),
            "marketdata",
            1,
            None,
            None,
            '{"type":"nope.unknown"}',
        ),
    )
    con.commit()
    con.close()

    s2 = await SqliteEventStore.open(db, clock=StepClock(t(200)))
    got: list[int] = []
    try:
        with pytest.raises(UnknownEventTypeError):
            async for x in s2.replay(batch_size=1):
                got.append(x.event.event_id.int)
        assert got == [1, 2]
    finally:
        await s2.close()


# S15.4
async def test_type_filtered_query_plan_uses_type_index(db: Path) -> None:
    from polymake.store.sqlite import _page_sql  # pyright: ignore[reportPrivateUsage]

    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    await s.append(make_trade(1))
    await s.close()
    con = sqlite3.connect(db)
    try:
        name = None
        for _, idx, *_ in con.execute("PRAGMA index_list(events)").fetchall():
            cols = [r[2] for r in con.execute(f"PRAGMA index_info({idx})").fetchall()]
            if cols[:3] == ["type", "ts_us", "seq"]:
                name = idx
        assert name is not None, "no (type, ts_us, seq) index"
        sql = _page_sql(1)
        nparams = sql.count("?")
        plan = " ".join(
            str(r[3])
            for r in con.execute(
                "EXPLAIN QUERY PLAN " + sql,
                (event_type_of(TradeObserved), *([0] * (nparams - 1))),
            )
        )
        assert name in plan
        assert "USE TEMP B-TREE FOR ORDER BY" not in plan
    finally:
        con.close()


# S15 (replay HWM comes from the database, not in-process state)
async def test_replay_high_water_mark_read_from_database(db: Path) -> None:
    a = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    b = await SqliteEventStore.open(db, clock=StepClock(t(200)))
    try:
        await a.append(make_trade(1))
        await a.append(make_trade(2))
        got = [x.event.event_id.int async for x in b.replay()]
        assert got == [1, 2]
    finally:
        await b.close()
        await a.close()


# S15.5
async def test_recorded_at_roundtrips_to_microsecond(db: Path) -> None:
    start = datetime(2026, 11, 27, 13, 14, 15, 123457, tzinfo=UTC)
    s = await SqliteEventStore.open(db, clock=StepClock(start))
    try:
        await s.append(make_trade(1))
        await s.append(make_trade(2))
        got = [x.recorded_at async for x in s.replay()]
    finally:
        await s.close()
    assert got == [start, start + timedelta(microseconds=1)]
    assert all(g.tzinfo is not None and g.utcoffset() == timedelta(0) for g in got)


# Replay keyset efficiency: every index SEARCH is bounded by the cursor, with no sort.
@pytest.mark.parametrize("n_types", [0, 1, 2])
async def test_page_query_plan_search_bounded_by_cursor(db: Path, n_types: int) -> None:
    from polymake.store.sqlite import _page_sql  # pyright: ignore[reportPrivateUsage]

    s = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    await s.append(make_trade(1))
    await s.close()
    sql = _page_sql(n_types)
    i64_min, i64_max = -(2**63), 2**63 - 1
    assert "ts_us >= ?" not in sql, (
        "redundant start bound must be gone (cursor is seeded from start)"
    )
    arms = max(n_types, 1)
    per_arm, rem = divmod(sql.count("?") - 1, arms)  # the last placeholder is LIMIT
    assert rem == 0
    assert per_arm == 5 + (1 if n_types else 0)
    params: list[Any] = []
    for i in range(arms):
        if n_types:
            params.append(f"type{i}")
        # hwm, after_seq, end_us, cursor_ts, cursor_seq
        params.extend([10**9, 0, i64_max, i64_min, 0])
    params.append(10)
    assert sql.count("?") == len(params)
    con = sqlite3.connect(db)
    try:
        details = [str(r[3]) for r in con.execute("EXPLAIN QUERY PLAN " + sql, params)]
    finally:
        con.close()
    searches = [d for d in details if "SEARCH" in d and "events" in d]
    assert len(searches) >= max(n_types, 1), details
    cursor_bound = re.compile(r"ts_us(\s*,\s*seq\s*\))?\s*>(?!=)")
    for d in searches:
        assert cursor_bound.search(d), f"index search not bounded by cursor: {d!r}"
    assert "USE TEMP B-TREE FOR ORDER BY" not in " ".join(details)
