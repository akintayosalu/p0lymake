"""The ``polymake-wallets`` command: a one-shot composition root (plan phase2-wallets, S10).

``fetch`` seeds wallets from the Data API and stores their new or changed positions; with a
recording store (S11d) it also stores their trades and the kickoff prices of traded tokens.
Only rows in ``store_leagues`` are stored; ``fetch --full`` ignores the stored watermarks, to
backfill after widening it.
``score`` folds the stored history and stores one ``SmartWalletSet`` per configured scorer.
The operator runs it daily and on demand (OP5); there is no scheduler and no bus. Events go
straight to the wallets store, its own file (OP1), and Phase 3 reads them by replay (CF-W1).

This top-level module is the only wallets code that imports ``store/`` (hard rule 4). The
recording store is opened read-only (R4) and never written. It reads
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
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from polymake.contracts.clock import Clock
from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK, BandEvent
from polymake.events.feed import FeedStatus
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.primitives import Component, utc_now
from polymake.events.wallet import (
    ClosesResolved,
    ClosesResolvedPayload,
    SmartWalletSet,
    TokenClose,
    WalletPositionsFetched,
    WalletTrade,
    WalletTradesFetched,
)
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.closes import (
    LIVENESS_WINDOW,
    Kickoff,
    kickoffs_from,
    resolve_close,
    tokens_to_resolve,
)
from polymake.wallets.config import WalletsConfig
from polymake.wallets.data_api import DataApiSource, HttpDataApiClient
from polymake.wallets.fetch import FetchReport, run_fetch, run_fetch_trades
from polymake.wallets.history import History, fold
from polymake.wallets.score import score_all

__all__ = [
    "MAX_BOOK_AGE",
    "ConfigError",
    "SystemClock",
    "bands_before",
    "configure_logging",
    "latest_event_before",
    "load_config",
    "load_model",
    "main",
]

_log = logging.getLogger(__name__)

_CONFIG_VERSION = 1
_RECORDER_DB = "events.sqlite"
"""The recorder's store file name (``runner._DB_FILE``); never a wallets store (OP1)."""
_TOP = 20
_TOP_DROPPED = 5
_TRADES_FLOOR_SLACK = timedelta(days=1)
"""Trades are fetched from the earliest known kickoff minus this (S11a ``floor``)."""
MAX_BOOK_AGE = timedelta(days=29)
"""Books older than ``now`` minus this are never read: the recorder's 30-day book retention may
delete band rows during the read. Such kickoffs are resolved from trades only (sources 3 or 4)."""
_NOISY_LOGGERS = ("httpx", "httpcore")

Sleep = Callable[[float], Awaitable[None]]
_M = TypeVar("_M", bound=BaseModel)


class ConfigError(ValueError):
    """The wallets config could not be loaded. The message names the file and the field."""


class SystemClock:
    def now(self) -> datetime:
        return utc_now()


def load_model(path: Path, model: type[_M]) -> _M:
    """Load a TOML file into ``model``. ``config_version`` is optional; if set it must be int 1.
    Every problem raises ``ConfigError`` naming the file and the field."""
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
        return model.model_validate(data)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or '<root>'}: {err['msg']}"
            for err in e.errors()
        )
        raise ConfigError(f"{path}: {problems}") from e


def load_config(path: Path) -> WalletsConfig:
    """Load a TOML ``WalletsConfig`` (see ``load_model``).

    A ``store_path`` that resolves to ``recording_store_path`` or to a file named
    ``events.sqlite`` (the recorder's store) is refused (OP1).
    """
    cfg = load_model(path, WalletsConfig)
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
    fetch.add_argument(
        "--full", action="store_true", help="ignore stored watermarks (after widening leagues)"
    )
    score = sub.add_parser("score", help="score the stored history")
    score.add_argument("--config", type=Path, metavar="PATH", required=True)
    score.add_argument("--as-of", type=_as_of, metavar="ISO8601Z", help="default: now")
    score.add_argument("--no-save", action="store_true", help="print only, store nothing")
    return parser


def format_report(report: FetchReport, *, label: str = "fetch") -> str:
    """Counts of one fetch run; ``seeded`` is shown for the positions run (``fetch``) only."""
    leagues = " ".join(f"{k}={v}" for k, v in sorted(report.rows_by_league.items())) or "-"
    seeded = f"seeded={report.seeded} " if label == "fetch" else ""
    text = (
        f"{label}: {seeded}fetched={report.fetched} failed={report.failed} "
        f"capped={report.capped} requests={report.requests} new={report.new} "
        f"unchanged={report.unchanged} bad_rows={report.bad_rows}\n"
        f"new {'' if label == 'fetch' else label + ' '}rows by league: {leagues}"
    )
    dropped = Counter(report.dropped_by_league)
    if dropped:
        untagged = dropped.get("untagged", 0)
        leagues_n = len(dropped) - (1 if untagged else 0)
        top = " ".join(f"{k}={v}" for k, v in dropped.most_common(_TOP_DROPPED))
        text += (
            f"\noutside store_leagues: {dropped.total()} rows read and not stored this run "
            f"({leagues_n} leagues, {untagged} untagged rows); top: {top}"
        )
    return text


def format_closes(closes: Sequence[TokenClose]) -> str:
    by_source = Counter(c.source for c in closes)
    return "closes: " + (" ".join(f"{k}={v}" for k, v in sorted(by_source.items())) or "-")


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


async def _feed_and_alive(
    rec: SqliteEventStore, k: datetime
) -> tuple[list[FeedStatus], datetime | None]:
    """Feed statuses in ``[K - 2 h, K)`` and the latest events-table ``ts`` in
    ``[K - 5 min, K)``; shared by all tokens with kickoff ``K``."""
    feed = [
        se.event
        async for se in rec.replay(types=[FeedStatus], start=k - BAND_LOOKBACK, end=k)
        if isinstance(se.event, FeedStatus)
    ]
    return feed, await latest_event_before(rec, k)


async def latest_event_before(rec: SqliteEventStore, at: datetime) -> datetime | None:
    """The latest events-table ``ts`` in ``[at - 5 min, at)``, the liveness window: only
    "alive just before ``at``" matters, so earlier events are not read."""
    recent = [se.event.ts async for se in rec.replay(start=at - LIVENESS_WINDOW, end=at)]
    return max(recent, default=None)


async def bands_before(
    rec: SqliteEventStore,
    token_id: str,
    token_ids: Sequence[str],
    at: datetime,
    *,
    latest_event: datetime | None,
) -> tuple[list[BandEvent], list[BandEvent], datetime | None]:
    """The token's and its binary sibling's band events in ``[at - 2 h, at)``, and the
    recorder's liveness: the latest of ``latest_event`` and those band events' ``ts``.

    ``token_ids`` are the market's tokens; with other than one sibling the sibling band is
    empty. Liveness sees events-table rows plus these two tokens' band rows only (other
    tokens' band rows are not read): it can miss proof of life, never invent it.
    """
    start = at - BAND_LOOKBACK
    own = [e async for e in rec.read_book(token_id, start=start, end=at)]
    siblings = [t for t in token_ids if t != token_id]
    sibling = (
        [e async for e in rec.read_book(siblings[0], start=start, end=at)]
        if len(siblings) == 1
        else []
    )
    alive = [e.ts for e in (*own, *sibling)] + ([] if latest_event is None else [latest_event])
    return own, sibling, max(alive, default=None)


async def _resolve_closes(
    rec: SqliteEventStore,
    history: History,
    kickoffs: Mapping[str, Kickoff],
    by_token: Mapping[str, Sequence[WalletTrade]],
    *,
    now: datetime,
) -> list[TokenClose]:
    """Resolve the closes now due, reading the recording store around each kickoff (C6)."""
    kick_of = {t: k for k in kickoffs.values() for t in k.token_ids}
    per_kickoff: dict[datetime, tuple[list[FeedStatus], datetime | None]] = {}
    closes: list[TokenClose] = []
    for tok in tokens_to_resolve(history, kickoffs, now=now):
        kickoff = kick_of[tok]
        k = kickoff.kickoff_at
        trades = by_token.get(tok, [])
        if k < now - MAX_BOOK_AGE:
            # Books may be mid-deletion by retention: read none, so only trades can count.
            closes.append(
                resolve_close(
                    tok,
                    kickoff,
                    own_band=[],
                    sibling_band=[],
                    trades=trades,
                    feed_events=(),
                    recorder_alive_at=None,
                )
            )
            continue
        if k not in per_kickoff:
            per_kickoff[k] = await _feed_and_alive(rec, k)
        feed, latest = per_kickoff[k]
        own, sibling, alive = await bands_before(
            rec, tok, kickoff.token_ids, k, latest_event=latest
        )
        closes.append(
            resolve_close(
                tok,
                kickoff,
                own_band=own,
                sibling_band=sibling,
                trades=trades,
                feed_events=feed,
                recorder_alive_at=alive,
            )
        )
    return closes


async def _trades_and_closes(
    rec_path: Path,
    client: DataApiSource,
    store: SqliteEventStore,
    wallets: Sequence[str],
    stored: Sequence[EventBase],
    *,
    store_leagues: Sequence[str],
    full: bool,
    clock: Clock,
) -> bool:
    """Fetch trades from the earliest kickoff, store them, then resolve and store the closes
    now due (S11d). The recording store is opened read-only (R4). True if a wallet failed."""
    _log.info("recording store %s (read-only)", rec_path)
    rec = await SqliteEventStore.open_read_only(rec_path, clock=clock)
    try:
        market_types = [MarketDiscovered, MarketLifecycleChanged]
        kickoffs = kickoffs_from([se.event async for se in rec.replay(types=market_types)])
        if not kickoffs:
            _log.warning("recording store has no kickoffs: trades and closes skipped")
            return False
        floor = min(k.kickoff_at for k in kickoffs.values()) - _TRADES_FLOOR_SLACK
        trades, report = await run_fetch_trades(
            client,
            wallets,
            stored,
            floor=floor,
            clock=clock,
            store_leagues=store_leagues,
            full=full,
        )
        await store.append_many(trades)
        print(format_report(report, label="trades"))
        history = fold([*stored, *trades])
        by_token: defaultdict[str, list[WalletTrade]] = defaultdict(list)
        for t in (t for ts in history.trades.values() for t in ts):
            by_token[t.token_id].append(t)
        now = clock.now()
        closes = await _resolve_closes(rec, history, kickoffs, by_token, now=now)
        if closes:
            payload = ClosesResolvedPayload(closes=tuple(closes))
            await store.append(ClosesResolved(ts=now, source=Component.WALLETS, payload=payload))
        print(format_closes(closes))
        return bool(report.failed)
    finally:
        await rec.close()


async def _fetch(
    cfg: WalletsConfig,
    store: SqliteEventStore,
    *,
    full: bool,
    transport: Any,
    sleep: Sleep,
    clock: Clock,
) -> int:
    """Positions are stored first, then trades, then closes: a later failure (for example
    an unreadable recording store) never discards what was already fetched."""
    types = [WalletPositionsFetched, WalletTradesFetched, ClosesResolved]
    stored = [se.event async for se in store.replay(types=types)]
    rec_path = cfg.recording_store_path
    async with HttpDataApiClient(transport=transport, sleep=sleep, clock=clock) as client:
        events, report = await run_fetch(
            client,
            stored,
            periods=cfg.seed_periods,
            top_n=cfg.seed_top_n,
            clock=clock,
            store_leagues=cfg.store_leagues,
            full=full,
        )
        await store.append_many(events)
        print(format_report(report))
        failed = bool(report.failed)
        if rec_path is None or not rec_path.is_file():
            _log.warning("no recording store (%s): trades and closes skipped", rec_path)
            return 1 if failed else 0
        stored_wallets = (
            e.payload.wallet
            for e in stored
            if isinstance(e, WalletPositionsFetched | WalletTradesFetched)
        )
        wallets = list(dict.fromkeys([*(e.payload.wallet for e in events), *stored_wallets]))
        try:
            failed |= await _trades_and_closes(
                rec_path,
                client,
                store,
                wallets,
                stored,
                store_leagues=cfg.store_leagues,
                full=full,
                clock=clock,
            )
        except Exception:
            _log.exception("trades and closes failed; the positions are stored")
            failed = True
    return 1 if failed else 0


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
            return await _fetch(
                cfg, store, full=args.full, transport=transport, sleep=sleep, clock=clock
            )
        return await _score(cfg, store, as_of=args.as_of, save=not args.no_save, clock=clock)
    finally:
        _log.info("store: duplicate_conflicts=%d", store.duplicate_conflicts)
        await store.close()


def configure_logging() -> Callable[[], None]:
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
    teardown = configure_logging()
    try:
        return asyncio.run(
            _run(
                args,
                cfg,
                transport=transport,
                sleep=asyncio.sleep if sleep is None else sleep,
                clock=SystemClock() if clock is None else clock,
            )
        )
    except Exception:
        _log.exception("polymake-wallets %s failed", args.command)
        return 1
    finally:
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
