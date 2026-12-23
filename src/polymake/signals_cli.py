"""The ``polymake-signals`` command. ``shadow`` runs the signal engine live and places no orders.

Each cycle polls the followed wallets for new trades through one shared ``HttpDataApiClient``,
so its pacing is global. It hands each order to the ``SignalEngine`` and appends every
``WalletTradeSeen`` and ``SmartFlowSignal`` to the command's own store. Every 10 min it re-reads
smart sets (CF-W1) from the wallets store and market events from the recording store,
incrementally by ``seq``. Both stores are opened read-only. The root calls ``engine.handle``
directly through the ``EventHandler`` contract, as the replay driver does, rather than going
through an ``InProcessBus``: the engine is the only handler and the store the only sink.

The polled wallets are every member of the latest stored set of each followed set. A
wallet's first poll starts ``start_lookback`` before it joined the polled wallets. Orders from
polls before a wallet's first successful one are stored and evaluated but left out of the lag
figures. At startup the engine is fed the store's own ``WalletTradeSeen`` events (outputs
discarded) to restore rule state; a polled order whose deterministic ``event_id`` is already
stored is dropped, so a restart never stores or evaluates an order twice. Followings use the
backtest's ``FollowingConfig``. The command has no venue and reads no environment. Exit codes:
0 ok, 1 on failure, 2 for a config error (then no store is opened and no request is sent) or a
refused startup.

Plan: docs/plans/phase3-signals.md step L2.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from polymake import wallets_cli
from polymake._cli import (
    ConfigError,
    SystemClock,
    configure_stderr_logging,
    load_model,
    release_lock,
    run_until_signalled,
    take_lock,
)
from polymake.backtest.config import FollowingConfig, Ref, check_followings
from polymake.contracts.clock import Clock
from polymake.contracts.plugins import PluginRef
from polymake.contracts.store import StoreFormatError
from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.signal import WalletTradeSeen
from polymake.events.wallet import SmartWalletSet
from polymake.signals.engine import Following, SignalEngine
from polymake.signals.rules import REGISTRY as RULES
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.data_api import DataApiSource, HttpDataApiClient
from polymake.wallets.poll import TradePoller
from polymake.wallets.scorers import REGISTRY as SCORERS

__all__ = [
    "MIN_CYCLE",
    "REFRESH_EVERY",
    "REPORT_EVERY",
    "SignalsConfig",
    "load_config",
    "main",
]

_log = logging.getLogger(__name__)

MIN_CYCLE = timedelta(seconds=15)
REFRESH_EVERY = timedelta(minutes=10)
REPORT_EVERY = timedelta(hours=1)
_RECORDER_DB = "events.sqlite"
_FROZEN = ConfigDict(frozen=True, extra="forbid")

Sleep = Callable[[float], Awaitable[None]]


def _following(f: FollowingConfig) -> Following:
    rule = PluginRef(kind="signal_rule", **f.rule.model_dump())
    return Following(
        rule=rule,
        set_key=(f.set.definition_id, f.set.version),
        max_rank=f.max_rank,
        name=f.name,
    )


def _label(ref: Ref) -> str:
    return f"{ref.definition_id}@{ref.version}"


class SignalsConfig(BaseModel):
    model_config = _FROZEN

    wallets_config: Path
    """The wallets job's TOML; its ``store_path`` is the wallets store read here."""
    recording_store_path: Path
    store_path: Path
    """This command's own store; never the wallets or the recording store."""
    followings: tuple[FollowingConfig, ...] = Field(min_length=1)
    start_lookback: timedelta = timedelta(minutes=15)
    """How far back a wallet's first poll starts."""

    @field_validator("wallets_config", "recording_store_path", "store_path")
    @classmethod
    def _absolute_path(cls, v: Path) -> Path:
        return v.expanduser().absolute()

    _followings = field_validator("followings")(check_followings)

    @field_validator("start_lookback")
    @classmethod
    def _positive(cls, v: timedelta) -> timedelta:
        if v <= timedelta(0):
            raise ValueError("start_lookback must be positive")
        return v


def load_config(path: Path) -> SignalsConfig:
    """Load the TOML ``SignalsConfig`` (the backtest's loader) and check every rule and scorer
    ref against its registry."""
    cfg = load_model(path, SignalsConfig)
    for f in cfg.followings:
        if (f.rule.definition_id, f.rule.version) not in RULES:
            raise ConfigError(f"{path}: {f.name}: unknown signal rule {_label(f.rule)}")
        if (f.set.definition_id, f.set.version) not in SCORERS:
            raise ConfigError(f"{path}: {f.name}: unknown wallet scorer {_label(f.set)}")
    return cfg


def _wallets_store(cfg: SignalsConfig, path: Path) -> Path:
    """The wallets store named by ``cfg.wallets_config``; refuses a ``store_path`` that is
    the wallets store, a recording store, or a file named ``events.sqlite``."""
    try:
        wallets = wallets_cli.load_config(cfg.wallets_config)
    except ConfigError as e:
        raise ConfigError(f"{path}: wallets_config: {e}") from e
    others = {wallets.store_path.resolve(), cfg.recording_store_path.resolve()}
    if wallets.recording_store_path is not None:
        others.add(wallets.recording_store_path.resolve())
    store = cfg.store_path.resolve()
    if store in others or store.name == _RECORDER_DB:
        raise ConfigError(f"{path}: store_path {store} must be its own file, not {sorted(others)}")
    return wallets.store_path


def _percentile(ordered: Sequence[timedelta], pct: int) -> timedelta | None:
    """Nearest-rank percentile of an ascending sequence; None if empty."""
    if not ordered:
        return None
    return ordered[max(math.ceil(pct * len(ordered) / 100) - 1, 0)]


def _secs(value: timedelta | None) -> str:
    return "-" if value is None else f"{value.total_seconds():.0f}s"


@dataclass
class _Window:
    """Since the last report."""

    orders: int = 0
    lags: list[timedelta] = field(default_factory=list[timedelta])
    """``seen_at - at`` of orders past each wallet's first poll."""


class _Shadow:
    def __init__(
        self,
        cfg: SignalsConfig,
        *,
        source: DataApiSource,
        wallets: SqliteEventStore,
        recording: SqliteEventStore,
        signals: SqliteEventStore,
        clock: Clock,
    ) -> None:
        self._cfg, self._source, self._clock = cfg, source, clock
        self._wallets, self._recording, self._signals = wallets, recording, signals
        self._names = {_following(f): f.name for f in cfg.followings}
        self.engine = SignalEngine(self._names)
        self._keys = {f.set_key for f in self._names}
        self._latest: dict[tuple[str, str], SmartWalletSet] = {}
        self._wallets_seq = 0
        self._recording_seq = 0
        self._poller_of: dict[str, TradePoller] = {}
        self._pollers: list[TradePoller] = []
        self._fresh: set[str] = set()
        """Wallets without a successful poll yet."""
        self._stored: set[UUID] = set()
        """``event_id`` of every order in the signals store."""
        self._window = _Window()
        self._signal_base = dict.fromkeys(self._names, 0)
        self._poll_base = (0, 0, 0)
        self._next_refresh = clock.now() + REFRESH_EVERY
        self._next_report = clock.now() + REPORT_EVERY

    async def refresh(self) -> None:
        sets = markets = 0
        async for se in self._wallets.replay(types=[SmartWalletSet], after_seq=self._wallets_seq):
            self._wallets_seq = max(self._wallets_seq, se.seq)
            s = se.event
            if not isinstance(s, SmartWalletSet):
                continue
            key = (s.payload.definition_id, s.payload.version)
            if key not in self._keys:
                continue
            await self.engine.handle(s)
            sets += 1
            latest = self._latest.get(key)
            if latest is None or s.payload.as_of >= latest.payload.as_of:
                self._latest[key] = s
        market_types = [MarketDiscovered, MarketLifecycleChanged]
        async for se in self._recording.replay(types=market_types, after_seq=self._recording_seq):
            self._recording_seq = max(self._recording_seq, se.seq)
            await self.engine.handle(se.event)
            markets += 1
        added = self._assign()
        level = logging.INFO if sets or added else logging.DEBUG
        _log.log(
            level,
            "refresh: sets=+%d market_events=+%d wallets=%d (+%d)",
            sets,
            markets,
            len(self._poller_of),
            added,
        )
        for key in sorted(self._keys - self._latest.keys()):
            _log.warning("no stored set %s@%s: its followings stay silent", *key)

    async def restore(self) -> int:
        """Feed the stored orders, oldest first, to the engine; the outputs are discarded."""
        async for se in self._signals.replay(types=[WalletTradeSeen]):
            if isinstance(se.event, WalletTradeSeen):
                await self.engine.handle(se.event)
                self._stored.add(se.event.event_id)
        self._signal_base = {f: self.engine.counts[f]["signal"] for f in self._names}
        _log.info("restored rule state from %d stored orders", len(self._stored))
        return len(self._stored)

    def _assign(self) -> int:
        """Poll every member of each latest set; a newly polled wallet gets a new poller,
        so its first poll starts ``start_lookback`` before now."""
        wanted = dict.fromkeys(w.wallet for s in self._latest.values() for w in s.payload.wallets)
        for gone in set(self._poller_of) - wanted.keys():
            del self._poller_of[gone]
            self._fresh.discard(gone)
        new = [w for w in wanted if w not in self._poller_of]
        if new:
            start = self._clock.now() - self._cfg.start_lookback
            poller = TradePoller(self._source, clock=self._clock, start=start)
            self._pollers.append(poller)
            self._poller_of.update(dict.fromkeys(new, poller))
            self._fresh.update(new)
        return len(new)

    async def cycle(self) -> None:
        if self._clock.now() >= self._next_refresh:
            self._next_refresh = self._clock.now() + REFRESH_EVERY
            try:
                await self.refresh()
            except Exception:
                _log.exception("refresh failed; the next try is in %s", REFRESH_EVERY)
        groups: defaultdict[TradePoller, list[str]] = defaultdict(list)
        for wallet, poller in self._poller_of.items():
            groups[poller].append(wallet)
        backlog = set(self._fresh)
        async with asyncio.TaskGroup() as tg:
            tasks = [tg.create_task(p.poll_once(ws)) for p, ws in groups.items()]
        self._fresh = {w for w in self._fresh if w not in self._poller_of[w].polled}
        polled = (o for t in tasks for o in t.result() if o.event_id not in self._stored)
        orders = sorted(polled, key=lambda e: (e.ts, e.payload.at))
        out: list[EventBase] = []
        for order in orders:
            out.append(order)
            out.extend(await self.engine.handle(order))
            if order.payload.wallet not in backlog:
                self._window.lags.append(order.payload.seen_at - order.payload.at)
        if out:
            await self._signals.append_many(out)
            self._stored.update(o.event_id for o in orders)
        self._window.orders += len(orders)
        _log.debug(
            "cycle: wallets=%d orders=%d signals=%d",
            len(self._poller_of),
            len(orders),
            len(out) - len(orders),
        )
        if self._clock.now() >= self._next_report:
            self._next_report = self._clock.now() + REPORT_EVERY
            self.report("hour")

    def report(self, label: str) -> None:
        lags = sorted(self._window.lags)
        ps = self._pollers
        poll = (
            sum(p.failed for p in ps),
            sum(p.bad_rows for p in ps),
            sum(p.truncated for p in ps),
        )
        signals = " ".join(
            f"{name}={self.engine.counts[f]['signal'] - self._signal_base[f]}"
            for f, name in self._names.items()
        )
        failed, bad, truncated = (n - base for n, base in zip(poll, self._poll_base, strict=True))
        _log.info(
            "%s: orders=%d lag_n=%d lag_p50=%s lag_p90=%s signals: %s "
            "poll: failed=%d bad_rows=%d truncated=%d wallets=%d",
            label,
            self._window.orders,
            len(lags),
            _secs(_percentile(lags, 50)),
            _secs(_percentile(lags, 90)),
            signals,
            failed,
            bad,
            truncated,
            len(self._poller_of),
        )
        self._window = _Window()
        self._signal_base = {f: self.engine.counts[f]["signal"] for f in self._names}
        self._poll_base = poll


async def _wait(stop: asyncio.Event, sleep: Sleep, seconds: float) -> None:
    """Sleep ``seconds`` or until ``stop`` is set, whichever is first."""
    nap = asyncio.ensure_future(sleep(seconds))
    stopped = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({nap, stopped}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        nap.cancel()
        stopped.cancel()


async def run_shadow(
    cfg: SignalsConfig,
    wallets_store: Path,
    *,
    transport: Any,
    clock: Clock,
    sleep: Sleep,
    stop: asyncio.Event,
    cycles: int | None = None,
) -> int:
    """Poll until ``stop`` is set, or for ``cycles`` cycles. Cycles start ``MIN_CYCLE`` apart."""
    fd = take_lock(cfg.store_path.with_name(cfg.store_path.name + ".lock"), _log)
    if fd is None:
        return 2
    try:
        async with AsyncExitStack() as stack:
            try:
                # Read-only stores first: a missing one must not leave a new signals store.
                wallets = await SqliteEventStore.open_read_only(wallets_store, clock=clock)
                stack.push_async_callback(wallets.close)
                recording = await SqliteEventStore.open_read_only(
                    cfg.recording_store_path, clock=clock
                )
                stack.push_async_callback(recording.close)
                signals = await SqliteEventStore.open(cfg.store_path, clock=clock)
                stack.push_async_callback(signals.close)
            except (StoreFormatError, sqlite3.Error, OSError) as e:
                _log.error("refusing to start: cannot open a store: %s", e)
                return 2
            client = HttpDataApiClient(transport=transport, sleep=sleep, clock=clock)
            stack.push_async_callback(client.aclose)
            shadow = _Shadow(
                cfg,
                source=client,
                wallets=wallets,
                recording=recording,
                signals=signals,
                clock=clock,
            )
            await shadow.refresh()
            await shadow.restore()
            done = 0
            try:
                while not stop.is_set() and (cycles is None or done < cycles):
                    started = clock.now()
                    await shadow.cycle()
                    done += 1
                    rest = (MIN_CYCLE - (clock.now() - started)).total_seconds()
                    if rest > 0 and (cycles is None or done < cycles):
                        await _wait(stop, sleep, rest)
            finally:
                shadow.report("final")
            return 0
    finally:
        release_lock(fd)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="polymake-signals", description="Phase 3 signals.")
    sub = parser.add_subparsers(dest="command", required=True)
    shadow = sub.add_parser("shadow", help="run the signal engine on live trades; no orders")
    shadow.add_argument("--config", type=Path, metavar="PATH", required=True)
    shadow.add_argument("-v", "--verbose", action="store_true", help="log every cycle")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Any = None,
    clock: Clock | None = None,
    sleep: Sleep | None = None,
    cycles: int | None = None,
) -> int:
    """The ``polymake-signals`` command. ``transport`` is an ``httpx.AsyncBaseTransport``
    (typed loosely: only ``wallets/`` may import httpx); ``cycles`` bounds the run (tests)."""
    args = _parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
        wallets_store = _wallets_store(cfg, args.config)
    except ConfigError as e:
        print(f"polymake-signals: {e}", file=sys.stderr)
        return 2
    try:
        cfg.store_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"polymake-signals: cannot create {cfg.store_path.parent}: {e}", file=sys.stderr)
        return 2
    teardown = configure_stderr_logging(logging.DEBUG if args.verbose else logging.INFO)
    the_clock = SystemClock() if clock is None else clock
    the_sleep = asyncio.sleep if sleep is None else sleep
    try:
        _log.info(
            "polymake-signals shadow: store %s; wallets store %s and recording store %s "
            "(read-only); followings: %s",
            cfg.store_path,
            wallets_store,
            cfg.recording_store_path,
            ", ".join(f.name for f in cfg.followings),
        )

        def work(stop: asyncio.Event) -> Coroutine[Any, Any, int]:
            return run_shadow(
                cfg,
                wallets_store,
                transport=transport,
                clock=the_clock,
                sleep=the_sleep,
                stop=stop,
                cycles=cycles,
            )

        return asyncio.run(run_until_signalled(work, _log))
    except Exception:
        _log.exception("polymake-signals shadow failed")
        return 1
    finally:
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
