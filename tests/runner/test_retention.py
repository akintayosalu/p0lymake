"""R3: retention wiring in the session (plan docs/plans/phase1-book-storage.md, step R3).

Criteria 1, 2, 5 (and 3 at the end). A spy store subclass (patched over
``polymake.runner.SqliteEventStore``, as ``test_session_faults`` does) records every
``delete_book_before`` call; a few tests use the real store and real band rows. Time is
the rig's ``VTime`` (clock and injected sleep). The retention loop is assumed to wait on
``SessionDeps.sleep`` (the injected sleep), like every other runner timer.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import polymake.runner as runner
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import StepClock, make_band_delta, make_band_snapshot
from tests.discovery.service_helpers import NOW
from tests.marketdata.fakes import Recv, Wait
from tests.marketdata.ws_helpers import HEAT
from tests.runner.session_helpers import (
    OPEN,
    Rig,
    book_frame,
    empty_gamma,
    make_rig,
    quiet_config,
    read_events,
    seed_events,
    seed_store,
    until,
)

DAY = timedelta(days=1)
INTERVAL = timedelta(minutes=10)
LEGACY_BOOK_TYPES = {"book" + ".snapshot", "book" + ".delta"}

Behaviour = Callable[[datetime], Awaitable[int]]


class Spy:
    def __init__(self, behaviour: Behaviour | None = None) -> None:
        self.calls: list[datetime] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.order: list[str] = []
        self.behaviour: Behaviour = behaviour or self.zero

    @staticmethod
    async def zero(_cutoff: datetime) -> int:
        return 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        spy = self

        class SpyStore(SqliteEventStore):
            async def delete_book_before(
                self, cutoff: datetime, *, max_rows_per_step: int = 20_000
            ) -> int:
                spy.calls.append(cutoff)
                spy.in_flight += 1
                spy.max_in_flight = max(spy.max_in_flight, spy.in_flight)
                try:
                    return await spy.behaviour(cutoff)
                finally:
                    spy.in_flight -= 1

            async def close(self) -> None:
                spy.order.append("close")
                await super().close()

        monkeypatch.setattr(runner, "SqliteEventStore", SpyStore)


def rig_for(tmp_path: Path, **kw: Any) -> Rig:
    cfg = quiet_config(tmp_path / "data", **kw)
    return make_rig(cfg, gamma=empty_gamma(cfg, lambda: NOW))


def error_records(records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [r for r in records if r.levelno >= logging.ERROR]


def book_event_count(data_dir: Path) -> int:
    con = sqlite3.connect(f"file:{data_dir / 'events.sqlite'}?mode=ro", uri=True)
    try:
        return int(con.execute("SELECT count(*) FROM book_event").fetchone()[0])
    finally:
        con.close()


# 1. real store, real rows


async def test_c1_forty_day_old_band_rows_are_deleted_at_startup_and_counted(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    cutoff = NOW - 30 * DAY
    await seed_store(
        data,
        [
            make_band_snapshot(ts=NOW - 40 * DAY, local_seq=1, exchange_seq=1),
            make_band_delta(ts=NOW - 40 * DAY + timedelta(seconds=1), local_seq=2, exchange_seq=2),
            make_band_snapshot(ts=cutoff, local_seq=3, exchange_seq=3),  # boundary: kept
            make_band_delta(ts=NOW - DAY, local_seq=4, exchange_seq=4),
        ],
    )
    rig = rig_for(tmp_path)  # default book_retention is 30 days
    rig.start()
    await rig.wait_started()
    await until(lambda: book_event_count(data) == 2, what="old rows deleted")
    await rig.vt.settle()
    assert await rig.finish() == 0
    assert rig.rows()[-1]["book_rows_deleted"] == 2
    store = await SqliteEventStore.open(data / "events.sqlite", clock=StepClock(NOW))
    try:
        kept = [e.payload.local_seq async for e in store.read_book("tokA")]
    finally:
        await store.close()
    assert kept == [3, 4]


async def test_c1_cutoff_is_clock_now_minus_retention_in_aware_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = Spy()
    spy.install(monkeypatch)
    rig = rig_for(tmp_path, book_retention=timedelta(days=7))
    rig.start()
    await rig.wait_started()
    await until(lambda: len(spy.calls) >= 1, what="startup retention")
    assert spy.calls[0] == NOW - timedelta(days=7)
    assert spy.calls[0].utcoffset() == timedelta(0)
    assert spy.calls[0].tzinfo is not None
    assert await rig.finish() == 0


async def test_c1_runs_again_every_retention_interval_with_a_moving_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = Spy()
    spy.install(monkeypatch)
    rig = rig_for(tmp_path, retention_interval=INTERVAL)
    rig.start()
    await rig.wait_started()
    await until(lambda: len(spy.calls) >= 1, what="startup retention")
    await rig.vt.advance(INTERVAL.total_seconds() * 3)
    assert len(spy.calls) >= 4
    for k in range(4):
        assert spy.calls[k] == NOW + k * INTERVAL - 30 * DAY
    assert await rig.finish() == 0


# 2


async def test_c2_book_retention_none_never_runs_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = Spy()
    spy.install(monkeypatch)
    rig = rig_for(tmp_path, book_retention=None, retention_interval=INTERVAL)
    rig.start()
    await rig.wait_started()
    await rig.vt.advance(2 * 24 * 3600)
    assert spy.calls == []
    assert await rig.finish() == 0
    assert spy.calls == []
    assert rig.rows()[-1]["book_rows_deleted"] == 0


# 5. background task, no overlap, accumulation, failure, shutdown


async def test_c5_a_slow_retention_run_never_blocks_startup_and_runs_never_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()

    async def slow(_cutoff: datetime) -> int:
        await gate.wait()
        return 0

    spy = Spy(slow)
    spy.install(monkeypatch)
    rig = rig_for(tmp_path, retention_interval=INTERVAL)
    rig.start()
    await rig.wait_started()  # the startup row exists although the first run is stuck
    await until(lambda: len(spy.calls) == 1, what="first retention run")
    await rig.vt.advance(INTERVAL.total_seconds() * 3)
    assert len(spy.calls) == 1 and spy.max_in_flight == 1
    gate.set()
    await rig.vt.settle()
    await rig.vt.advance(INTERVAL.total_seconds() * 3)
    assert len(spy.calls) >= 2
    assert spy.max_in_flight == 1
    assert await rig.finish() == 0


async def test_c5_returned_counts_accumulate_into_book_rows_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def five(_cutoff: datetime) -> int:
        return 5

    spy = Spy(five)
    spy.install(monkeypatch)
    rig = rig_for(tmp_path, retention_interval=INTERVAL)
    rig.start()
    await rig.wait_started()
    await rig.vt.advance(INTERVAL.total_seconds() * 2)  # no hourly row yet
    assert len(spy.calls) >= 3
    assert await rig.finish() == 0
    # every call returned before shutdown, so the final row holds all of them
    assert rig.rows()[-1]["book_rows_deleted"] == 5 * len(spy.calls)


async def test_c5_a_failed_run_logs_one_error_and_the_session_keeps_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)

    async def flaky(_cutoff: datetime) -> int:
        if len(spy.calls) == 1:
            raise OSError("scripted retention failure")
        return 3

    spy = Spy(flaky)
    spy.install(monkeypatch)
    rig = rig_for(tmp_path, retention_interval=INTERVAL)
    rig.start()
    await rig.wait_started()
    await until(lambda: len(spy.calls) >= 1, what="failing run")
    await rig.vt.settle()
    assert len(error_records(caplog.records)) == 1
    assert rig.task is not None and not rig.task.done()
    await rig.vt.advance(INTERVAL.total_seconds())
    assert len(spy.calls) >= 2  # it tried again
    assert len(error_records(caplog.records)) == 1
    assert rig.task is not None and not rig.task.done()
    assert await rig.finish() == 0
    assert rig.rows()[-1]["book_rows_deleted"] == 3 * (len(spy.calls) - 1)
    assert len(error_records(caplog.records)) == 1


async def test_c5_an_unexpected_error_in_the_loop_logs_one_error_and_retention_keeps_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    spy = Spy()
    spy.install(monkeypatch)
    rig = rig_for(tmp_path, retention_interval=INTERVAL)
    real_sleep = rig.deps.sleep
    raised: list[bool] = []

    async def flaky_sleep(seconds: float) -> None:
        if seconds == INTERVAL.total_seconds() and not raised:
            raised.append(True)
            raise OSError("scripted sleep failure")
        await real_sleep(seconds)

    rig.deps = dataclasses.replace(rig.deps, sleep=flaky_sleep)
    rig.start()
    await rig.wait_started()
    await until(lambda: bool(raised), what="the scripted failure")
    await rig.vt.settle()
    assert len(error_records(caplog.records)) == 1
    assert rig.task is not None and not rig.task.done()
    before = len(spy.calls)
    await rig.vt.advance(INTERVAL.total_seconds() * 3)
    assert len(spy.calls) >= before + 2  # retention is still running on later intervals
    assert len(error_records(caplog.records)) == 1
    assert await rig.finish() == 0
    assert len(error_records(caplog.records)) == 1


async def test_c5_shutdown_cancels_and_awaits_retention_before_the_store_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)

    async def stuck(_cutoff: datetime) -> int:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0)  # cleanup that needs a turn: the runner must wait for it
            spy.order.append("retention_done")
            raise
        return 0

    spy = Spy(stuck)
    spy.install(monkeypatch)
    rig = rig_for(tmp_path)
    rig.start()
    await rig.wait_started()
    await until(lambda: len(spy.calls) == 1, what="retention in flight")
    assert await rig.finish() == 0  # also asserts no leaked task
    assert spy.order == ["retention_done", "close"]
    assert error_records(caplog.records) == []


async def test_c5_a_closed_store_error_during_shutdown_is_not_logged_as_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)

    async def closing(_cutoff: datetime) -> int:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("SqliteEventStore is closed") from None
        return 0

    spy = Spy(closing)
    spy.install(monkeypatch)
    rig = rig_for(tmp_path)
    rig.start()
    await rig.wait_started()
    await until(lambda: len(spy.calls) == 1, what="retention in flight")
    assert await rig.finish() == 0
    assert error_records(caplog.records) == []


# 3. fresh run


async def test_c3_fresh_run_records_band_events_readable_by_read_book_and_no_legacy_types(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    await seed_store(data, seed_events())
    cfg = quiet_config(data)
    script: list[Any] = [*OPEN, Wait(1800), Recv(book_frame())]
    rig = make_rig(cfg, scripts=[script, OPEN], gamma=empty_gamma(cfg, lambda: NOW))
    rig.start()
    await rig.wait_started()
    await rig.vt.advance(3600)
    assert await rig.finish() == 0
    events = await read_events(data)
    assert not {se.event.type for se in events} & LEGACY_BOOK_TYPES
    store = await SqliteEventStore.open(data / "events.sqlite", clock=StepClock(NOW))
    try:
        recorded = [e async for e in store.read_book(HEAT)]
    finally:
        await store.close()
    assert recorded
    assert all(e.ts.tzinfo is UTC or e.ts.utcoffset() == timedelta(0) for e in recorded)
