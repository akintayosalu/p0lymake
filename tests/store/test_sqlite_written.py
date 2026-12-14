"""ST2: SqliteEventStore.written_by_type (plan phase1-runner ST2 criteria 1-6)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from polymake.store.sqlite import SqliteEventStore, WrittenStats
from tests.conftest import StepClock, make_trade, t
from tests.store.helpers_book import feed_status


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "events.db"


async def open_store(db: Path) -> SqliteEventStore:
    return await SqliteEventStore.open(db, clock=StepClock(t(100)))


def group_by(db: Path) -> dict[str, tuple[int, int]]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        q = "SELECT type, count(*), sum(length(body)) FROM events GROUP BY type"
        return {r[0]: (r[1], r[2]) for r in con.execute(q).fetchall()}
    finally:
        con.close()


async def fill(s: SqliteEventStore) -> None:
    await s.append_many([make_trade(n, ts=t(n)) for n in (1, 2, 3)])
    await s.append(feed_status(t(4)))
    await s.append(feed_status(t(5), tokens=("tokA",)))


# 1
async def test_fresh_store_is_empty(db: Path) -> None:
    s = await open_store(db)
    try:
        assert dict(s.written_by_type) == {}
    finally:
        await s.close()


# 2
async def test_counts_and_body_chars_match_sql(db: Path) -> None:
    s = await open_store(db)
    try:
        await fill(s)
        got = {k: (v.events, v.body_chars) for k, v in s.written_by_type.items()}
        assert got == group_by(db)
        assert got["trade.observed"][0] == 3
        assert got["feed.status"][0] == 2
    finally:
        await s.close()


# 3
async def test_duplicates_and_conflicts_do_not_count(db: Path) -> None:
    s = await open_store(db)
    try:
        await fill(s)
        before = dict(s.written_by_type)
        await s.append(make_trade(1, ts=t(1)))  # identical duplicate
        await s.append(make_trade(2, ts=t(2), price="0.6"))  # same id, different body
        assert s.duplicate_conflicts == 1
        assert dict(s.written_by_type) == before
    finally:
        await s.close()


# 4
async def test_failed_atomic_batch_not_counted(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import polymake.store.sqlite as mod

    s = await open_store(db)
    try:
        await s.append(make_trade(1))
        before = dict(s.written_by_type)
        real = mod.dump_event
        calls = {"n": 0}

        def flaky(event: Any) -> str:
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("codec boom")
            return real(event)

        monkeypatch.setattr(mod, "dump_event", flaky)
        with pytest.raises(Exception, match="codec boom"):
            await s.append_many([make_trade(2), make_trade(3), feed_status(t(4))])
        assert dict(s.written_by_type) == before
    finally:
        await s.close()


# 5
async def test_reopen_starts_at_zero(db: Path) -> None:
    s = await open_store(db)
    await fill(s)
    await s.close()
    s2 = await open_store(db)
    try:
        assert dict(s2.written_by_type) == {}
        await s2.append(make_trade(9, ts=t(9)))
        assert s2.written_by_type["trade.observed"].events == 1
    finally:
        await s2.close()


# 6
async def test_mutating_returned_mapping_does_not_affect_store(db: Path) -> None:
    s = await open_store(db)
    try:
        await fill(s)
        snap: Any = s.written_by_type
        expected = dict(snap)
        try:
            snap["x"] = WrittenStats(events=1, body_chars=1, record_bytes=0)
            snap.pop("trade.observed", None)
            snap.clear()
        except TypeError:
            pass  # read-only mapping is also acceptable
        assert dict(s.written_by_type) == expected
        stats = s.written_by_type["trade.observed"]
        with pytest.raises(Exception):  # noqa: B017 - frozen: dataclass or pydantic
            stats.events = 99  # type: ignore[misc]
    finally:
        await s.close()
