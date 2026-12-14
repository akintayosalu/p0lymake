"""T1 criterion 8: ``written_by_type`` counters (``record_bytes``, ``level_rows``).

``record_bytes`` is "the encoded size of every row inserted for the type", defined as
the SQLite record (header + body) of each inserted row. It excludes the cell payload-length
and rowid varints and any page overhead, matching ``_book.record_size``'s docstring. The
reference in ``helpers_book`` computes it from the rows read back from the file.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from polymake.contracts.store import WrittenStats
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import (
    StepClock,
    make_band_delta,
    make_band_snapshot,
    make_trade,
    t,
)
from tests.store.helpers_book import (
    R2,
    book_record_bytes,
    events_record_bytes,
    feed_status,
    sqlite_record_size,
)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "events.db"


async def open_store(db: Path) -> SqliteEventStore:
    return await SqliteEventStore.open(db, clock=StepClock(t(100)))


def traffic() -> list[Any]:
    return [
        make_trade(1, ts=t(1), raw='{"raw":"x"}'),
        make_trade(2, ts=t(2)),
        feed_status(t(3)),
        make_band_snapshot(ts=t(4), local_seq=1),  # 2 bids + 2 asks = 4 levels
        make_band_delta(  # 2 changes + 1 entered = 3 levels
            ts=t(5),
            local_seq=2,
            changes=(("BUY", "0.48", "250"), ("SELL", "0.52", "0")),
            entered=(("BUY", "0.44", "300"),),
        ),
        make_band_delta(ts=t(6), local_seq=3, changes=(("BUY", "0.5", "7"),)),
    ]


def test_reference_record_size_known_values() -> None:
    # header: 1 + one serial type byte per column; ints 0 and 1 take no body bytes.
    assert sqlite_record_size([None]) == 2
    assert sqlite_record_size([0, 1]) == 3
    assert sqlite_record_size([127, 128, 32768, 8388608]) == 5 + 1 + 2 + 3 + 4
    assert sqlite_record_size([2**47, 2**63 - 1]) == 3 + 8 + 8
    assert sqlite_record_size(["abc", ""]) == 3 + 3


async def test_non_band_counters_match_sqlite_records(db: Path) -> None:
    s = await open_store(db)
    try:
        await s.append_many(traffic())
        got = dict(s.written_by_type)
    finally:
        await s.close()
    for type_name, n in (("trade.observed", 2), ("feed.status", 1)):
        stats = got[type_name]
        assert stats.events == n
        assert stats.level_rows == 0
        assert stats.record_bytes == events_record_bytes(db, type_name)
        assert stats.record_bytes > stats.body_chars  # body plus columns


async def test_band_counters_match_sqlite_records(db: Path) -> None:
    s = await open_store(db)
    try:
        await s.append_many(traffic())
        got = dict(s.written_by_type)
    finally:
        await s.close()
    assert set(got) == {"trade.observed", "feed.status", "book.band_snapshot", "book.band_delta"}
    ev, lv, rb = book_record_bytes(db, snapshot=True)
    assert (ev, lv) == (1, 4)
    assert got["book.band_snapshot"] == WrittenStats(
        events=1, body_chars=0, record_bytes=rb, level_rows=4
    )
    ev, lv, rb = book_record_bytes(db, snapshot=False)
    assert (ev, lv) == (2, 4)
    assert got["book.band_delta"] == WrittenStats(
        events=2, body_chars=0, record_bytes=rb, level_rows=4
    )


async def test_one_change_delta_is_about_75_logical_bytes(db: Path) -> None:
    """Plan section 5: about 41 B (book_event) + about 34 B (book_level) per delta."""
    s = await open_store(db)
    try:
        await s.append(make_band_delta(ts=t(1), local_seq=42, exchange_seq=1002))
        stats = s.written_by_type["book.band_delta"]
    finally:
        await s.close()
    assert stats.events == 1 and stats.level_rows == 1
    assert 50 <= stats.record_bytes <= 100


async def test_counters_accumulate_across_appends(db: Path) -> None:
    s = await open_store(db)
    try:
        for n in range(1, 4):
            await s.append(make_band_delta(ts=t(n), local_seq=n + 1, exchange_seq=1000 + n))
        stats = s.written_by_type["book.band_delta"]
        assert (stats.events, stats.level_rows) == (3, 3)
        assert stats.record_bytes == book_record_bytes(db, snapshot=False)[2]
    finally:
        await s.close()


async def test_duplicates_do_not_count(db: Path) -> None:
    s = await open_store(db)
    try:
        d = make_band_delta(ts=t(1), local_seq=2)
        await s.append(d)
        before = dict(s.written_by_type)
        await s.append(d)
        await s.append(make_band_delta(ts=t(1), local_seq=2, changes=(("BUY", "0.4", "1"),)))
        assert dict(s.written_by_type) == before
        assert s.book_duplicates == 2
    finally:
        await s.close()


async def test_failed_atomic_batch_not_counted(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import polymake.store.sqlite as mod

    s = await open_store(db)
    try:
        await s.append(make_band_delta(ts=t(1), local_seq=2))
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
            await s.append_many(
                [
                    make_band_delta(ts=t(2), local_seq=3),
                    make_trade(1),
                    make_trade(2),
                ]
            )
        assert dict(s.written_by_type) == before
    finally:
        await s.close()


async def test_reopen_starts_at_zero_and_is_a_read_only_mapping(db: Path) -> None:
    s = await open_store(db)
    await s.append_many(traffic())
    await s.close()
    s2 = await open_store(db)
    try:
        assert dict(s2.written_by_type) == {}
        await s2.append(make_band_snapshot(ts=t(9), run_id=R2, local_seq=1))
        snap: Any = s2.written_by_type
        with pytest.raises(TypeError):
            snap["x"] = WrittenStats(events=1, body_chars=0, record_bytes=0)
        stats = s2.written_by_type["book.band_snapshot"]
        with pytest.raises(Exception):  # noqa: B017 - frozen dataclass
            stats.events = 99  # type: ignore[misc]
    finally:
        await s2.close()


async def test_record_bytes_exact_for_wide_timestamps_and_large_sizes(db: Path) -> None:
    """Integer widths drive the size: a 2^40 size and a micro-precision ts."""
    ts = t(1) + timedelta(microseconds=999999)
    s = await open_store(db)
    try:
        await s.append(
            make_band_delta(
                ts=ts,
                local_seq=70000,
                changes=(("BUY", "0.0001", "5000000.5"), ("SELL", "0.9999", "0")),
                exchange_seq=2**33,
            )
        )
        stats = s.written_by_type["book.band_delta"]
    finally:
        await s.close()
    assert stats.record_bytes == book_record_bytes(db, snapshot=False)[2]
    assert stats.level_rows == 2
