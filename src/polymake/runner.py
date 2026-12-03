"""Phase 1 runner: the composition root (plan docs/plans/phase1-runner.md).

This top-level module wires components together, so the import guard exempts it.
So far it holds:

- RN1: ``RunnerConfig`` and ``load_config`` (TOML via ``tomllib``, ``config_version = 1``).
- RN2: ``configure_logging`` (one rotating file plus stderr, UTC, run id on every line).
- RN3: pure measurement functions (``fold_feed``, ``report_row``, ``format_line``).

The runner reads no process settings from outside its config file, and the config has no
credential fields.
"""

from __future__ import annotations

import logging
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from polymake.discovery.config import DiscoveryConfig
from polymake.events import FeedStatus, FeedStatusKind, UtcDatetime
from polymake.events.feed import FeedReason
from polymake.events.primitives import ExactDecimal
from polymake.marketdata.config import MarketDataConfig
from polymake.store.recorder import RecorderConfig

__all__ = [
    "ConfigError",
    "FeedView",
    "RunnerConfig",
    "Sample",
    "configure_logging",
    "fold_feed",
    "format_line",
    "load_config",
    "report_row",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

# --------------------------------------------------------------------------- RN1 config


class ConfigError(ValueError):
    """The runner config could not be loaded. The message names the file and the field."""


_MIN_REPORT_INTERVAL = timedelta(minutes=1)
_MAX_REPORT_INTERVAL = timedelta(hours=1)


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

    @field_validator("disk_check_interval", "shutdown_timeout")
    @classmethod
    def _positive(cls, v: timedelta) -> timedelta:
        if v <= timedelta(0):
            raise ValueError(f"must be > 0, got {v}")
        return v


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
    """Rows and body characters written for one event type (the store's ``WrittenStats``)."""

    @property
    def events(self) -> int: ...

    @property
    def body_chars(self) -> int: ...


_Count = Annotated[int, Field(ge=0)]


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
    raw_book_events: bool


_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_BOOK_TYPES = frozenset({"book.delta", "book.snapshot"})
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


def _book_body_share(written: Mapping[str, WrittenCounts]) -> str | None:
    total = sum(w.body_chars for w in written.values())
    if total == 0:
        return None
    book = sum(w.body_chars for t, w in written.items() if t in _BOOK_TYPES)
    return str((Decimal(book) / Decimal(total)).quantize(_SHARE_PLACES))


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
    - ``book_body_share``: share of written body characters that are `book.delta` or
      `book.snapshot`, a 4-place decimal string; null before anything is written.
    - ``tokens_subscribed``: tokens across all open connections.
    - ``connections_open``: open market-data connections.
    - ``marketdata_state``: `running` or `stopped_fatal`.
    - ``marketdata_fatal_detail``: the fatal detail (MD12), else null.
    - ``recorder_failed``: events the recorder could not write (CF7).
    - ``recorder_abandoned``: events the recorder abandoned (CF7).
    - ``bus_stalls``: bus publish stalls.
    - ``feed_dropped``: dropped events on the runner's feed status subscription.
    - ``raw_book_events``: whether raw book payloads are retained (MD9).
    """
    now = history[-1]
    stored: dict[str, int | None] | None = None
    published: dict[str, int | None] | None = None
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
        "book_body_share": _book_body_share(now.written_by_type),
        "tokens_subscribed": now.tokens_subscribed,
        "connections_open": now.connections_open,
        "marketdata_state": now.marketdata_state,
        "marketdata_fatal_detail": now.marketdata_fatal_detail,
        "recorder_failed": now.recorder_failed,
        "recorder_abandoned": now.recorder_abandoned,
        "bus_stalls": now.bus_stalls,
        "feed_dropped": now.feed_dropped,
        "raw_book_events": now.raw_book_events,
    }


def _gb(n: int | None) -> str:
    return "n/a" if n is None else f"{Decimal(n) / Decimal(10**9):.2f}GB"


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
        f"book_share={row['book_body_share'] or 'n/a'} free={_gb(row['free_disk_bytes'])} "
        f"md={row['marketdata_state']} rec_failed={row['recorder_failed']} "
        f"rec_abandoned={row['recorder_abandoned']} stalls={row['bus_stalls']} "
        f"feed_dropped={row['feed_dropped']} raw={row['raw_book_events']}"
    )
