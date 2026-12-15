"""RN4a: session startup, monitor and clean shutdown (plan docs/plans/phase1-runner.md RN4a).

One test per acceptance criterion (the "No leaks" criterion 10 is asserted by every test that
returns from a session, in ``Rig.exit_code``). See ``session_helpers`` for the assumed names.
Seeded stores use the fixture session's real token ids (HEAT and CAVS).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

import polymake.runner as runner
from polymake.events import FeedReason, FeedStatusKind
from polymake.marketdata.service import MarketDataService
from polymake.runner import run_session
from tests.discovery.service_helpers import NOW
from tests.marketdata.fakes import Recv, Wait
from tests.marketdata.ws_helpers import CAVS, HEAT
from tests.runner.session_helpers import (
    GUARD,
    OPEN,
    SHUTDOWN_STAGES,
    STARTUP_STAGES,
    Rig,
    assert_clean,
    assert_stage_order,
    book_frame,
    db_count,
    empty_gamma,
    feed_events,
    fixture_count,
    full_config,
    lock_is_free,
    make_rig,
    quiet_config,
    read_events,
    seed_events,
    seed_store,
    stage_lines,
    until,
)

K = FeedStatusKind
DISCOVERED = "type='market.discovered'"


async def run_full(tmp_path: Path, *, run_id: int, wait_calls: int = 0) -> Rig:
    """One full-fixtures session on ``tmp_path/data``, stopped after discovery's first poll."""
    rig = make_rig(full_config(tmp_path / "data"), run_id=UUID(int=run_id))
    rig.start()
    if wait_calls:
        await until(lambda: len(rig.gamma.calls) >= wait_calls, what="gamma calls")
        await rig.vt.settle()
    else:
        n = fixture_count()
        await until(lambda: db_count(rig.data_dir, DISCOVERED) >= n, what="discovered events")
    assert await rig.finish() == 0
    return rig


# 1
async def test_c1_fresh_run_records_started_discovery_and_a_clean_stop(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    rig = await run_full(tmp_path, run_id=1)
    events = await read_events(rig.data_dir)
    feeds = feed_events(events)
    assert feeds[0][0] == events[0].seq  # the first stored event is a feed status ...
    assert feeds[0][1].payload.kind is K.STARTED  # ... and it is market data's STARTED (CF14)
    assert feeds[0][1].payload.run_id == UUID(rig.run_json()["run_id"])
    assert sum(1 for e in events if e.event.type == "market.discovered") == fixture_count()
    conns = len(rig.ws.conns)
    assert conns >= 1
    tail = [f.payload for _, f in feeds[-(conns + 1) :]]
    assert [p.kind for p in tail] == [*[K.DISCONNECTED] * conns, K.STOPPED]
    assert {p.reason for p in tail[:conns]} == {FeedReason.SHUTDOWN}
    (store_line,) = stage_lines(caplog.records, "shutdown: store")
    assert "duplicate_conflicts=0" in store_line


# 2
async def test_c2_startup_and_shutdown_stage_lines_follow_the_normative_order(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    rig = make_rig(quiet_config(tmp_path / "data"))
    rig.start()
    await rig.wait_started()
    assert await rig.finish() == 0
    assert_stage_order(stage_lines(caplog.records, "startup:"), STARTUP_STAGES)
    assert_stage_order(stage_lines(caplog.records, "shutdown:"), SHUTDOWN_STAGES)
    starts, stops = (stage_lines(caplog.records, p) for p in ("startup:", "shutdown:"))
    assert starts and stops
    assert max(i for i, r in enumerate(caplog.records) if r.getMessage() in starts) < min(
        i for i, r in enumerate(caplog.records) if r.getMessage() in stops
    )


# 3
async def test_c3_restart_rehydrates_and_publishes_no_new_markets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    first = await run_full(tmp_path, run_id=1)
    n = db_count(first.data_dir, DISCOVERED)
    assert n == fixture_count()
    caplog.clear()
    second = await run_full(tmp_path, run_id=2, wait_calls=len(first.gamma.calls))
    assert db_count(second.data_dir, DISCOVERED) == n
    started = [
        f.payload.run_id
        for _, f in feed_events(await read_events(second.data_dir))
        if f.payload.kind is K.STARTED
    ]
    assert started == [UUID(int=1), UUID(int=2)]
    found = [re.search(r"discovery=(\d+) marketdata=(\d+)", r.getMessage()) for r in caplog.records]
    (counts,) = [m for m in found if m]
    assert int(counts.group(1)) > 0 and int(counts.group(2)) > 0


# 4
async def test_c4_marketdata_subscribes_the_rehydrated_universe_before_discovery_starts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    data = tmp_path / "data"
    await seed_store(data, seed_events())
    cfg = full_config(data)
    rig = make_rig(cfg, gamma=empty_gamma(cfg, lambda: NOW))
    rig.start()
    await rig.wait_started()
    assert await rig.finish() == 0
    events = await read_events(data)
    connected = [f for _, f in feed_events(events) if f.payload.kind is K.CONNECTED]
    assert connected and {HEAT, CAVS} <= set(connected[0].payload.token_ids)
    starts = stage_lines(caplog.records, "startup:")
    md = next(i for i, m in enumerate(starts) if re.search("marketdata|market data", m, re.I))
    disc = next(i for i, m in enumerate(starts) if "discovery" in m.lower() and i > md)
    assert md < disc


# 5
async def test_c5_run_files_hold_run_json_and_startup_then_final_rows(tmp_path: Path) -> None:
    cfg = quiet_config(tmp_path / "data")
    rig = make_rig(cfg, run_id=UUID(int=5))
    rig.start()
    await rig.wait_started()
    assert await rig.finish() == 0
    (run_dir,) = (tmp_path / "data" / "runs").iterdir()
    assert run_dir.name == f"20261129T203000Z_{UUID(int=5)}"
    meta = rig.run_json()
    assert meta["run_id"] == str(UUID(int=5)) and meta["pid"] == os.getpid()
    assert meta["started_at"].endswith("Z")
    assert meta["config"] == cfg.model_dump(mode="json")
    rows = rig.rows()
    assert len(rows) >= 2 and rows[0]["final"] is False
    assert rows[-1]["final"] is True and rows[-1]["stop_reason"] == "signal"


# 6
async def test_c6_one_hourly_row_and_log_line_with_the_published_change(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    data = tmp_path / "data"
    await seed_store(data, seed_events())
    snapshot_at_30_min: list[Any] = [*OPEN, Wait(1800), Recv(book_frame())]
    cfg = quiet_config(data)
    rig = make_rig(cfg, scripts=[snapshot_at_30_min, OPEN], gamma=empty_gamma(cfg, lambda: NOW))
    rig.start()
    await rig.wait_started()
    before = len(rig.rows())
    await rig.vt.advance(3600)
    await until(lambda: len(rig.rows()) > before, what="hourly row")
    await rig.vt.settle()
    rows = rig.rows()
    assert len(rows) == before + 1
    row = rows[-1]
    assert row["final"] is False
    assert row["published_per_hour"]["book.band_snapshot"] == 2  # the two books of the frame
    assert row["tokens_subscribed"] == 2  # the scripted CONNECTED
    measure = stage_lines(caplog.records, "measure:")
    assert len(measure) == len(rows)
    assert await rig.finish() == 0


# 6b
async def test_c6b_final_row_reports_the_last_live_feed_view_not_the_closed_one(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    await seed_store(data, seed_events())
    cfg = quiet_config(data)
    rig = make_rig(cfg, gamma=empty_gamma(cfg, lambda: NOW))
    rig.start()
    await rig.wait_started()
    assert await rig.finish() == 0
    final = rig.rows()[-1]
    assert final["final"] is True and final["stop_reason"] == "signal"
    assert final["tokens_subscribed"] == 2
    assert final["connections_open"] == 1


# 7
async def test_c7_runs_until_stopped_with_one_row_per_hour_for_48_hours(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    cfg = quiet_config(data, disk_check_interval=timedelta(minutes=10))
    rig = make_rig(cfg, gamma=empty_gamma(cfg, lambda: NOW))
    rig.start()
    await rig.wait_started()
    await rig.vt.advance(48 * 3600)
    await until(lambda: len(rig.rows()) >= 49, what="48 hourly rows")
    await rig.vt.settle()
    rows = rig.rows()
    assert len(rows) == 49 and not any(r["final"] for r in rows)  # startup + 48 hourly
    assert rig.task is not None and not rig.task.done()
    assert await rig.finish() == 0


# 8
async def test_c8_second_session_on_the_same_data_dir_is_refused_then_third_acquires(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    cfg = quiet_config(tmp_path / "data")
    first = make_rig(cfg, run_id=UUID(int=1))
    first.start()
    await first.wait_started()
    second = make_rig(cfg, run_id=UUID(int=2))
    assert await asyncio.wait_for(run_session(cfg, second.deps), GUARD) == 2
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any(str(os.getpid()) in m for m in errors)
    assert second.gamma.calls == [] and second.ws.attempts == 0
    assert await first.finish() == 0
    third = make_rig(cfg, run_id=UUID(int=3))
    third.start()
    await third.wait_started()
    assert await third.finish() == 0


# 9a
async def test_c9_unsupported_store_format_returns_2_publishes_nothing_and_frees_the_lock(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    await seed_store(data, [])
    con = sqlite3.connect(data / "events.sqlite")
    con.execute("UPDATE meta SET value = '99' WHERE key = 'store_format_version'")
    con.commit()
    con.close()
    rig = make_rig(quiet_config(data))
    rig.start()
    assert await rig.exit_code() == 2
    assert db_count(data) == 0
    assert rig.ws.attempts == 0 and rig.gamma.calls == []


# 9b
async def test_c9_marketdata_start_failure_stops_the_recorder_closes_the_store_returns_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Boom(MarketDataService):
        async def start(self) -> None:
            raise RuntimeError("scripted start failure")

    monkeypatch.setattr(runner, "MarketDataService", Boom)
    data = tmp_path / "data"
    rig = make_rig(quiet_config(data))
    rig.start()
    assert await rig.exit_code() == 1
    assert lock_is_free(data)
    assert db_count(data, "type='feed.status'") == 0
    await assert_clean(data)


# 10 (explicit): a stopped session leaves nothing behind, with the services never connected
async def test_c10_no_leaks_after_an_immediate_stop(tmp_path: Path) -> None:
    rig = make_rig(quiet_config(tmp_path / "data"))
    rig.stop.set()
    rig.start()
    assert await rig.exit_code() == 0


# 11 (RN4b criterion 7): the lock file is emptied on a clean exit
async def test_c11_lock_file_is_empty_after_a_clean_exit(tmp_path: Path) -> None:
    rig = make_rig(quiet_config(tmp_path / "data"))
    rig.start()
    await rig.wait_started()
    assert await rig.finish() == 0
    assert (tmp_path / "data" / "polymake.lock").read_bytes() == b""
