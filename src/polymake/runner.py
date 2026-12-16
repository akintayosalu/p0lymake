"""Phase 1 runner: the composition root (plan docs/plans/phase1-runner.md).

This top-level module wires components together, so the import guard exempts it.
So far it holds:

- RN1: ``RunnerConfig`` and ``load_config`` (TOML via ``tomllib``, ``config_version = 1``).
- RN2: ``configure_logging`` (one rotating file plus stderr, UTC, run id on every line).
- RN3: pure measurement functions (``fold_feed``, ``report_row``, ``format_line``); R2 of
  docs/plans/phase1-book-storage.md adds the book storage and market-data counters.
- RN4: ``SessionDeps`` and ``run_session`` (startup, monitor, faults and shutdown); R3 of
  docs/plans/phase1-book-storage.md adds book retention and the market-data ``Sample`` wiring.
- RN5: ``main``, the ``polymake`` console entry point (CLI and signals).

The runner reads no process settings from outside its config file, and the config has no
credential fields.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import os
import shutil
import signal
import sqlite3
import sys
import time
import tomllib
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, runtime_checkable
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from polymake.bus import InProcessBus
from polymake.contracts.bus import BackpressurePolicy, Subscription
from polymake.contracts.clock import Clock
from polymake.contracts.store import StoreFormatError
from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.gamma_client import GammaSource, HttpGammaClient
from polymake.discovery.rehydrate import rehydrate
from polymake.discovery.service import DiscoveryService
from polymake.events import (
    BandDelta,
    BandSnapshot,
    FeedStatus,
    FeedStatusKind,
    MarketDiscovered,
    MarketLifecycleChanged,
    UtcDatetime,
)
from polymake.events.feed import FeedReason
from polymake.events.primitives import ExactDecimal
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.service import MarketDataService
from polymake.marketdata.transport import WebsocketsTransport, WsTransport
from polymake.marketdata.universe import rehydrate_universe
from polymake.store.recorder import Recorder, RecorderConfig
from polymake.store.sqlite import SqliteEventStore

__all__ = [
    "ConfigError",
    "FeedView",
    "RunnerConfig",
    "Sample",
    "SessionDeps",
    "SystemClock",
    "configure_logging",
    "fold_feed",
    "format_line",
    "load_config",
    "main",
    "report_row",
    "run_session",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

# --------------------------------------------------------------------------- RN1 config


class ConfigError(ValueError):
    """The runner config could not be loaded. The message names the file and the field."""


_MIN_REPORT_INTERVAL = timedelta(minutes=1)
_MAX_REPORT_INTERVAL = timedelta(hours=1)
_MIN_RETENTION_INTERVAL = timedelta(minutes=1)
_MAX_RETENTION_INTERVAL = timedelta(days=1)
_MIN_BOOK_RETENTION = timedelta(days=1)


def _default_data_dir() -> Path:
    return Path.home() / "polymake-data"


class RunnerConfig(BaseModel):
    """Phase 1 runner config (RN1). There is deliberately no ``stop_after`` (RN7 B)."""

    model_config = _FROZEN

    config_version: Literal[1] = 1
    """Required in files (``load_config`` enforces it); defaulted for in-code construction."""
    data_dir: Path = Field(default_factory=_default_data_dir)
    """Store, logs, run reports and the lock file (RN1). ``~`` is expanded and a relative
    path is made absolute against the current directory. Never created here."""
    discovery: DiscoveryConfig = DiscoveryConfig()
    marketdata: MarketDataConfig = MarketDataConfig()
    recorder: RecorderConfig = RecorderConfig()
    log_level: Literal["DEBUG", "INFO", "WARNING"] = "INFO"
    log_max_bytes: int = Field(default=50 * 1024 * 1024, ge=1)
    log_backups: int = Field(default=10, ge=1)
    report_interval: timedelta = timedelta(hours=1)
    """Between 1 min and 1 h (RN5)."""
    disk_check_interval: timedelta = timedelta(seconds=60)
    """RN8."""
    min_free_disk_gb: Annotated[ExactDecimal, Field(ge=0, allow_inf_nan=False)] = Decimal(20)
    """RN8; 0 turns the guard off. Decimal or string only (``"20"`` in TOML)."""
    shutdown_timeout: timedelta = timedelta(seconds=60)
    """Applied per shutdown stage."""
    book_retention: timedelta | None = timedelta(days=30)
    """Book data older than this is deleted (OA6, BS11). ``None`` never runs retention
    (code only; TOML has no null). At least 1 day when set: a bare TOML number is seconds."""
    retention_interval: timedelta = timedelta(hours=1)
    """How often retention runs; between 1 min and 1 day (BS11)."""

    @field_validator("data_dir")
    @classmethod
    def _absolute_data_dir(cls, v: Path) -> Path:
        return v.expanduser().absolute()

    @field_validator("report_interval")
    @classmethod
    def _report_interval_range(cls, v: timedelta) -> timedelta:
        if not _MIN_REPORT_INTERVAL <= v <= _MAX_REPORT_INTERVAL:
            raise ValueError(
                f"must be between {_MIN_REPORT_INTERVAL} and {_MAX_REPORT_INTERVAL}, got {v}"
            )
        return v

    @field_validator("retention_interval")
    @classmethod
    def _retention_interval_range(cls, v: timedelta) -> timedelta:
        if not _MIN_RETENTION_INTERVAL <= v <= _MAX_RETENTION_INTERVAL:
            raise ValueError(
                f"must be between {_MIN_RETENTION_INTERVAL} and {_MAX_RETENTION_INTERVAL}, got {v}"
            )
        return v

    @field_validator("book_retention")
    @classmethod
    def _book_retention_floor(cls, v: timedelta | None) -> timedelta | None:
        if v is not None and v < _MIN_BOOK_RETENTION:
            raise ValueError(
                f'must be at least 1 day (for example "P30D"; a bare number means seconds), got {v}'
            )
        return v

    @field_validator("disk_check_interval", "shutdown_timeout")
    @classmethod
    def _positive(cls, v: timedelta) -> timedelta:
        if v <= timedelta(0):
            raise ValueError(f"must be > 0, got {v}")
        return v

    @model_validator(mode="after")
    def _disk_check_within_report(self) -> RunnerConfig:
        if self.disk_check_interval > self.report_interval:
            raise ValueError(
                f"disk_check_interval ({self.disk_check_interval}) must be <= "
                f"report_interval ({self.report_interval})"
            )
        return self


def load_config(path: Path | None) -> RunnerConfig:
    """Load a TOML runner config; ``None`` gives the defaults. Raises ``ConfigError``."""
    if path is None:
        return RunnerConfig()
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise ConfigError(f"{path}: cannot read config: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML: {e}") from e
    if "config_version" not in data:
        raise ConfigError(f"{path}: config_version is required (expected 1)")
    try:
        return RunnerConfig.model_validate(data)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or '<root>'}: {err['msg']}"
            for err in e.errors()
        )
        raise ConfigError(f"{path}: {problems}") from e


# --------------------------------------------------------------------------- RN2 logging

_NOISY_LOGGERS = ("httpx", "httpcore", "websockets")
_LOG_FILE = "polymake.log"


class _RunnerFileHandler(RotatingFileHandler):
    """Marks the runner's file handler so a second configure can find and replace it."""


class _RunnerStreamHandler(logging.StreamHandler[Any]):
    """Marks the runner's stderr handler so a second configure can find and replace it."""


def _remove_runner_handlers(root: logging.Logger) -> None:
    for h in list(root.handlers):
        if isinstance(h, _RunnerFileHandler | _RunnerStreamHandler):
            root.removeHandler(h)
            h.close()


def configure_logging(cfg: RunnerConfig, *, log_dir: Path, run_id: UUID) -> Callable[[], None]:
    """Log to ``log_dir/polymake.log`` (rotating) and stderr; return a teardown (RN2).

    Line format: ``<ISO-8601 UTC with ms>Z LEVEL logger run=<8 hex> message``. Idempotent:
    any handlers from an earlier call are replaced. ``log_dir`` must exist.
    """
    root = logging.getLogger()
    _remove_runner_handlers(root)
    formatter = logging.Formatter(
        f"%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s run={run_id.hex[:8]} %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime
    file_handler = _RunnerFileHandler(
        log_dir / _LOG_FILE,
        maxBytes=cfg.log_max_bytes,
        backupCount=cfg.log_backups,
        encoding="utf-8",
    )
    stream_handler = _RunnerStreamHandler(sys.stderr)
    for h in (file_handler, stream_handler):
        h.setFormatter(formatter)
        root.addHandler(h)
    previous_level = root.level
    root.setLevel(cfg.log_level)
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    def teardown() -> None:
        for h in (file_handler, stream_handler):
            root.removeHandler(h)
            h.close()
        root.setLevel(previous_level)

    return teardown


# --------------------------------------------------------------------------- RN3 measurement


class FeedView(BaseModel):
    """Market data's connection state as seen through its feed status events (RN3)."""

    model_config = _FROZEN

    connections: Mapping[str, frozenset[str]]
    stopped: bool
    last_error: str | None

    @property
    def tokens_subscribed(self) -> int:
        return len(frozenset[str]().union(*self.connections.values()))

    @property
    def connections_open(self) -> int:
        return len(self.connections)


def fold_feed(view: FeedView, event: FeedStatus) -> FeedView:
    """Apply one feed status to ``view`` and return the new view (``view`` is untouched)."""
    p = event.payload
    if p.kind is FeedStatusKind.STARTED:
        return FeedView(connections={}, stopped=False, last_error=None)
    if p.kind is FeedStatusKind.STOPPED:
        return FeedView(connections={}, stopped=True, last_error=view.last_error)
    cid = p.connection_id
    if cid is None or p.kind is FeedStatusKind.RESYNC_REQUESTED:
        return view
    conns = dict(view.connections)
    toks = frozenset(p.token_ids)
    last_error = view.last_error
    if p.kind is FeedStatusKind.CONNECTED:
        conns[cid] = toks
    elif p.kind is FeedStatusKind.SUBSCRIBED:
        conns[cid] = conns.get(cid, frozenset[str]()) | toks
    elif p.kind is FeedStatusKind.UNSUBSCRIBED:
        if cid in conns:
            conns[cid] = conns[cid] - toks
    else:  # DISCONNECTED
        conns.pop(cid, None)
        if p.reason is FeedReason.ERROR:
            last_error = p.detail
    return FeedView(connections=conns, stopped=view.stopped, last_error=last_error)


@runtime_checkable
class WrittenCounts(Protocol):
    """What the store wrote for one event type (the store's ``WrittenStats``)."""

    @property
    def events(self) -> int: ...

    @property
    def body_chars(self) -> int: ...

    @property
    def record_bytes(self) -> int: ...

    @property
    def level_rows(self) -> int: ...


_Count = Annotated[int, Field(ge=0)]
MirrorOutcome = Literal["ok", "violation"]


class Sample(BaseModel):
    """One point-in-time measurement taken by the monitor (RN3)."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    at: UtcDatetime
    db_bytes: _Count
    wal_bytes: _Count
    free_disk_bytes: _Count
    published_by_type: Mapping[str, _Count]
    """Market data's cumulative ``stats.events_by_type``."""
    written_by_type: Mapping[str, WrittenCounts]
    """The store's cumulative per-type write counters since open (ST2)."""
    tokens_subscribed: _Count
    connections_open: _Count
    marketdata_state: Literal["running", "stopped_fatal"]
    marketdata_fatal_detail: str | None
    recorder_failed: _Count
    recorder_abandoned: _Count
    bus_stalls: _Count
    feed_dropped: _Count
    resyncs_by_reason: Mapping[str, _Count] = Field(default_factory=dict[str, int])
    """Market data's cumulative resync requests by reason (R2)."""
    dropped_by_reason: Mapping[str, _Count] = Field(default_factory=dict[str, int])
    """Market data's cumulative dropped entries or frames by reason (R2)."""
    overflow_frames_dropped: _Count = 0
    overflow_trades_lost: _Count = 0
    inbound_overflows: _Count = 0
    mirror: Mapping[str, Mapping[MirrorOutcome, _Count]] = Field(
        default_factory=dict[str, Mapping[MirrorOutcome, int]]
    )
    """Cumulative mirror-check outcomes by market class: ``{class: {"ok": n, "violation": n}}``."""
    book_rows_deleted: _Count = 0
    """Book rows removed by retention since the run started (R2, R3). A lower bound: steps
    already committed by a run that later failed or was interrupted are not counted."""
    book_mismatch_at_seq: _Count = 0
    """Market data's cumulative books at the cursor that differed from the full book (R3)."""


_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_BAND_TYPES: frozenset[str] = frozenset(
    str(cls.model_fields["type"].default) for cls in (BandSnapshot, BandDelta)
)
_SHARE_PLACES = Decimal("0.0001")


def _micros(td: timedelta) -> Decimal:
    return Decimal(td // timedelta(microseconds=1))


def _scale(delta: int, elapsed: timedelta, per: timedelta) -> int:
    """``delta`` over ``elapsed``, expressed per ``per``, rounded half-even to an int."""
    exact = Decimal(delta) * _micros(per) / _micros(elapsed)
    return int(exact.to_integral_value(rounding=ROUND_HALF_EVEN))


def _rates(
    before: Mapping[str, int], after: Mapping[str, int], elapsed: timedelta
) -> dict[str, int | None]:
    """Per-hour rate per type. A counter that went down or vanished gives ``None``."""
    out: dict[str, int | None] = {}
    for t in sorted(set(before) | set(after)):
        old, new = before.get(t, 0), after.get(t)
        out[t] = None if new is None or new < old else _scale(new - old, elapsed, _HOUR)
    return out


def _store_bytes(s: Sample) -> int:
    return s.db_bytes + s.wal_bytes


def _growth_per_day(history: Sequence[Sample]) -> int | None:
    now = history[-1]
    ref = next((s for s in history if s.at >= now.at - _DAY), now)
    elapsed = now.at - ref.at
    if elapsed <= timedelta(0):
        return None
    return _scale(_store_bytes(now) - _store_bytes(ref), elapsed, _DAY)


_Field = Callable[[WrittenCounts], int]


def _events(w: WrittenCounts) -> int:
    return w.events


def _levels(w: WrittenCounts) -> int:
    return w.level_rows


def _bytes(w: WrittenCounts) -> int:
    return w.record_bytes


def _band_sum(written: Mapping[str, WrittenCounts], field: _Field) -> int:
    """Sum of ``field`` over the band book types (``book.band_snapshot``/``book.band_delta``)."""
    return sum(field(w) for t, w in written.items() if t in _BAND_TYPES)


def _book_share(written: Mapping[str, WrittenCounts]) -> str | None:
    """Band types' record bytes over all record bytes; ``None`` before anything is written."""
    total = sum(w.record_bytes for w in written.values())
    if total == 0:
        return None
    band = _band_sum(written, _bytes)
    share = (Decimal(band) / Decimal(total)).quantize(_SHARE_PLACES, rounding=ROUND_HALF_EVEN)
    return str(share)


def _book_rows_per_hour(
    prev: Mapping[str, WrittenCounts], now: Mapping[str, WrittenCounts], elapsed: timedelta
) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for key, field in (("book_event", _events), ("book_level", _levels)):
        old, new = _band_sum(prev, field), _band_sum(now, field)
        out[key] = None if new < old else _scale(new - old, elapsed, _HOUR)
    return out


def _book_bytes_per_day(
    prev: Mapping[str, WrittenCounts], now: Mapping[str, WrittenCounts], elapsed: timedelta
) -> int | None:
    old, new = _band_sum(prev, _bytes), _band_sum(now, _bytes)
    return None if new < old else _scale(new - old, elapsed, _DAY)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def report_row(
    history: Sequence[Sample], *, run_id: UUID, final: bool, stop_reason: str | None
) -> dict[str, Any]:
    """Build one JSON-safe report row from the samples so far (oldest first; RN3, RN5).

    Keys:

    - ``run_id``: the run's UUID as a string.
    - ``at``: time of the latest sample, ISO-8601 UTC ending in ``Z``.
    - ``final``: true for the row written at shutdown.
    - ``stop_reason``: why the run stopped (final row), else null.
    - ``store_bytes``: database plus WAL size in bytes.
    - ``wal_bytes``: WAL size in bytes.
    - ``free_disk_bytes``: free space on the data directory's volume.
    - ``growth_bytes_per_day``: store growth scaled to a day, measured from the oldest
      sample at or after the latest minus 24 h; null with no earlier sample in that window.
    - ``stored_per_hour``: rows written per hour by event type since the previous sample;
      null with one sample; a type's value is null if its counter went down.
    - ``published_per_hour``: market data's published events per hour by type, same rules.
    - ``book_rows_per_hour``: band book rows written per hour since the previous sample,
      ``{"book_event": n, "book_level": n}`` (band snapshot plus delta events, and their
      level rows); null with one sample; a value is null if its counter went down.
    - ``book_bytes_per_day``: band book record bytes written since the previous sample,
      scaled to a day; null with one sample or if the counter went down.
    - ``book_share``: band book record bytes over all written record bytes, a 4-place
      decimal string (half-even); null before anything is written.
    - ``resyncs_per_hour``: market data's resync requests per hour by reason (for example
      `seq_gap`); null with one sample; a reason's value is null if its counter went down.
    - ``md_dropped_per_hour``: market data's dropped entries per hour by reason (for
      example `out_of_band`, `duplicate_entry`, `unsequenced_entry`), same rules.
    - ``overflow_frames_dropped``: cumulative frames market data dropped on overflow.
    - ``overflow_trades_lost``: cumulative trades lost to those overflows.
    - ``inbound_overflows``: cumulative inbound queue overflows.
    - ``mirror``: cumulative mirror-check outcomes, `{class: {ok: n, violation: n}}`.
    - ``book_rows_deleted``: book events (with their levels) removed by retention
      since the run started; a lower bound, since steps already committed by a failed
      or interrupted run are not counted.
    - ``book_mismatch_at_seq``: cumulative sequenced books at a token's cursor that differed
      from its full book.
    - ``tokens_subscribed``: tokens across all open connections.
    - ``connections_open``: open market-data connections.
    - ``marketdata_state``: `running` or `stopped_fatal`.
    - ``marketdata_fatal_detail``: the fatal detail (MD12), else null.
    - ``recorder_failed``: events the recorder could not write (CF7).
    - ``recorder_abandoned``: events the recorder abandoned (CF7).
    - ``bus_stalls``: bus publish stalls.
    - ``feed_dropped``: dropped events on the runner's feed status subscription.
    """
    now = history[-1]
    stored: dict[str, int | None] | None = None
    published: dict[str, int | None] | None = None
    book_rows: dict[str, int | None] | None = None
    book_bytes: int | None = None
    resyncs: dict[str, int | None] | None = None
    md_dropped: dict[str, int | None] | None = None
    if len(history) >= 2:
        prev = history[-2]
        elapsed = now.at - prev.at
        if elapsed > timedelta(0):
            stored = _rates(
                {t: w.events for t, w in prev.written_by_type.items()},
                {t: w.events for t, w in now.written_by_type.items()},
                elapsed,
            )
            published = _rates(prev.published_by_type, now.published_by_type, elapsed)
            book_rows = _book_rows_per_hour(prev.written_by_type, now.written_by_type, elapsed)
            book_bytes = _book_bytes_per_day(prev.written_by_type, now.written_by_type, elapsed)
            resyncs = _rates(prev.resyncs_by_reason, now.resyncs_by_reason, elapsed)
            md_dropped = _rates(prev.dropped_by_reason, now.dropped_by_reason, elapsed)
    return {
        "run_id": str(run_id),
        "at": _iso_z(now.at),
        "final": final,
        "stop_reason": stop_reason,
        "store_bytes": _store_bytes(now),
        "wal_bytes": now.wal_bytes,
        "free_disk_bytes": now.free_disk_bytes,
        "growth_bytes_per_day": _growth_per_day(history),
        "stored_per_hour": stored,
        "published_per_hour": published,
        "book_rows_per_hour": book_rows,
        "book_bytes_per_day": book_bytes,
        "book_share": _book_share(now.written_by_type),
        "resyncs_per_hour": resyncs,
        "md_dropped_per_hour": md_dropped,
        "overflow_frames_dropped": now.overflow_frames_dropped,
        "overflow_trades_lost": now.overflow_trades_lost,
        "inbound_overflows": now.inbound_overflows,
        "mirror": {c: dict(sorted(o.items())) for c, o in sorted(now.mirror.items())},
        "book_rows_deleted": now.book_rows_deleted,
        "book_mismatch_at_seq": now.book_mismatch_at_seq,
        "tokens_subscribed": now.tokens_subscribed,
        "connections_open": now.connections_open,
        "marketdata_state": now.marketdata_state,
        "marketdata_fatal_detail": now.marketdata_fatal_detail,
        "recorder_failed": now.recorder_failed,
        "recorder_abandoned": now.recorder_abandoned,
        "bus_stalls": now.bus_stalls,
        "feed_dropped": now.feed_dropped,
    }


_BYTES_PER_GB = Decimal(10**9)


def _gb(n: int | None) -> str:
    return "n/a" if n is None else f"{Decimal(n) / _BYTES_PER_GB:.2f}GB"


def format_line(row: Mapping[str, Any]) -> str:
    """One-line INFO summary of a ``report_row`` row (RN3 criterion 8)."""
    stored: Mapping[str, int | None] = row["stored_per_hour"] or {}
    ranked = sorted(
        ((t, r) for t, r in stored.items() if r is not None), key=lambda tr: (-tr[1], tr[0])
    )
    top = ",".join(f"{t}:{r}/h" for t, r in ranked[:3]) or "n/a"
    growth = row["growth_bytes_per_day"]
    head = f"report final stop={row['stop_reason']}" if row["final"] else "report"
    return (
        f"{head} store={_gb(row['store_bytes'])} growth={_gb(growth)}/day top={top} "
        f"tokens={row['tokens_subscribed']} conns={row['connections_open']} "
        f"book_share={row['book_share'] or 'n/a'} free={_gb(row['free_disk_bytes'])} "
        f"md={row['marketdata_state']} rec_failed={row['recorder_failed']} "
        f"rec_abandoned={row['recorder_abandoned']} stalls={row['bus_stalls']} "
        f"feed_dropped={row['feed_dropped']}"
    )


# --------------------------------------------------------------------------- RN4 session

Sleep = Callable[[float], Awaitable[None]]
StopReason = Literal[
    "signal", "low_disk", "recorder_failed", "discovery_failed", "startup_failed", "runner_failed"
]
"""``stop_reason`` of the final row. The last two (not in the plan) cover a failed startup and
a dead monitor or feed watcher."""

_log = logging.getLogger(__name__)

_DB_FILE = "events.sqlite"
_LOCK_FILE = "polymake.lock"
_FEED_SUBSCRIPTION = "runner.feed"


class SystemClock:
    """Wall-clock UTC. Safe from any thread (the store reads it on its worker thread)."""

    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True, kw_only=True)
class SessionDeps:
    """What ``run_session`` needs from outside (RN4a). The caller owns and closes ``gamma``."""

    run_id: UUID
    clock: Clock
    gamma: GammaSource
    ws: WsTransport
    stop: asyncio.Event
    """Set by the caller (signal handler) to stop the session cleanly."""
    sleep: Sleep = asyncio.sleep
    """Drives the monitor, discovery and market-data timers. Shutdown never waits on it."""
    disk_free: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free
    """Free bytes on the volume of a path (RN8)."""


async def run_session(cfg: RunnerConfig, deps: SessionDeps) -> int:
    """Record until ``deps.stop`` is set or a fault occurs (RN4a, RN4b), in the plan's order.

    Returns 0 after a clean stop, 1 after any fault (including a shutdown stage that failed or
    timed out) and 2 when startup is refused (lock, disk, ``run.json`` or store).
    """
    lock_path = cfg.data_dir / _LOCK_FILE
    _log.info("startup: lock %s", lock_path)
    fd = _take_lock(lock_path)
    if fd is None:
        return 2
    try:
        prepared = await _prepare(cfg, deps)
        return 2 if prepared is None else await _Session(cfg, deps, *prepared).run()
    finally:
        _log.info("shutdown: lock released")
        _release_lock(fd)


def _take_lock(path: Path) -> int | None:
    """``flock`` the lock file and write our pid into it; None (fd closed) on any failure."""
    fd = -1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = os.read(fd, 32).decode("ascii", "replace").strip() or "unknown"
            _log.error("refusing to start: %s is held by pid %s", path, holder)
        else:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            return fd
    except OSError as e:
        _log.error("refusing to start: cannot take the lock %s: %s", path, e)
    if fd >= 0:
        os.close(fd)
    return None


def _release_lock(fd: int) -> None:
    """Empty the lock file (no stale pid), unlock and close."""
    try:
        os.ftruncate(fd, 0)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _low_disk(cfg: RunnerConfig, free: int) -> str | None:
    """RN8: a message if below ``min_free_disk_gb`` (GB = 10^9 bytes), else None; 0 is off."""
    if cfg.min_free_disk_gb > 0 and Decimal(free) < cfg.min_free_disk_gb * _BYTES_PER_GB:
        return (
            f"{_gb(free)} free on {cfg.data_dir} ({free} bytes), "
            f"below min_free_disk_gb={cfg.min_free_disk_gb} GB (RN8)"
        )
    return None


async def _prepare(cfg: RunnerConfig, deps: SessionDeps) -> tuple[Path, SqliteEventStore] | None:
    """Startup stages 2 to 4: disk check, ``run.json``, open the store. None means refused."""
    _log.info("startup: disk")
    try:
        free = deps.disk_free(cfg.data_dir)
    except Exception as e:
        _log.error("refusing to start: cannot read free disk space on %s: %s", cfg.data_dir, e)
        return None
    if (low := _low_disk(cfg, free)) is not None:
        _log.error("refusing to start: %s", low)
        return None
    _log.info("startup: run.json")
    started = deps.clock.now()
    run_dir = cfg.data_dir / "runs" / f"{started.astimezone(UTC):%Y%m%dT%H%M%SZ}_{deps.run_id}"
    meta = {
        "run_id": str(deps.run_id),
        "pid": os.getpid(),
        "started_at": _iso_z(started),
        "config": cfg.model_dump(mode="json"),
    }
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    except OSError as e:
        _log.error("refusing to start: cannot write %s: %s", run_dir / "run.json", e)
        return None
    _log.info("startup: store")
    db = cfg.data_dir / _DB_FILE
    try:
        store = await SqliteEventStore.open(db, clock=deps.clock)
    except (StoreFormatError, sqlite3.Error, OSError) as e:
        _log.error("refusing to start: cannot open the store %s: %s", db, e)
        return None
    return run_dir, store


def _file_size(path: Path) -> int:
    return path.stat().st_size if path.exists() else 0


async def _cancel_all(tasks: Iterable[asyncio.Task[Any] | None], timeout: float | None) -> int:
    """Cancel unfinished ``tasks``, wait (bounded), log errors; return the number cancelled."""
    tasks = [t for t in tasks if t is not None]
    pending = [t for t in tasks if not t.done()]
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.wait(pending, timeout=timeout)
    for t in tasks:
        if t.done() and not t.cancelled() and (exc := t.exception()) is not None:
            _log.error("task %s ended with an error: %r", t.get_name(), exc, exc_info=exc)
    return len(pending)


class _Session:
    """One session from the open store onward: services, monitor and shutdown."""

    def __init__(
        self, cfg: RunnerConfig, deps: SessionDeps, run_dir: Path, store: SqliteEventStore
    ) -> None:
        self.cfg, self.deps, self.run_dir, self.store = cfg, deps, run_dir, store
        self.bus = InProcessBus()
        # The recorder keeps real-time retry backoff (50 ms steps), not the injected sleep.
        self.recorder = Recorder(self.bus, store, cfg.recorder)
        self.feed: Subscription[FeedStatus] | None = None
        self.view = FeedView(connections={}, stopped=False, last_error=None)
        self.md: MarketDataService | None = None
        self.discovery: DiscoveryService | None = None
        self.feed_task: asyncio.Task[None] | None = None
        self.discovery_task: asyncio.Task[None] | None = None
        self.monitor_task: asyncio.Task[None] | None = None
        self.retention_task: asyncio.Task[None] | None = None
        self.book_rows_deleted = 0
        """Running total of ``delete_book_before`` results (feeds ``Sample.book_rows_deleted``)."""
        self.stopping = False
        """Set at shutdown; a retention run interrupted by it is not an error."""
        self.history: list[Sample] = []
        self.md_fatal: FeedStatus | None = None
        """MD12: the fatal ``STOPPED``, or the ``DISCONNECTED(ERROR)`` just before it."""
        self.fault = False
        self.timeout = cfg.shutdown_timeout.total_seconds()

    async def run(self) -> int:
        reason: StopReason
        try:
            await self._start()
        except Exception:
            _log.exception("startup failed; shutting down")
            self.fault = True
            reason = "startup_failed"
        else:
            reason = await self._wait_for_stop()
        await self._shutdown(reason)
        return 1 if self.fault else 0

    # --- startup (stages 5 to 10) ----------------------------------------------------------

    async def _start(self) -> None:
        cfg, deps, bus = self.cfg, self.deps, self.bus
        _log.info("startup: recorder")
        await self.recorder.start()
        _log.info("startup: rehydrate")
        since = deps.clock.now() - cfg.discovery.rehydrate_lookback
        replay = self.store.replay(start=since, types=[MarketDiscovered, MarketLifecycleChanged])
        past = [se.event async for se in replay]
        state, _ = rehydrate(past)
        universe, _ = rehydrate_universe(past)
        counts = (len(state.tracks), len(universe.markets), len(past))
        _log.info("rehydrate: discovery=%d marketdata=%d (events=%d)", *counts)
        _log.info("startup: feed subscription %s", _FEED_SUBSCRIPTION)
        # DROP_OLDEST: observability must never stall recording; STOPPED is always newest.
        self.feed = bus.subscribe(
            FeedStatus, name=_FEED_SUBSCRIPTION, policy=BackpressurePolicy.DROP_OLDEST
        )
        self.feed_task = asyncio.create_task(self._watch_feed(self.feed), name="feed watcher")
        _log.info("startup: marketdata")
        self.md = MarketDataService(
            bus,
            deps.clock,
            cfg.marketdata,
            deps.ws,
            universe=universe,
            sleep=deps.sleep,
            run_id=deps.run_id,
        )
        await self.md.start()
        _log.info("startup: discovery")
        self.discovery = DiscoveryService(deps.gamma, bus, deps.clock, cfg.discovery, state=state)
        self.discovery_task = asyncio.create_task(
            self.discovery.run(sleep=deps.sleep), name="discovery"
        )
        _log.info("startup: monitor")
        self._report(final=False, stop_reason=None)
        self.monitor_task = asyncio.create_task(self._monitor(), name="monitor")
        if cfg.book_retention is not None:
            _log.info(
                "startup: retention (book_retention=%s, every %s)",
                cfg.book_retention,
                cfg.retention_interval,
            )
            self.retention_task = asyncio.create_task(
                self._retention(cfg.book_retention), name="retention"
            )

    async def _watch_feed(self, feed: Subscription[FeedStatus]) -> None:
        """Fold market data's feed status into ``view``; detect the MD12 fatal stop (RN4).

        A ``STOPPED`` with a reason other than ``SHUTDOWN`` is fatal. Its detail is that of a
        ``DISCONNECTED(ERROR)`` published just before it, never an older transient error.
        """
        cause: FeedStatus | None = None
        """The previous event if it was a ``DISCONNECTED(ERROR)``."""
        async for event in feed:
            self.view = fold_feed(self.view, event)
            p = event.payload
            if p.kind is FeedStatusKind.STOPPED and p.reason is not FeedReason.SHUTDOWN:
                self.md_fatal, self.fault = cause or event, True
                _log.critical(
                    "MD12: market data stopped on a fatal error (detail=%s); "
                    "discovery keeps running and the exit code will be 1",
                    self.md_fatal.payload.detail,
                )
            error = p.kind is FeedStatusKind.DISCONNECTED and p.reason is FeedReason.ERROR
            cause = event if error else None

    # --- running ---------------------------------------------------------------------------

    async def _wait_for_stop(self) -> StopReason:
        assert self.discovery_task and self.monitor_task and self.feed_task
        discovery, monitor, feed = self.discovery_task, self.monitor_task, self.feed_task
        stop = asyncio.create_task(self.deps.stop.wait())
        recorder = asyncio.create_task(self.recorder.wait_finished())
        try:
            done, _ = await asyncio.wait(
                {stop, recorder, discovery, monitor, feed}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            await _cancel_all([stop, recorder], None)
        if done == {stop}:
            return "signal"
        self.fault = True
        if recorder in done:
            _log.critical("recorder stopped while the bus is open (CF7); shutting down")
            return "recorder_failed"
        ended = discovery if discovery in done else feed if feed in done else monitor
        exc = None if ended.cancelled() else ended.exception()
        if ended is monitor and exc is None:
            return "low_disk"  # the monitor logged it
        _log.critical("%s stopped: %r; shutting down", ended.get_name(), exc, exc_info=exc)
        return "discovery_failed" if ended is discovery else "runner_failed"

    async def _monitor(self) -> None:
        """Disk check every ``disk_check_interval``, a report row every ``report_interval``.

        Returns only when the disk guard fires (RN8).
        """
        cfg, deps = self.cfg, self.deps
        next_report = self.history[-1].at + cfg.report_interval
        while True:
            await deps.sleep(cfg.disk_check_interval.total_seconds())
            free = deps.disk_free(cfg.data_dir)
            if (low := _low_disk(cfg, free)) is not None:
                _log.critical("low disk: %s; shutting down", low)
                return
            now = deps.clock.now()
            if now >= next_report:
                self._report(final=False, stop_reason=None)
                while next_report <= now:
                    next_report += cfg.report_interval

    async def _retention(self, retention: timedelta) -> None:
        """Delete book data older than ``retention`` now and then every ``retention_interval``.

        A background task (R3): runs are sequential, so they never overlap, and each one
        shares the recorder's store worker step by step. Any failed run (clock, delete or
        logging) logs one ERROR and the next run tries again; the exit code is unaffected.
        A closed-store ``RuntimeError`` while shutting down ends the task quietly. A failed
        interval wait also logs one ERROR, and the next run starts at once (it awaits the
        store, so the event loop keeps turning).
        """
        cfg, deps = self.cfg, self.deps
        while True:
            try:
                await self._retention_run(retention)
            except Exception as e:
                if self.stopping and isinstance(e, RuntimeError):
                    _log.info("retention: interrupted by shutdown: %s", e)
                    return
                _log.error(
                    "retention failed; retrying in %s: %r", cfg.retention_interval, e, exc_info=e
                )
            try:
                await deps.sleep(cfg.retention_interval.total_seconds())
            except Exception as e:
                _log.error("retention: interval wait failed; running now: %r", e, exc_info=e)

    async def _retention_run(self, retention: timedelta) -> None:
        """One retention run: cutoff ``clock.now() - retention``, delete, count, log."""
        cutoff = self.deps.clock.now() - retention
        deleted = await self.store.delete_book_before(cutoff)
        self.book_rows_deleted += deleted
        _log.info("retention: deleted %d book events before %s", deleted, cutoff.isoformat())

    def _sample(self, view: FeedView | None = None) -> Sample:
        db = self.cfg.data_dir / _DB_FILE
        view = self.view if view is None else view
        md, rec, fatal = self.md, self.recorder, self.md_fatal
        stats = md.stats if md is not None else None
        # Copies throughout: the service mutates these dicts in place, and an aliased
        # sample would change with it (so rates between samples would read 0).
        return Sample(
            at=self.deps.clock.now(),
            db_bytes=_file_size(db),
            wal_bytes=_file_size(db.with_name(f"{_DB_FILE}-wal")),
            free_disk_bytes=self.deps.disk_free(self.cfg.data_dir),
            published_by_type=dict(md.stats.events_by_type) if md is not None else {},
            written_by_type=dict(self.store.written_by_type),
            tokens_subscribed=view.tokens_subscribed,
            connections_open=view.connections_open,
            marketdata_state="running" if fatal is None else "stopped_fatal",
            marketdata_fatal_detail=None if fatal is None else fatal.payload.detail,
            recorder_failed=rec.failed,
            recorder_abandoned=rec.abandoned,
            bus_stalls=self.bus.stalls,
            feed_dropped=self.feed.dropped if self.feed is not None else 0,
            resyncs_by_reason=dict(stats.resyncs_by_reason) if stats is not None else {},
            dropped_by_reason=dict(stats.dropped_by_reason) if stats is not None else {},
            overflow_frames_dropped=stats.overflow_frames_dropped if stats is not None else 0,
            overflow_trades_lost=stats.overflow_trades_lost if stats is not None else 0,
            inbound_overflows=stats.inbound_overflows if stats is not None else 0,
            mirror={c: dict(o) for c, o in stats.mirror.items()} if stats is not None else {},
            book_rows_deleted=self.book_rows_deleted,
            book_mismatch_at_seq=stats.book_mismatch_at_seq if stats is not None else 0,
        )

    def _report(
        self, *, final: bool, stop_reason: StopReason | None, view: FeedView | None = None
    ) -> None:
        """Take a sample, append a row to ``measure.jsonl`` and log it (RN5)."""
        history = self.history
        history.append(self._sample(view))
        # Growth looks back 24 h and rates need the previous sample; drop the rest.
        while len(history) > 2 and history[0].at < history[-1].at - _DAY:
            history.pop(0)
        row = report_row(history, run_id=self.deps.run_id, final=final, stop_reason=stop_reason)
        with (self.run_dir / "measure.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        _log.info("measure: %s", format_line(row))

    # --- shutdown --------------------------------------------------------------------------

    async def _stage(self, name: str, work: Awaitable[object]) -> None:
        """Await one shutdown step, bounded by ``shutdown_timeout``; never raises (RN4b)."""
        try:
            await asyncio.wait_for(work, self.timeout)
        except TimeoutError:
            self.fault = True
            _log.warning("shutdown: %s timed out after %.3gs", name, self.timeout)
        except Exception as e:
            self.fault = True
            _log.error("shutdown: %s failed: %s", name, e, exc_info=e)

    async def _stop_retention(self) -> None:
        """Cancel the retention task and wait for it (bounded); idempotent (R3)."""
        self.stopping = True
        task = self.retention_task
        if task is None or task.done():
            return
        await _cancel_all([task], self.timeout)
        if not task.done():
            self.fault = True
            _log.warning("shutdown: retention overran shutdown_timeout")

    async def _shutdown(self, reason: StopReason) -> None:
        """CF6 order. The final row and ``store.close()`` run even if this is cancelled.

        Retention is cancelled and awaited first (and again before the store closes)."""
        _log.info("stopping the session: stop_reason=%s", reason)
        live_view = self.view  # the final row reports the feed as it was, not as closed
        try:
            _log.info("shutdown: retention")
            await self._stop_retention()
            _log.info("shutdown: monitor")
            await _cancel_all([self.monitor_task], self.timeout)
            _log.info("shutdown: discovery")
            if self.discovery is not None:
                await self.discovery.stop(self.timeout)
            _log.info("shutdown: marketdata")
            if self.md is not None:
                await self._stage("marketdata.stop", self.md.stop())
            _log.info("shutdown: bus")
            await self.bus.close(drain=True)
            if self.feed_task is not None:
                # Bounded: the watcher ends once its (drop-oldest) queue is drained.
                await asyncio.wait({self.feed_task}, timeout=self.timeout)
            if await _cancel_all([self.feed_task, self.discovery_task], self.timeout):
                self.fault = True
                _log.warning("shutdown: cancelled tasks that overran shutdown_timeout")
            _log.info("shutdown: recorder")
            await self._stage("recorder.stop", self.recorder.stop())
        finally:
            _log.info("shutdown: final report")
            try:
                self._report(final=True, stop_reason=reason, view=live_view)
            except Exception:
                self.fault = True
                _log.exception("shutdown: final report failed")
            try:
                await self._stop_retention()  # a no-op unless the steps above were cancelled
            except Exception:
                self.fault = True
                _log.exception("shutdown: retention stop failed")
            _log.info("shutdown: store (duplicate_conflicts=%d)", self.store.duplicate_conflicts)
            try:
                await self.store.close()
            except Exception:
                self.fault = True
                _log.exception("shutdown: store close failed")


# --------------------------------------------------------------------------- RN5 entry point

_SIGNALS = (signal.SIGINT, signal.SIGTERM)
_FORCED_EXIT = 130


def main(argv: Sequence[str] | None = None) -> int:
    """The ``polymake`` command (RN5). Exit codes: 0, 1, 2 as ``run_session``; 130 forced."""
    parser = argparse.ArgumentParser(prog="polymake", description="Phase 1 record-only runner.")
    parser.add_argument("--config", type=Path, metavar="PATH", help="TOML runner config")
    parser.add_argument(
        "--check-config", action="store_true", help="print the effective config as JSON and exit"
    )
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"polymake: {e}", file=sys.stderr)
        return 2
    if args.check_config:
        print(cfg.model_dump_json(indent=2))
        return 0
    run_id = uuid4()
    log_dir = cfg.data_dir / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"polymake: cannot create {log_dir}: {e}", file=sys.stderr)
        return 2
    teardown = configure_logging(cfg, log_dir=log_dir, run_id=run_id)
    try:
        _log.info("polymake: pid=%d run_id=%s data_dir=%s", os.getpid(), run_id, cfg.data_dir)
        return asyncio.run(_run(cfg, run_id))
    finally:
        teardown()


async def _run(cfg: RunnerConfig, run_id: UUID) -> int:
    """Run one session under SIGINT/SIGTERM handlers; the caller-owned Gamma client closes last.

    The first signal sets ``stop``; a second cancels the session (its ``finally`` still closes
    the store) and gives 130 (RN11). The previous handlers are restored afterwards.
    """
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    async with HttpGammaClient(cfg.discovery) as gamma:
        deps = SessionDeps(
            run_id=run_id,
            clock=SystemClock(),
            gamma=gamma,
            ws=WebsocketsTransport(cfg.marketdata),
            stop=stop,
        )
        session = asyncio.create_task(run_session(cfg, deps), name="session")
        forced = False

        def on_signal(sig: signal.Signals) -> None:
            nonlocal forced
            if not stop.is_set():
                _log.warning("%s: stopping (send it again to force the exit)", sig.name)
                stop.set()
            elif not forced:
                _log.warning("%s again: forcing the exit; the store is still closed", sig.name)
                forced = True
                session.cancel()

        previous = {s: signal.getsignal(s) for s in _SIGNALS}
        for s in _SIGNALS:
            loop.add_signal_handler(s, on_signal, s)
        try:
            await asyncio.wait({session})
        finally:
            for s, handler in previous.items():
                loop.remove_signal_handler(s)
                if handler is not None:
                    signal.signal(s, handler)
        return _FORCED_EXIT if forced else session.result()


if __name__ == "__main__":
    raise SystemExit(main())
