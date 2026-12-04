"""Shared rig for the RN4a/RN4b session tests (plan docs/plans/phase1-runner.md).

Assumed interface (``polymake.runner``), written from the plan:

- ``SessionDeps(run_id=, clock=, gamma=, ws=, sleep=, stop=, disk_free=)`` (keyword arguments)
- ``async run_session(cfg, deps) -> int``
- the module-level names ``SqliteEventStore`` and ``MarketDataService`` (patched by two tests)

Everything is offline: ``ScriptedGammaSource`` over the S2 Gamma fixtures, ``ScriptedWsTransport``
over frames of ``tests/fixtures/clob_ws/session_nba_ml.jsonl``, a real ``InProcessBus`` and a
``SqliteEventStore`` under ``tmp_path``. One ``VTime`` is the clock and the injected sleep, so
nothing waits for real. Real time is used only as a hang guard (``GUARD``, ``until``).
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from polymake.contracts.store import StoredEvent
from polymake.discovery.config import DiscoveryConfig
from polymake.events import FeedStatus, MarketInfo
from polymake.marketdata.config import MarketDataConfig
from polymake.runner import RunnerConfig, SessionDeps, run_session
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import StepClock
from tests.discovery.service_helpers import (
    NOW,
    ScriptedGammaSource,
    expected_poll,
    fixture_listings,
)
from tests.marketdata._universe_helpers import discovered, info, lifecycle
from tests.marketdata.fakes import AwaitSend, ScriptedWsTransport, Step, VTime
from tests.marketdata.ws_helpers import CAVS, HEAT, recv_data

GUARD = 60.0  # real-seconds hang guard; c6 spends ~10 s settling the virtual clock
GB = 10**9
OPEN: list[Step] = [AwaitSend(lambda s: s != "PING")]
"""A script that waits for the opening subscribe frame, then stays silent."""

STARTUP_STAGES = [
    r"lock",
    r"disk",
    r"run\.json",
    r"store",
    r"recorder",
    r"rehydrat|replay",
    r"feed",
    r"marketdata|market data",
    r"discovery",
    r"monitor",
]
SHUTDOWN_STAGES = [
    r"monitor",
    r"discovery",
    r"marketdata|market data",
    r"bus",
    r"recorder",
    r"report|final",
    r"store",
    r"gamma|lock",
]


def book_frame() -> str:
    """The recorded opening array of the fixture session: books for HEAT and CAVS."""
    return recv_data("session_nba_ml.jsonl")[0]


def bad_book_frame() -> str:
    """A real HEAT book with an out-of-range bid: a parse error for the token (MD12 input)."""
    elems = cast("list[dict[str, Any]]", json.loads(book_frame()))
    elem = next(e for e in elems if e["asset_id"] == HEAT)
    elem["bids"] = [{"price": "1.5", "size": "10"}]
    return json.dumps(elem)


def seed_events(*, ts_offset: timedelta = timedelta(hours=-1)) -> list[Any]:
    """The fixture market (real token ids) as discovered and then WATCHING, far from kickoff."""
    elem = cast("list[dict[str, Any]]", json.loads(book_frame()))[0]
    base = info("m1", tokens=(HEAT, CAVS))
    market: MarketInfo = base.model_copy(
        update={
            "condition_id": elem["market"],
            "league": None,
            "game_start_at": NOW + timedelta(days=40),
        }
    )
    ts = NOW + ts_offset
    return [
        discovered(market, ts=ts),
        lifecycle("m1", from_state=None, to_state="discovered", ts=ts),
        lifecycle("m1", from_state="discovered", to_state="watching", ts=ts),
    ]


async def seed_store(data_dir: Path, events: Sequence[Any]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    store = await SqliteEventStore.open(data_dir / "events.sqlite", clock=StepClock(NOW))
    try:
        await store.append_many(list(events))
    finally:
        await store.close()


def quiet_config(data_dir: Path, **kw: Any) -> RunnerConfig:
    """No discovery poll and no market-data timers inside two virtual days."""
    return RunnerConfig(
        data_dir=data_dir,
        discovery=DiscoveryConfig(poll_interval=timedelta(days=30)),
        marketdata=MarketDataConfig(
            ping_interval=timedelta(days=2),
            pong_timeout=timedelta(days=3),
            snapshot_timeout=timedelta(days=3),
        ),
        **kw,
    )


def full_config(data_dir: Path, **kw: Any) -> RunnerConfig:
    return RunnerConfig(data_dir=data_dir, **kw)


def fixture_count(listings: Any = None, *, now: Any = NOW) -> int:
    cfg = DiscoveryConfig()
    sports, fixtures = fixture_listings(cfg)
    return len(
        expected_poll(
            cfg=cfg,
            listings=fixtures if listings is None else listings,
            sports_text=sports,
            now=now,
        ).order
    )


class Disk:
    """The injected ``disk_free`` probe."""

    def __init__(self, free: int = 100 * GB) -> None:
        self.free = free
        self.calls: list[Path] = []

    def __call__(self, path: Path) -> int:
        self.calls.append(path)
        return self.free


def db_count(data_dir: Path, where: str = "1=1") -> int:
    """Rows of the store seen through a separate read-only connection (0 until it exists)."""
    path = data_dir / "events.sqlite"
    if not path.exists():
        return 0
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = con.execute(f"SELECT count(*) FROM events WHERE {where}").fetchone()
        return int(row[0])
    except sqlite3.OperationalError:
        return 0
    finally:
        con.close()


async def until(pred: Callable[[], bool], *, what: str = "condition") -> None:
    deadline = time.monotonic() + GUARD
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError(f"hang guard: {what} not reached")
        await asyncio.sleep(0)


async def read_events(data_dir: Path) -> list[StoredEvent]:
    store = await SqliteEventStore.open(data_dir / "events.sqlite", clock=StepClock(NOW))
    try:
        return [se async for se in store.replay()]
    finally:
        await store.close()


def feed_events(events: Sequence[StoredEvent]) -> list[tuple[int, FeedStatus]]:
    return [(e.seq, e.event) for e in events if isinstance(e.event, FeedStatus)]


@dataclass
class Rig:
    cfg: RunnerConfig
    deps: SessionDeps
    vt: VTime
    gamma: ScriptedGammaSource
    ws: ScriptedWsTransport
    stop: asyncio.Event
    disk: Disk
    run_id: UUID
    task: asyncio.Task[int] | None = field(default=None)

    @property
    def data_dir(self) -> Path:
        return self.cfg.data_dir

    def start(self) -> None:
        self.task = asyncio.create_task(run_session(self.cfg, self.deps))

    def rows(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.data_dir.glob(f"runs/*_{self.run_id}/measure.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    out.append(cast("dict[str, Any]", json.loads(line)))
        return out

    def run_json(self) -> dict[str, Any]:
        (p,) = self.data_dir.glob(f"runs/*_{self.run_id}/run.json")
        return cast("dict[str, Any]", json.loads(p.read_text(encoding="utf-8")))

    async def wait_started(self) -> None:
        """Until the startup row exists, i.e. the services are up and the monitor is next."""
        await until(lambda: len(self.rows()) >= 1, what="startup row")
        await self.vt.settle()

    async def exit_code(self, *, check_tasks: bool = True) -> int:
        assert self.task is not None
        done, _ = await asyncio.wait({self.task}, timeout=GUARD)  # never hangs on a stuck task
        if not done:
            others = asyncio.all_tasks() - {asyncio.current_task()}
            for t in others:
                t.cancel()
            await asyncio.wait(others, timeout=2)
            raise AssertionError("hang guard: the session did not exit")
        code = self.task.result()
        if check_tasks:
            await assert_clean(self.data_dir)
        else:
            assert lock_is_free(self.data_dir)
        return code

    async def finish(self) -> int:
        self.stop.set()
        return await self.exit_code()


def make_rig(
    cfg: RunnerConfig,
    *,
    scripts: Sequence[Sequence[Step]] | None = None,
    gamma: ScriptedGammaSource | None = None,
    disk: Disk | None = None,
    run_id: UUID | None = None,
) -> Rig:
    vt = VTime(NOW)
    vt.auto = False
    ws = ScriptedWsTransport(scripts if scripts is not None else [OPEN, OPEN, OPEN], vt)
    if gamma is None:
        sports, listings = fixture_listings(cfg.discovery)
        gamma = ScriptedGammaSource(sports_text=sports, listings=listings, stamp=vt.now)
    the_disk = disk if disk is not None else Disk()
    rid = run_id if run_id is not None else UUID(int=0xA11CE)
    stop = asyncio.Event()
    deps = SessionDeps(
        run_id=rid,
        clock=vt,
        gamma=gamma,
        ws=ws,
        sleep=vt.sleep,
        stop=stop,
        disk_free=the_disk,
    )
    return Rig(cfg, deps, vt, gamma, ws, stop, the_disk, rid)


def empty_gamma(cfg: RunnerConfig, vt_now: Callable[[], Any]) -> ScriptedGammaSource:
    """A Gamma that lists every configured league (so no config error) with no events."""
    sports, _ = fixture_listings(cfg.discovery)
    return ScriptedGammaSource(sports_text=sports, listings={}, stamp=vt_now)


def lock_is_free(data_dir: Path) -> bool:
    fd = os.open(data_dir / "polymake.lock", os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


async def assert_clean(data_dir: Path) -> None:
    """RN4a criterion 10: no leaked task and the lock released."""
    for _ in range(5):
        await asyncio.sleep(0)
    assert asyncio.all_tasks() == {asyncio.current_task()}
    assert lock_is_free(data_dir)


def stage_lines(records: Sequence[logging.LogRecord], prefix: str) -> list[str]:
    return [m for r in records if (m := r.getMessage()).startswith(prefix)]


def assert_stage_order(lines: Sequence[str], keywords: Sequence[str]) -> None:
    """Each keyword matches a line after the line matched by the previous keyword."""
    at = -1
    for kw in keywords:
        nxt = next((i for i in range(at + 1, len(lines)) if re.search(kw, lines[i], re.I)), None)
        assert nxt is not None, f"no stage line for {kw!r} after index {at} in {list(lines)}"
        at = nxt
