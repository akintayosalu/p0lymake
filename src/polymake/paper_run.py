"""``polymake-paper run``: the live paper loop around a ``PaperEngine``.

One dispatcher task feeds the engine serially from a queue: smart sets read from the wallets
store, discovery's market events, polled wallet orders and a ``Tick`` every ``tick_seconds``
(built when dispatched; at most one waits in the queue). Each dispatch appends its input
(ticks excepted) and every output in one ``append_many``. A dispatch that raises, a failed
store write or a fatal market-data stop ends the run with exit 1; a restart restores from the
store, read in ``seq`` order. An order or set whose id is stored or queued is never queued
again. A cancelled run (a second Ctrl-C) stops at once without draining and re-raises.

Market data is subscribed only for traded markets: ``SubscribingQuotes`` forwards a market's
discovery and lifecycle events to the ``MarketDataService`` on the first quote for one of its
tokens (and at startup for restored open positions), and that first quote waits for the book
(up to ``FIRST_BOOK_WAIT``, blocking the dispatcher). The service's events reach
``LiveQuoteSource`` from their own task, never through the dispatcher. Its band, feed-status and
trade events (all of traded markets) go through a bounded buffer to a writer task that appends
whatever is buffered in one ``append_many``, so a store write never delays a quote.

With ``book_retention`` set, band books older than it are deleted at startup and then every
``RETENTION_EVERY``, in the store's bounded steps; a failed pass is logged and retried at the next
one. Restore never reads band books, so retention cannot change it.

Paper only: the engine's Oms refuses a non-paper venue; no credentials; reads no environment.

Plan: docs/plans/phase4-paper.md step P1.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from polymake._cli import release_lock, take_lock
from polymake.bus import InProcessBus
from polymake.contracts.bus import BackpressurePolicy, Subscription
from polymake.contracts.clock import Clock
from polymake.contracts.store import StoreFormatError
from polymake.contracts.venue import NoQuote, Quote
from polymake.discovery.gamma_client import GammaSource
from polymake.discovery.model import DiscoveryState
from polymake.discovery.rehydrate import rehydrate
from polymake.discovery.service import DiscoveryService
from polymake.events.base import EventBase
from polymake.events.book import BandDelta, BandSnapshot
from polymake.events.clock import Tick
from polymake.events.feed import FeedReason, FeedStatus, FeedStatusKind
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.marketdata import TradeObserved
from polymake.events.order import OrderRejected
from polymake.events.primitives import Component
from polymake.events.signal import WalletTradeSeen
from polymake.events.wallet import SmartWalletSet
from polymake.execution.venues.live import FIRST_BOOK_WAIT, LiveQuoteSource
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.scope import select_markets
from polymake.marketdata.service import MarketDataService
from polymake.marketdata.transport import WsTransport
from polymake.marketdata.universe import rehydrate_universe
from polymake.paper import NOT_STATE, PaperEngine, build, fetch_marks, file_kill_switch, status
from polymake.paper_config import PaperConfig
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.data_api import DataApiSource
from polymake.wallets.poll import TradePoller

__all__ = [
    "MIN_CYCLE",
    "REFRESH_EVERY",
    "REPORT_EVERY",
    "RETENTION_EVERY",
    "START_LOOKBACK",
    "MarketDataStopped",
    "PaperDeps",
    "Sleep",
    "SubscribingQuotes",
    "lock_path",
    "run_paper",
]

_log = logging.getLogger(__name__)

MIN_CYCLE: Final = timedelta(seconds=15)
"""Between the starts of two wallet polls."""
REFRESH_EVERY: Final = timedelta(minutes=10)
REPORT_EVERY: Final = timedelta(hours=1)
RETENTION_EVERY: Final = timedelta(hours=1)
START_LOOKBACK: Final = timedelta(minutes=15)
"""How far back a wallet's first poll starts."""
MARKETS_WAIT: Final = timedelta(seconds=60)
"""The first wallet poll waits this long at most for discovery's first market event."""
SHUTDOWN_TIMEOUT: Final = 60.0
FORCED_TIMEOUT: Final = 2.0
"""Per shutdown step after a forced exit."""
WRITE_BUFFER: Final = 10_000
"""Market-data events waiting for the store writer; beyond it the feed waits."""

Sleep = Callable[[float], Awaitable[None]]
_ZERO = Decimal(0)


def lock_path(cfg: PaperConfig) -> Path:
    return cfg.store_path.with_name(cfg.store_path.name + ".lock")


@dataclass(frozen=True, kw_only=True)
class PaperDeps:
    clock: Clock
    gamma: GammaSource
    ws: WsTransport
    data_api: DataApiSource
    stop: asyncio.Event
    """Set by the caller (signal handler) to stop the run cleanly."""
    sleep: Sleep = asyncio.sleep
    first_book_wait: timedelta = FIRST_BOOK_WAIT


class MarketDataStopped(RuntimeError):
    """Market data stopped on a fatal error; the run stops with it."""


class SubscribingQuotes:
    """``LiveQuoteSource`` that subscribes a token's market on its first quote.

    Learns every market event it is shown. The first quote for a token of a known,
    unsubscribed market forwards that market's events (in order) to market data and, if
    market data will subscribe it now, waits for its first book. Later events of a forwarded
    market are forwarded by ``observe``.
    """

    def __init__(
        self,
        live: LiveQuoteSource,
        forward: Callable[[EventBase], Awaitable[None]],
        clock: Clock,
        marketdata: MarketDataConfig,
    ) -> None:
        self._live = live
        self._forward = forward
        self._clock = clock
        self._md = marketdata
        self._history: dict[str, list[EventBase]] = {}
        self._market_of: dict[str, str] = {}
        self.forwarded: set[str] = set()
        """Market ids handed to market data."""
        self.waits: list[timedelta] = []
        """First-book waits of quotes that subscribed their market."""

    def learn(self, event: EventBase) -> bool:
        """Fold a market event; True if its market is already forwarded."""
        if isinstance(event, MarketDiscovered):
            info = event.payload.market
            self._history.setdefault(info.market_id, []).append(event)
            self._market_of.update((o.token_id, info.market_id) for o in info.outcomes)
            return info.market_id in self.forwarded
        if isinstance(event, MarketLifecycleChanged):
            history = self._history.get(event.payload.market_id)
            if history is not None:
                history.append(event)
                return event.payload.market_id in self.forwarded
        return False

    async def observe(self, event: EventBase) -> None:
        if self.learn(event):
            await self._forward(event)

    async def subscribe(self, token_id: str) -> bool:
        """Forward the token's market once; True if a first book is now awaited."""
        market_id = self._market_of.get(token_id)
        if market_id is None or market_id in self.forwarded:
            return False
        self.forwarded.add(market_id)
        history = self._history[market_id]
        universe = rehydrate_universe(history)
        awaited = market_id in select_markets(universe, self._md)
        if awaited:
            info = universe.markets[market_id].info
            self._live.expect(o.token_id for o in info.outcomes)
        for event in history:
            await self._forward(event)
        return awaited

    async def quote(self, token_id: str, at: datetime) -> Quote | NoQuote:
        if not await self.subscribe(token_id):
            return await self._live.quote(token_id, at)
        started = self._clock.now()
        quote = await self._live.quote(token_id, at)
        self.waits.append(self._clock.now() - started)
        return quote


class _Tick:
    """Queue marker: a ``Tick`` is built when it is dispatched."""


_TICK: Final = _Tick()
_Item = EventBase | _Tick | None


def _usd(d: Decimal) -> str:
    return f"{d:,.2f}"


def _pct(values: Iterable[timedelta], pct: int) -> str:
    """Nearest-rank percentile in seconds; ``-`` if empty."""
    ordered = sorted(values)
    if not ordered:
        return "-"
    value = ordered[max(math.ceil(pct * len(ordered) / 100) - 1, 0)]
    return f"{value.total_seconds():.1f}s"


def _counts(c: Mapping[str, int]) -> str:
    return ",".join(f"{k}={v}" for k, v in sorted(c.items())) or "-"


async def _wait_for(event: asyncio.Event, sleep: Sleep, seconds: float) -> None:
    """Until ``event`` is set or ``seconds`` have passed."""
    nap = asyncio.ensure_future(sleep(seconds))
    waiter = asyncio.ensure_future(event.wait())
    try:
        await asyncio.wait({nap, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        nap.cancel()
        waiter.cancel()


async def _finish(
    tasks: Iterable[asyncio.Task[Any] | None], timeout: float, cancel_timeout: float
) -> None:
    """Wait up to ``timeout`` for ``tasks`` to end, then cancel the rest and wait for them up
    to ``cancel_timeout``."""
    pending = {t for t in tasks if t is not None and not t.done()}
    if pending and timeout > 0:
        _, pending = await asyncio.wait(pending, timeout=timeout)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.wait(pending, timeout=cancel_timeout)


class _Session:
    def __init__(
        self,
        cfg: PaperConfig,
        deps: PaperDeps,
        *,
        store: SqliteEventStore,
        wallets: SqliteEventStore,
    ) -> None:
        self.cfg, self.deps, self.store, self.wallets = cfg, deps, store, wallets
        self.clock = deps.clock
        self.md_bus = InProcessBus()
        self.markets_bus = InProcessBus()
        self.live = LiveQuoteSource(deps.clock, first_book_wait=deps.first_book_wait)
        self.quotes = SubscribingQuotes(self.live, self.md_bus.publish, deps.clock, cfg.marketdata)
        self.engine: PaperEngine = build(
            cfg, quotes=self.quotes, clock=deps.clock, kill_switch=file_kill_switch(cfg.kill_path)
        )
        self.queue: asyncio.Queue[_Item] = asyncio.Queue()
        self.writes: asyncio.Queue[EventBase | None] = asyncio.Queue(maxsize=WRITE_BUFFER)
        self.seen: set[UUID] = set()
        """Ids of every order and smart set stored or queued."""
        self.keys = {(f.set.definition_id, f.set.version) for f in cfg.followings}
        self.latest: dict[tuple[str, str], SmartWalletSet] = {}
        self.wallets_seq = 0
        self.poller_of: dict[str, TradePoller] = {}
        self.pollers: list[TradePoller] = []
        self.fresh: set[str] = set()
        """Wallets without a successful poll yet: their orders are backlog, not lag samples."""
        self.lags: list[timedelta] = []
        """``seen_at - at`` of orders queued since the last report."""
        self.rejections: Counter[str] = Counter()
        """Oms rejections by reason since start."""
        self.markets_ready = asyncio.Event()
        self.tick_pending = False
        self.dispatched = 0
        self.orders = 0
        self.md: MarketDataService | None = None
        self.discovery: DiscoveryService | None = None
        self.next_report = deps.clock.now() + REPORT_EVERY

    async def run(self) -> int:
        tasks: dict[str, asyncio.Task[None]] = {}
        fault = False
        try:
            try:
                state = await self.restore()
                await self.refresh()
                await self.start(state, tasks)
                fault = await self.wait(tasks)
            except Exception:
                _log.exception("paper run failed")
                fault = True
            fault = await self.shutdown(tasks, drain=not fault) or fault
        except asyncio.CancelledError:
            _log.warning("forced exit: stopping without draining the queue")
            await self.shutdown(tasks, drain=False, forced=True)
            raise
        return 1 if fault else 0

    # --- startup ---------------------------------------------------------------------------

    async def restore(self) -> DiscoveryState:
        since = self.clock.now() - self.cfg.discovery.rehydrate_lookback
        markets: list[EventBase] = []
        count = 0
        # one at a time: the stored orders grow by tens of thousands a day
        async for se in self.store.replay_written(skip=NOT_STATE):
            event = se.event
            self.quotes.learn(event)
            count += await self.engine.restore([event])
            if isinstance(event, WalletTradeSeen | SmartWalletSet):
                self.seen.add(event.event_id)
            elif isinstance(event, MarketDiscovered | MarketLifecycleChanged) and event.ts >= since:
                markets.append(event)
        if markets:
            self.markets_ready.set()
        open_count = sum(self.engine.strategy.portfolio(n).open_count for n in self.engine.settings)
        _log.info(
            "restored %d stored events (market events %d, open positions %d)",
            count,
            len(markets),
            open_count,
        )
        return rehydrate(markets)

    async def start(self, state: DiscoveryState, tasks: dict[str, asyncio.Task[None]]) -> None:
        quotes_sub = self.md_bus.subscribe(
            *self.live.accepts, name="paper.quotes", policy=BackpressurePolicy.BLOCK
        )
        markets_sub = self.markets_bus.subscribe(
            MarketDiscovered,
            MarketLifecycleChanged,
            name="paper.markets",
            policy=BackpressurePolicy.BLOCK,
        )
        self.md = MarketDataService(
            self.md_bus, self.clock, self.cfg.marketdata, self.deps.ws, sleep=self.deps.sleep
        )
        await self.md.start()
        tasks["store writer"] = asyncio.create_task(self.write_loop())
        tasks["market data feed"] = asyncio.create_task(self.feed_quotes(quotes_sub))
        open_tokens = sorted(
            {t for n in self.engine.settings for t in self.engine.strategy.portfolio(n).positions}
        )
        for token_id in open_tokens:
            await self.quotes.subscribe(token_id)
        tasks["dispatcher"] = asyncio.create_task(self.dispatch_loop())
        self.discovery = DiscoveryService(
            self.deps.gamma, self.markets_bus, self.clock, self.cfg.discovery, state=state
        )
        tasks["discovery"] = asyncio.create_task(self.discovery.run(sleep=self.deps.sleep))
        tasks["market feed"] = asyncio.create_task(self.feed_markets(markets_sub))
        tasks["poller"] = asyncio.create_task(self.poll_loop())
        tasks["ticker"] = asyncio.create_task(self.tick_loop())
        if self.cfg.book_retention is not None:
            tasks["retention"] = asyncio.create_task(self.retention_loop(self.cfg.book_retention))
        _log.info(
            "started: followings %s, %d open positions subscribed, tick every %ds",
            ", ".join(self.engine.settings),
            len(open_tokens),
            self.cfg.tick_seconds,
        )

    # --- running ---------------------------------------------------------------------------

    async def wait(self, tasks: Mapping[str, asyncio.Task[None]]) -> bool:
        """Until stop is requested (False) or any task ends (True: a fault)."""
        stop = asyncio.create_task(self.deps.stop.wait())
        try:
            await asyncio.wait({stop, *tasks.values()}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
        ended = [name for name, t in tasks.items() if t.done()]
        if not ended:
            return False
        _log.critical("%s stopped; stopping the run (a restart restores)", ", ".join(ended))
        return True

    async def dispatch_loop(self) -> None:
        while (item := await self.queue.get()) is not None:
            if isinstance(item, _Tick):
                self.tick_pending = False
                event: EventBase = Tick(ts=self.clock.now(), source=Component.WATCHERS)
            else:
                event = item
            try:
                await self.quotes.observe(event)
                out = await self.engine.dispatch(event)
                batch = [e for e in (event, *out) if not isinstance(e, Tick)]
                if batch:
                    await self.store.append_many(batch)
            except Exception as e:
                e.add_note(f"while dispatching {event.type} {event.event_id}")
                raise
            self.dispatched += 1
            self.rejections.update(o.payload.reason for o in out if isinstance(o, OrderRejected))
            if isinstance(event, MarketDiscovered | MarketLifecycleChanged):
                self.markets_ready.set()
            if self.clock.now() >= self.next_report:
                self.next_report = self.clock.now() + REPORT_EVERY
                await self.report("hour")

    async def feed_quotes(self, sub: Subscription[EventBase]) -> None:
        async for event in sub:
            await self.live.handle(event)
            if isinstance(event, BandSnapshot | BandDelta | FeedStatus | TradeObserved):
                await self.writes.put(event)
            if isinstance(event, FeedStatus):
                p = event.payload
                if p.kind is FeedStatusKind.STOPPED and p.reason is not FeedReason.SHUTDOWN:
                    raise MarketDataStopped(f"market data stopped: {p.detail}")

    async def write_loop(self) -> None:
        """Append everything buffered in one ``append_many``; ends on ``None``."""
        while (first := await self.writes.get()) is not None:
            batch: list[EventBase] = [first]
            done = False
            while not self.writes.empty():
                event = self.writes.get_nowait()
                if event is None:
                    done = True
                    break
                batch.append(event)
            await self.store.append_many(batch)
            if done:
                return

    async def feed_markets(self, sub: Subscription[EventBase]) -> None:
        async for event in sub:
            self.queue.put_nowait(event)

    async def tick_loop(self) -> None:
        while True:
            await self.deps.sleep(self.cfg.tick_seconds)
            if not self.tick_pending:
                self.tick_pending = True
                self.queue.put_nowait(_TICK)

    async def retention_loop(self, retention: timedelta) -> None:
        while True:
            cutoff = self.clock.now() - retention
            try:
                deleted = await self.store.delete_book_before(cutoff)
                _log.info("retention: deleted %d book events before %s", deleted, cutoff)
            except Exception:
                _log.exception("retention failed; the next try is in %s", RETENTION_EVERY)
            await self.deps.sleep(RETENTION_EVERY.total_seconds())

    async def poll_loop(self) -> None:
        await _wait_for(self.markets_ready, self.deps.sleep, MARKETS_WAIT.total_seconds())
        next_refresh = self.clock.now() + REFRESH_EVERY
        while True:
            started = self.clock.now()
            if started >= next_refresh:
                next_refresh = started + REFRESH_EVERY
                try:
                    await self.refresh()
                except Exception:
                    _log.exception("refresh failed; the next try is in %s", REFRESH_EVERY)
            await self.poll()
            rest = (MIN_CYCLE - (self.clock.now() - started)).total_seconds()
            if rest > 0:
                await self.deps.sleep(rest)

    async def refresh(self) -> None:
        """Queue the followed smart sets not yet stored; poll each latest set's wallets."""
        new = 0
        replay = self.wallets.replay(types=[SmartWalletSet], after_seq=self.wallets_seq)
        async for se in replay:
            self.wallets_seq = max(self.wallets_seq, se.seq)
            s = se.event
            if not isinstance(s, SmartWalletSet):
                continue
            key = (s.payload.definition_id, s.payload.version)
            if key not in self.keys:
                continue
            latest = self.latest.get(key)
            if latest is None or s.payload.as_of >= latest.payload.as_of:
                self.latest[key] = s
            if s.event_id not in self.seen:
                self.seen.add(s.event_id)
                self.queue.put_nowait(s)
                new += 1
        added = self._assign()
        level = logging.INFO if new or added else logging.DEBUG
        _log.log(level, "refresh: sets=+%d wallets=%d (+%d)", new, len(self.poller_of), added)
        for key in sorted(self.keys - self.latest.keys()):
            _log.warning("no stored set %s@%s: its followings stay silent", *key)

    def _assign(self) -> int:
        """A newly polled wallet gets a new poller, so its first poll starts
        ``START_LOOKBACK`` before now."""
        wanted = dict.fromkeys(w.wallet for s in self.latest.values() for w in s.payload.wallets)
        for gone in set(self.poller_of) - wanted.keys():
            del self.poller_of[gone]
            self.fresh.discard(gone)
        new = [w for w in wanted if w not in self.poller_of]
        if new:
            start = self.clock.now() - START_LOOKBACK
            poller = TradePoller(self.deps.data_api, clock=self.clock, start=start)
            self.pollers.append(poller)
            self.poller_of.update(dict.fromkeys(new, poller))
            self.fresh.update(new)
        return len(new)

    async def poll(self) -> None:
        groups: defaultdict[TradePoller, list[str]] = defaultdict(list)
        for wallet, poller in self.poller_of.items():
            groups[poller].append(wallet)
        backlog = set(self.fresh)
        async with asyncio.TaskGroup() as tg:
            tasks = [tg.create_task(p.poll_once(ws)) for p, ws in groups.items()]
        self.fresh = {w for w in self.fresh if w not in self.poller_of[w].polled}
        polled = [o for t in tasks for o in t.result()]
        for order in sorted(polled, key=lambda e: (e.ts, e.payload.at)):
            if order.event_id not in self.seen:
                self.seen.add(order.event_id)
                self.queue.put_nowait(order)
                self.orders += 1
                if order.payload.wallet not in backlog:
                    self.lags.append(order.payload.seen_at - order.payload.at)

    async def report(self, label: str) -> None:
        """Log the status lines; never raises (a failed report must not end the run)."""
        try:
            await self._report(label)
        except Exception:
            _log.exception("%s report failed", label)
        finally:
            self.lags = []

    async def _report(self, label: str) -> None:
        now = self.clock.now()
        st = status(self.engine, await fetch_marks(self.engine, now, self.live))
        for p in st.portfolios:
            today = dict(p.realized_by_day).get(now.date(), _ZERO)
            _log.info(
                "%s: %s equity=%s realized_today=%s unrealized=%s if_sold_now=%s open=%d/%d "
                "exposure=%s/%s "
                "anomalies=%d",
                label,
                p.name,
                _usd(p.equity),
                _usd(today),
                _usd(p.unrealized),
                _usd(p.if_sold_now),
                p.open_count,
                p.max_open,
                _usd(p.exposure),
                _usd(p.exposure_limit),
                len(p.anomalies),
            )
        _log.info(
            "%s: kill=%s dispatched=%d orders=%d lag_n=%d lag_p50=%s lag_p90=%s "
            "subscribed_markets=%d first_book_wait_p50=%s (n=%d) poll_failed=%d "
            "no_quote=%d quote_stale=%d risk: %s rejected: %s exits: %s",
            label,
            "ON" if st.kill_switch else "off",
            self.dispatched,
            self.orders,
            len(self.lags),
            _pct(self.lags, 50),
            _pct(self.lags, 90),
            len(self.quotes.forwarded),
            _pct(self.quotes.waits, 50),
            len(self.quotes.waits),
            sum(p.failed for p in self.pollers),
            st.watchers.get("no_quote", 0),
            st.watchers.get("quote_stale", 0),
            _counts(st.risk),
            _counts(self.rejections),
            _counts(st.exits),
        )

    # --- shutdown --------------------------------------------------------------------------

    async def shutdown(
        self, tasks: Mapping[str, asyncio.Task[None]], *, drain: bool, forced: bool = False
    ) -> bool:
        """Producers first, then the queue (drained unless faulted), market data, the store
        writer (flushed unless forced), buses. True if a task ended with an error."""
        timeout = FORCED_TIMEOUT if forced else SHUTDOWN_TIMEOUT

        def task(*names: str) -> Sequence[asyncio.Task[None] | None]:
            return [tasks.get(n) for n in names]

        await _finish(task("poller", "ticker", "retention"), 0, timeout)
        if self.discovery is not None:
            await self.discovery.stop(timeout)
        await self.markets_bus.close(drain=not forced)
        await _finish(task("market feed", "discovery"), 0 if forced else timeout, timeout)
        dispatcher = tasks.get("dispatcher")
        if dispatcher is not None and not dispatcher.done() and drain:
            self.queue.put_nowait(None)
        await _finish([dispatcher], timeout if drain else 0, timeout)
        if not forced:
            await self.report("final")
        if self.md is not None:
            try:
                await asyncio.wait_for(self.md.stop(), timeout)
            except Exception:
                _log.exception("market data stop failed")
        await self.md_bus.close(drain=not forced)
        await _finish(task("market data feed"), 0 if forced else timeout, timeout)
        writer = tasks.get("store writer")
        if writer is not None and not writer.done() and not forced:
            try:
                await asyncio.wait_for(self.writes.put(None), timeout)
            except TimeoutError:
                _log.error("shutdown: the store writer is stuck; buffered book data is lost")
        await _finish([writer], 0 if forced else timeout, timeout)
        failed = False
        for name, t in tasks.items():
            if t.done() and not t.cancelled() and (exc := t.exception()) is not None:
                failed = True
                _log.error("%s ended with an error: %r", name, exc, exc_info=exc)
        return failed


async def run_paper(cfg: PaperConfig, wallets_store: Path, deps: PaperDeps) -> int:
    """Trade on paper until ``deps.stop`` is set: 0 after a clean stop, 1 after a fault,
    2 when startup is refused (no store folder, lock held, a store that cannot open)."""
    folder = cfg.store_path.parent
    if not folder.is_dir():
        _log.error(
            "refusing to start: the store folder %s does not exist (is the drive mounted?)",
            folder,
        )
        return 2
    fd = take_lock(lock_path(cfg), _log)
    if fd is None:
        return 2
    try:
        async with AsyncExitStack() as stack:
            try:
                wallets = await SqliteEventStore.open_read_only(wallets_store, clock=deps.clock)
                stack.push_async_callback(wallets.close)
                store = await SqliteEventStore.open(cfg.store_path, clock=deps.clock)
                stack.push_async_callback(store.close)
            except (StoreFormatError, sqlite3.Error, OSError) as e:
                _log.error("refusing to start: cannot open a store: %s", e)
                return 2
            return await _Session(cfg, deps, store=store, wallets=wallets).run()
    finally:
        release_lock(fd)
