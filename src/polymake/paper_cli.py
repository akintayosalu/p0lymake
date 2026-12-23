"""The ``polymake-paper`` command. ``status`` prints the paper portfolios from the paper store.

``status`` opens the store read-only, restores a ``PaperEngine`` from every stored event and
prints its status; nothing is written and no request is sent. Without a quote source the open
positions are valued at cost. ``run`` (the live loop) is not built yet. Reads no environment.
Exit codes: 0 ok, 1 on failure, 2 for a config error or ``run``.

Plan: docs/plans/phase4-paper.md step P1.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from polymake._cli import ConfigError, SystemClock, configure_stderr_logging
from polymake.contracts.clock import Clock
from polymake.contracts.venue import NoQuote
from polymake.paper import build, file_kill_switch, format_status, status
from polymake.paper_config import PaperConfig, load_config
from polymake.store.sqlite import SqliteEventStore

__all__ = ["main"]

_PROG = "polymake-paper"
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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=_PROG, description="Paper trading (no real orders).")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("status", "print the paper portfolios"), ("run", "not implemented yet")):
        sub.add_parser(name, help=text).add_argument(
            "--config", type=Path, metavar="PATH", required=True
        )
    return parser


def main(argv: Sequence[str] | None = None, *, clock: Clock | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "run":
        print(f"{_PROG}: run is not implemented yet", file=sys.stderr)
        return 2
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"{_PROG}: {e}", file=sys.stderr)
        return 2
    if not cfg.store_path.is_file():
        print(f"{_PROG}: no paper store at {cfg.store_path}", file=sys.stderr)
        return 1
    teardown = configure_stderr_logging()
    try:
        text = asyncio.run(_status(cfg, SystemClock() if clock is None else clock))
    except Exception:
        _log.exception("%s status failed", _PROG)
        return 1
    finally:
        teardown()
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
