"""The ``polymake-wallets`` command: a one-shot composition root (plan phase2-wallets, S10).

``fetch`` seeds wallets from the Data API and stores their new or changed positions;
``score`` folds the stored history and stores one ``SmartWalletSet`` per configured scorer.
The operator runs it daily and on demand (OP5); there is no scheduler and no bus. Events go
straight to the wallets store, its own file (OP1), and Phase 3 reads them by replay (CF-W1).

This top-level module is the only wallets code that imports ``store/`` (hard rule 4). It reads
no environment and the config has no credential fields. Exit codes: 0 ok, 1 if any wallet or
the run failed, 2 for a config error (then no store is opened and no request is sent).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
import tomllib
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from polymake.contracts.clock import Clock
from polymake.events.primitives import utc_now
from polymake.events.wallet import (
    ClosesResolved,
    SmartWalletSet,
    WalletPositionsFetched,
    WalletTradesFetched,
)
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.config import WalletsConfig
from polymake.wallets.data_api import HttpDataApiClient
from polymake.wallets.fetch import FetchReport, run_fetch
from polymake.wallets.history import fold
from polymake.wallets.score import score_all

__all__ = ["ConfigError", "load_config", "main"]

_log = logging.getLogger(__name__)

_CONFIG_VERSION = 1
_RECORDER_DB = "events.sqlite"
"""The recorder's store file name (``runner._DB_FILE``); never a wallets store (OP1)."""
_TOP = 20
_NOISY_LOGGERS = ("httpx", "httpcore")

Sleep = Callable[[float], Awaitable[None]]


class ConfigError(ValueError):
    """The wallets config could not be loaded. The message names the file and the field."""


class _SystemClock:
    def now(self) -> datetime:
        return utc_now()


def load_config(path: Path) -> WalletsConfig:
    """Load a TOML ``WalletsConfig``. ``config_version`` is optional; if set it must be int 1.

    A ``store_path`` that resolves to ``recording_store_path`` or to a file named
    ``events.sqlite`` (the recorder's store) is refused (OP1).
    """
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise ConfigError(f"{path}: cannot read config: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML: {e}") from e
    version = data.pop("config_version", _CONFIG_VERSION)
    if type(version) is not int or version != _CONFIG_VERSION:
        raise ConfigError(f"{path}: config_version must be {_CONFIG_VERSION}, got {version!r}")
    try:
        cfg = WalletsConfig.model_validate(data)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or '<root>'}: {err['msg']}"
            for err in e.errors()
        )
        raise ConfigError(f"{path}: {problems}") from e
    store = cfg.store_path.resolve()
    recording = None if cfg.recording_store_path is None else cfg.recording_store_path.resolve()
    if store == recording or store.name == _RECORDER_DB:
        raise ConfigError(f"{path}: store_path {store} must not be the recording store (OP1)")
    return cfg


def _as_of(text: str) -> datetime:
    try:
        at = datetime.fromisoformat(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 time: {text!r}") from e
    if at.tzinfo is None:
        raise argparse.ArgumentTypeError(f"needs a timezone (for example a trailing Z): {text!r}")
    return at.astimezone(UTC)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="polymake-wallets", description="Phase 2 wallets job.")
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch", help="seed wallets and store new or changed positions")
    fetch.add_argument("--config", type=Path, metavar="PATH", required=True)
    score = sub.add_parser("score", help="score the stored history")
    score.add_argument("--config", type=Path, metavar="PATH", required=True)
    score.add_argument("--as-of", type=_as_of, metavar="ISO8601Z", help="default: now")
    score.add_argument("--no-save", action="store_true", help="print only, store nothing")
    return parser


def format_report(report: FetchReport) -> str:
    leagues = " ".join(f"{k}={v}" for k, v in sorted(report.rows_by_league.items())) or "-"
    return (
        f"fetch: seeded={report.seeded} fetched={report.fetched} failed={report.failed} "
        f"capped={report.capped} requests={report.requests} new={report.new} "
        f"unchanged={report.unchanged} bad_rows={report.bad_rows}\n"
        f"new rows by league: {leagues}"
    )


def format_set(s: SmartWalletSet) -> str:
    p = s.payload
    lines = [
        f"{p.definition_id}@{p.version} as_of={p.as_of.isoformat()} "
        f"candidates={p.candidates} selected={len(p.wallets)}"
    ]
    lines += [
        f"  {w.wallet} score={w.score} n_markets={w.n_markets} capped={w.capped}"
        for w in p.wallets[:_TOP]
    ]
    return "\n".join(lines)


async def _fetch(
    cfg: WalletsConfig,
    store: SqliteEventStore,
    *,
    transport: Any,
    sleep: Sleep,
    clock: Clock,
) -> int:
    stored = [se.event async for se in store.replay(types=[WalletPositionsFetched])]
    async with HttpDataApiClient(transport=transport, sleep=sleep, clock=clock) as client:
        events, report = await run_fetch(
            client, stored, periods=cfg.seed_periods, top_n=cfg.seed_top_n, clock=clock
        )
    await store.append_many(events)
    print(format_report(report))
    return 1 if report.failed else 0


async def _score(
    cfg: WalletsConfig, store: SqliteEventStore, *, as_of: datetime | None, save: bool, clock: Clock
) -> int:
    types = [WalletPositionsFetched, WalletTradesFetched, ClosesResolved]
    history = fold([se.event async for se in store.replay(types=types)])
    sets = score_all(history, cfg, as_of=as_of, clock=clock)
    if save:
        await store.append_many(sets)
    print("\n\n".join(format_set(s) for s in sets))
    return 0


async def _run(
    args: argparse.Namespace, cfg: WalletsConfig, *, transport: Any, sleep: Sleep, clock: Clock
) -> int:
    _log.info("polymake-wallets %s: store %s", args.command, cfg.store_path.resolve())
    store = await SqliteEventStore.open(cfg.store_path, clock=clock)
    try:
        if args.command == "fetch":
            return await _fetch(cfg, store, transport=transport, sleep=sleep, clock=clock)
        return await _score(cfg, store, as_of=args.as_of, save=not args.no_save, clock=clock)
    finally:
        _log.info("store: duplicate_conflicts=%d", store.duplicate_conflicts)
        await store.close()


def _configure_logging() -> Callable[[], None]:
    """INFO and up to stderr, UTC timestamps; returns the teardown."""
    handler = logging.StreamHandler(sys.stderr)
    formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(name)s: %(message)s")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    def teardown() -> None:
        root.removeHandler(handler)
        root.setLevel(old_level)

    return teardown


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Any = None,
    clock: Clock | None = None,
    sleep: Sleep | None = None,
) -> int:
    """The ``polymake-wallets`` command. ``transport`` is an ``httpx.AsyncBaseTransport``
    (tests inject a mock; typed loosely because only ``wallets/`` may import httpx, S18.6)."""
    args = _parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"polymake-wallets: {e}", file=sys.stderr)
        return 2
    try:
        cfg.store_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"polymake-wallets: cannot create {cfg.store_path.parent}: {e}", file=sys.stderr)
        return 2
    teardown = _configure_logging()
    try:
        return asyncio.run(
            _run(
                args,
                cfg,
                transport=transport,
                sleep=asyncio.sleep if sleep is None else sleep,
                clock=_SystemClock() if clock is None else clock,
            )
        )
    except Exception:
        _log.exception("polymake-wallets %s failed", args.command)
        return 1
    finally:
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
