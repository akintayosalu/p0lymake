"""The ``polymake-paper`` command: ``run`` trades on paper live, ``status`` prints the portfolios.

``status`` opens the store read-only, restores a ``PaperEngine`` from every stored event and
prints its status; nothing is written and no request is sent. Without a quote source the open
positions are valued at cost. ``run`` is the live loop in ``paper_run``; its store must be its
own file, never the wallets store or a recording ``events.sqlite``. Reads no environment.
Exit codes: 0 ok, 1 on failure, 2 for a config error or a refused start; 130 forced.

Plan: docs/plans/phase4-paper.md step P1.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Coroutine, Sequence
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from typing import Any

from polymake import wallets_cli
from polymake._cli import ConfigError, SystemClock, configure_stderr_logging, run_until_signalled
from polymake.contracts.clock import Clock
from polymake.contracts.venue import NoQuote
from polymake.discovery.gamma_client import GammaSource, HttpGammaClient
from polymake.marketdata.transport import WebsocketsTransport, WsTransport
from polymake.paper import build, file_kill_switch, format_status, status
from polymake.paper_config import PaperConfig, load_config
from polymake.paper_run import PaperDeps, Sleep, run_paper
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.data_api import HttpDataApiClient

__all__ = ["main"]

_PROG = "polymake-paper"
_RECORDER_DB = "events.sqlite"
_log = logging.getLogger(__name__)


class _NoQuotes:
    async def quote(self, token_id: str, at: datetime) -> NoQuote:
        return NoQuote("no_book")


async def _status(cfg: PaperConfig, clock: Clock) -> str:
    store = await SqliteEventStore.open_read_only(cfg.store_path, clock=clock)
    try:
        stored = [se async for se in store.replay()]
        # write order, not ts order: a smart set dispatched late keeps its older ts
        events = [se.event for se in sorted(stored, key=lambda se: se.seq)]
    finally:
        await store.close()
    engine = build(
        cfg, quotes=_NoQuotes(), clock=clock, kill_switch=file_kill_switch(cfg.kill_path)
    )
    await engine.restore(events)
    return format_status(status(engine))


def _wallets_store(cfg: PaperConfig, path: Path) -> Path:
    """The wallets store named by ``cfg.wallets_config``; refuses a ``store_path`` that is
    the wallets store, its recording store, or a file named ``events.sqlite``."""
    try:
        wallets = wallets_cli.load_config(cfg.wallets_config)
    except ConfigError as e:
        raise ConfigError(f"{path}: wallets_config: {e}") from e
    others = {wallets.store_path.resolve()}
    if wallets.recording_store_path is not None:
        others.add(wallets.recording_store_path.resolve())
    store = cfg.store_path.resolve()
    if store in others or store.name == _RECORDER_DB:
        raise ConfigError(f"{path}: store_path {store} must be its own file, not {sorted(others)}")
    return wallets.store_path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=_PROG, description="Paper trading (no real orders).")
    sub = parser.add_subparsers(dest="command", required=True)
    st = sub.add_parser("status", help="print the paper portfolios")
    st.add_argument("--config", type=Path, metavar="PATH", required=True)
    run = sub.add_parser("run", help="trade on paper live until SIGINT or SIGTERM")
    run.add_argument("--config", type=Path, metavar="PATH", required=True)
    run.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser


async def _run(
    cfg: PaperConfig,
    wallets_store: Path,
    *,
    clock: Clock,
    sleep: Sleep,
    gamma: GammaSource | None,
    ws: WsTransport | None,
    transport: Any,
) -> int:
    async with AsyncExitStack() as stack:
        if gamma is None:
            gamma = await stack.enter_async_context(HttpGammaClient(cfg.discovery))
        data_api = HttpDataApiClient(transport=transport, sleep=sleep, clock=clock)
        stack.push_async_callback(data_api.aclose)
        the_gamma = gamma
        the_ws = WebsocketsTransport(cfg.marketdata) if ws is None else ws

        def work(stop: asyncio.Event) -> Coroutine[Any, Any, int]:
            deps = PaperDeps(
                clock=clock, gamma=the_gamma, ws=the_ws, data_api=data_api, stop=stop, sleep=sleep
            )
            return run_paper(cfg, wallets_store, deps)

        return await run_until_signalled(work, _log)


def main(
    argv: Sequence[str] | None = None,
    *,
    clock: Clock | None = None,
    sleep: Sleep | None = None,
    gamma: GammaSource | None = None,
    ws: WsTransport | None = None,
    transport: Any = None,
) -> int:
    """``gamma``, ``ws`` and ``transport`` (an ``httpx.AsyncBaseTransport`` for the Data API,
    typed loosely) replace the network clients in tests."""
    args = _parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
        wallets_store = _wallets_store(cfg, args.config) if args.command == "run" else None
    except ConfigError as e:
        print(f"{_PROG}: {e}", file=sys.stderr)
        return 2
    the_clock = SystemClock() if clock is None else clock
    if wallets_store is None:
        if not cfg.store_path.is_file():
            print(f"{_PROG}: no paper store at {cfg.store_path}", file=sys.stderr)
            return 1
        teardown = configure_stderr_logging()
        try:
            text = asyncio.run(_status(cfg, the_clock))
        except Exception:
            _log.exception("%s status failed", _PROG)
            return 1
        finally:
            teardown()
        print(text, end="")
        return 0
    teardown = configure_stderr_logging(logging.DEBUG if args.verbose else logging.INFO)
    try:
        _log.info(
            "%s run (paper only): store %s; wallets store %s (read-only); followings: %s",
            _PROG,
            cfg.store_path,
            wallets_store,
            ", ".join(f.name for f in cfg.followings),
        )
        return asyncio.run(
            _run(
                cfg,
                wallets_store,
                clock=the_clock,
                sleep=asyncio.sleep if sleep is None else sleep,
                gamma=gamma,
                ws=ws,
                transport=transport,
            )
        )
    except Exception:
        _log.exception("%s run failed", _PROG)
        return 1
    finally:
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
