"""RN4b: faults (plan docs/plans/phase1-runner.md RN4b).

One test per criterion (criterion 6, no leaks, is asserted by ``Rig.exit_code`` in every test).
Assumed names are listed in ``session_helpers``. Two tests patch module attributes of
``polymake.runner``: ``SqliteEventStore`` (recorder trip: no other way to inject a store that
fails) and nothing else. Shutdown stage timeouts are driven by a task that advances the virtual
clock, so they work whether the runner times out on the injected sleep or on a real
``asyncio.wait_for``; ``shutdown_timeout`` is 50 ms so a real wait costs next to nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID

import pytest

import polymake.runner as runner
from polymake.bus import InProcessBus
from polymake.events import (
    Component,
    EventBase,
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
)
from polymake.marketdata.stats import MarketDataStats
from polymake.store.recorder import RecorderConfig
from polymake.store.sqlite import SqliteEventStore
from tests.discovery.service_helpers import (
    NOW,
    ScriptedGammaSource,
    expected_poll,
    fixture_listings,
)
from tests.marketdata.fakes import Recv
from tests.runner.session_helpers import (
    GB,
    GUARD,
    OPEN,
    SHUTDOWN_STAGES,
    Disk,
    Rig,
    assert_stage_order,
    bad_book_frame,
    db_count,
    feed_events,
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
CRITICAL = logging.CRITICAL


def cloned_listings(copies: int) -> tuple[Mapping[int, Mapping[str | None, str]], str]:
    """The S2 listings repeated ``copies`` times with distinct ids (a synthetic big poll)."""
    from polymake.discovery.config import DiscoveryConfig

    sports, listings = fixture_listings(DiscoveryConfig())

    def clone(text: str, k: int) -> str:
        s = re.sub(r"(0x[0-9a-f]{62})[0-9a-f]{2}", lambda m: m.group(1) + f"{k:02x}", text)
        s = re.sub(r'(\\"\d{10,76})\d{2}(?=\\")', lambda m: m.group(1) + f"{k:02d}", s)
        s = re.sub(r'("(?:id|gameId)": ?"?)(\d+)', lambda m: m.group(1) + m.group(2) + str(k), s)
        return re.sub(
            r'("(?:slug|ticker|usId|eventSlug)": ?"[a-z0-9-]+)"',
            lambda m: m.group(1) + f'-c{k}"',
            s,
        )

    def merged(text: str) -> str:
        base: dict[str, Any] = json.loads(text)
        events: list[Any] = list(base["events"])
        for k in range(1, copies):
            events += json.loads(clone(text, k))["events"]
        base["events"] = events
        return json.dumps(base)

    big = {tag: {cur: merged(txt) for cur, txt in pages.items()} for tag, pages in listings.items()}
    return big, sports


def critical_lines(records: Sequence[logging.LogRecord]) -> list[str]:
    return [r.getMessage() for r in records if r.levelno == CRITICAL]


# 1
async def test_c1_md12_fatal_keeps_discovery_running_and_exits_1(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    data = tmp_path / "data"
    await seed_store(data, seed_events())
    bad = [Recv(bad_book_frame()) for _ in range(6)]  # more than max_snapshot_retries (3)
    rig = make_rig(full_config(data), scripts=[[*OPEN, *bad], OPEN, OPEN])
    rig.gamma.listings = {}  # the first poll lists nothing
    rig.start()
    await until(lambda: any("MD12" in m for m in critical_lines(caplog.records)), what="MD12 line")
    await rig.wait_started()
    assert rig.task is not None and not rig.task.done()

    big, _ = cloned_listings(12)  # defaults are moneylines only (D1): 100 events a copy
    sports, _ = fixture_listings(full_config(data).discovery)
    flat = expected_poll(
        cfg=rig.cfg.discovery, listings=big, sports_text=sports, now=NOW + timedelta(hours=1)
    ).flat()
    assert len(flat) > 1100  # fixture sanity: enough to overflow a blocked 1024-slot queue
    rig.gamma.listings = big
    await rig.vt.advance(3600)
    await until(lambda: db_count(data, "type LIKE 'market.%'") >= 3 + 1100, what="discovery events")
    await rig.vt.advance(3600)
    await until(lambda: len(rig.rows()) >= 3, what="rows after the fault")
    await rig.vt.settle()
    rows = rig.rows()
    assert rows[-1]["marketdata_state"] == "stopped_fatal"
    assert rows[-1]["marketdata_fatal_detail"]
    assert rows[-1]["bus_stalls"] == 0
    await rig.vt.advance(1800)  # the final sample is later than the last hourly one
    assert await rig.finish() == 1

    md12 = [m for m in critical_lines(caplog.records) if "MD12" in m]
    assert len(md12) == 1
    feeds = [f.payload for _, f in feed_events(await read_events(data))]
    errors = [p for p in feeds if p.kind is K.DISCONNECTED and p.reason is FeedReason.ERROR]
    assert errors and errors[0].detail is not None and errors[0].detail in md12[0]
    stopped = [p for p in feeds if p.kind is K.STOPPED and p.run_id == rig.run_id]
    assert len(stopped) == 1  # no second STOPPED from the normal shutdown (S13b)
    final = rig.rows()[-1]
    assert final["final"] is True and final["stop_reason"] == "signal"
    assert final["published_per_hour"]  # stats are still readable after the fatal stop (S13c)


# 2
async def test_c2_recorder_trip_runs_the_full_shutdown_and_exits_1(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    class CappedStore(SqliteEventStore):
        """Stores the first 10 events; every later write fails."""

        stored: ClassVar[int] = 0

        async def append_many(self, events: Sequence[EventBase]) -> list[int]:
            if CappedStore.stored + len(events) > 10:
                raise OSError("scripted: disk full")
            seqs = await super().append_many(events)
            CappedStore.stored += len(events)
            return seqs

        async def append(self, event: EventBase) -> int:
            (seq,) = await self.append_many([event])
            return seq

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(runner, "SqliteEventStore", CappedStore)
    cfg = full_config(
        tmp_path / "data",
        recorder=RecorderConfig(
            max_attempts=1,
            max_consecutive_failures=1,
            # One failed event trips the recorder, so the trip does not depend on how many
            # events discovery publishes from the fixtures.
            max_failed_events=1,
        ),
    )
    rig = make_rig(cfg)
    rig.start()
    assert await rig.exit_code() == 1  # nobody set stop
    assert critical_lines(caplog.records)
    assert_stage_order(stage_lines(caplog.records, "shutdown:"), SHUTDOWN_STAGES)
    assert rig.rows()[-1]["final"] is True
    assert rig.rows()[-1]["stop_reason"] == "recorder_failed"


# 3
async def test_c3_discovery_config_error_stops_the_session_with_exit_1(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    cfg = full_config(tmp_path / "data")
    sports, listings = fixture_listings(cfg.discovery)
    missing = cfg.discovery.leagues[0].code
    kept = [s for s in json.loads(sports) if s["sport"] != missing]
    gamma = ScriptedGammaSource(sports_text=json.dumps(kept), listings=listings)
    rig = make_rig(cfg, gamma=gamma)
    rig.start()
    assert await rig.exit_code() == 1
    assert f"configured league codes missing from Gamma /sports: {missing}" in caplog.text
    assert rig.rows()[-1]["final"] is True
    assert rig.rows()[-1]["stop_reason"] == "discovery_failed"
    feeds = [f.payload.kind for _, f in feed_events(await read_events(cfg.data_dir))]
    assert feeds[0] is K.STARTED and feeds[-1] is K.STOPPED


# 4a
async def test_c4_startup_refuses_below_the_free_disk_threshold(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    data = tmp_path / "data"
    rig = make_rig(full_config(data), disk=Disk(2_800_000_000))
    rig.start()
    assert await rig.exit_code() == 2
    assert not (data / "events.sqlite").exists()
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("20" in m and re.search(r"2\.8|2\.6|2800000000", m) for m in errors), (
        f"threshold and free space missing from {errors}"
    )


# 4b
async def test_c4_low_disk_at_a_monitor_check_shuts_down_with_exit_1(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    rig = make_rig(quiet_config(tmp_path / "data"))
    rig.start()
    await rig.wait_started()
    rig.disk.free = 2 * GB
    await rig.vt.advance(rig.cfg.disk_check_interval.total_seconds())
    assert await rig.exit_code() == 1  # nobody set stop
    assert critical_lines(caplog.records)
    assert_stage_order(stage_lines(caplog.records, "shutdown:"), SHUTDOWN_STAGES)
    assert rig.rows()[-1]["final"] is True and rig.rows()[-1]["stop_reason"] == "low_disk"


# 4c
async def test_c4_a_zero_threshold_turns_the_guard_off(tmp_path: Path) -> None:
    rig = make_rig(quiet_config(tmp_path / "data", min_free_disk_gb=Decimal(0)), disk=Disk(0))
    rig.start()
    await rig.wait_started()
    await rig.vt.advance(600)
    assert rig.task is not None and not rig.task.done()
    assert await rig.finish() == 0


# 5
async def test_c5_a_hung_marketdata_stop_times_out_and_shutdown_continues(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    data = tmp_path / "data"
    await seed_store(data, seed_events())
    cfg = quiet_config(data, shutdown_timeout=timedelta(milliseconds=50))
    rig = make_rig(cfg)
    rig.ws.hang_first_close = True
    rig.start()
    await rig.wait_started()
    await until(lambda: rig.ws.live >= 1, what="a live connection")
    rig.stop.set()
    pump = asyncio.create_task(pump_clock(rig))
    try:
        # Criterion 6 is relaxed here (operator decision): a close that never returns may
        # leave market-data tasks behind, so only the lock is checked, not the task set.
        assert await rig.exit_code(check_tasks=False) == 1
    finally:
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("shutdown: marketdata.stop timed out" in m for m in warnings)
    assert_stage_order(stage_lines(caplog.records, "shutdown:"), SHUTDOWN_STAGES[3:])
    assert rig.rows()[-1]["final"] is True


async def pump_clock(rig: Rig) -> None:
    """Move the virtual clock so a wait on the injected sleep expires; never waits for real."""
    while True:
        await rig.vt.advance(rig.cfg.shutdown_timeout.total_seconds() * 2)
        await asyncio.sleep(0)


# 7a: a cancelled session still closes the store and writes the final row
async def test_c7_cancelling_the_session_during_shutdown_still_closes_the_store(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    class RecordingStore(SqliteEventStore):
        closes: ClassVar[int] = 0

        async def close(self) -> None:
            RecordingStore.closes += 1
            await super().close()

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(runner, "SqliteEventStore", RecordingStore)
    data = tmp_path / "data"
    await seed_store(data, seed_events())
    rig = make_rig(quiet_config(data))  # default 60 s stage timeout: the hung stop never ends
    rig.ws.hang_first_close = True
    rig.start()
    await rig.wait_started()
    await until(lambda: rig.ws.live >= 1, what="a live connection")
    rig.stop.set()
    await until(
        lambda: bool(stage_lines(caplog.records, "shutdown: marketdata")), what="slow stage"
    )
    assert rig.task is not None
    try:
        rig.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(rig.task, GUARD)
        assert RecordingStore.closes == 1
        assert rig.rows()[-1]["final"] is True
        assert lock_is_free(data)
    finally:  # a hung market-data close may leave tasks behind (relaxed criterion 6)
        others = asyncio.all_tasks() - {asyncio.current_task()}
        for t in others:
            t.cancel()
        await asyncio.wait(others, timeout=2) if others else None


# 7b
async def test_c7_disk_probe_error_at_startup_returns_2_and_frees_the_lock(
    tmp_path: Path,
) -> None:
    class BrokenDisk(Disk):
        def __call__(self, path: Path) -> int:
            raise OSError("scripted: no such volume")

    rig = make_rig(quiet_config(tmp_path / "data"), disk=BrokenDisk())
    rig.start()
    assert await rig.exit_code() == 2


# 7c
async def test_c7_md12_detail_is_never_an_older_transient_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FlakyThenFatal:
        """Publishes a transient DISCONNECTED(ERROR, 'old'), a reconnect, then a bare STOPPED."""

        def __init__(self, bus: Any, clock: Any, *_: Any, run_id: UUID, **__: Any) -> None:
            self.bus, self.clock, self.run_id = bus, clock, run_id
            self.stats = MarketDataStats(started_at=clock.now())

        async def _emit(self, kind: K, **kw: Any) -> None:
            payload = FeedStatusPayload(run_id=self.run_id, kind=kind, **kw)
            await self.bus.publish(
                FeedStatus(ts=self.clock.now(), source=Component.MARKETDATA, payload=payload)
            )

        async def start(self) -> None:
            tok, cid = ("tok-a",), "s0.c1"
            await self._emit(K.STARTED)
            await self._emit(K.CONNECTED, connection_id=cid, token_ids=tok)
            await self._emit(
                K.DISCONNECTED,
                connection_id=cid,
                token_ids=tok,
                reason=FeedReason.ERROR,
                detail="old",
            )
            await self._emit(K.CONNECTED, connection_id=cid, token_ids=tok)
            await self._emit(K.STOPPED)  # fatal, with no fresh DISCONNECTED(ERROR)

        async def stop(self) -> None:
            return None

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(runner, "MarketDataService", FlakyThenFatal)
    rig = make_rig(quiet_config(tmp_path / "data"))
    rig.start()
    await until(lambda: any("MD12" in m for m in critical_lines(caplog.records)), what="MD12")
    assert not any("old" in m for m in critical_lines(caplog.records) if "MD12" in m)
    await rig.vt.advance(3600)
    await until(lambda: len(rig.rows()) >= 2, what="hourly row")
    assert rig.rows()[-1]["marketdata_state"] == "stopped_fatal"
    assert rig.rows()[-1]["marketdata_fatal_detail"] in (None, "")
    assert await rig.finish() == 1


# 7d
async def test_c7_a_dead_feed_watcher_is_logged_and_the_session_exits_1(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    class DyingSubscription:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def __aiter__(self) -> DyingSubscription:
            return self

        async def __anext__(self) -> Any:
            raise RuntimeError("scripted feed watcher failure")

    class FeedBreakingBus(InProcessBus):
        def subscribe(self, *event_types: Any, name: str, **kw: Any) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride]
            sub = super().subscribe(*event_types, name=name, **kw)
            return DyingSubscription(sub) if name == "runner.feed" else sub

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(runner, "InProcessBus", FeedBreakingBus)
    rig = make_rig(quiet_config(tmp_path / "data"))
    rig.start()
    assert await rig.exit_code() == 1  # nobody set stop
    assert "scripted feed watcher failure" in caplog.text
    assert any(r.levelno >= logging.ERROR for r in caplog.records)
