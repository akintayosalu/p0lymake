"""Market-data service: bus consumer, reconciler and the lifecycle of connections.

Plans: docs/plans/phase1-marketdata.md step S13 (MD3, MD4, MD9b, MD11, MD12; CF6, CF14) and
docs/plans/phase1-book-storage.md step M7 (OQ1, OQ1b, OQ1c, OQ14).

- ``start()`` publishes ``STARTED``, subscribes to discovery's market events, reconciles once
  from the hydrated universe (MD11) and starts the universe task and the hourly rate log.
- The universe reader only folds events into the universe and sets a flag; it never awaits a
  publish, so discovery is never stalled (criterion 15). The reconciler waits for the flag, so
  a burst is folded before it reconciles once (criterion 14).
- One reconcile: scope (book-storage M2) gives the desired tokens, ``plan_shards`` (S9) the
  changes. They are applied through each shard's ``SessionCore`` and carried out by its
  ``ShardConnection``.
  A removal is ``LIFECYCLE`` when the market is no longer eligible, ``SCOPE`` otherwise.
- Every core gets the service's ``run_id`` and each token's flags (``TokenFlags``): its
  ``records_book`` from scope's ``TokenRef`` and its market's ``neg_risk`` for the mirror
  class. Cores and tokens added mid-run get them the same way. Each reconcile also refreshes the
  flags of every placed token from the desired set (a re-discovery can change them with no
  subscription change, since ``plan_shards`` compares token ids); a ``records_book`` flip
  resyncs that token with ``RECORDS_BOOK_CHANGED`` (OQ14).
- Every event goes through ``_publish``, which counts ``stats.events_by_type`` after a
  successful publish. The clock is wrapped in ``MonotonicClock`` so ``ts`` never decreases.
- ``stop()`` closes the subscription, stops every connection (``DISCONNECTED(SHUTDOWN)``) and
  publishes ``STOPPED(SHUTDOWN)`` while the bus is still open. A shard's fatal hand-off (MD12)
  logs one CRITICAL line and stops every shard with ``DISCONNECTED(ERROR, detail)``, then
  ``STOPPED`` with no reason. Any other exception in a service or shard task takes the same
  fatal path. ``BusClosedError`` ends the service like ``stop()``, silently.
- MD9b rate log: one INFO line per hour with the published events of the last hour and, since
  start, the resyncs by reason, the band, reconnect, snapshot-retry and overflow counters
  (every one by name, ``k=v``, even at zero) and the mirror check's ``ok``/``violation`` per
  ``neg_risk`` class.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from polymake.contracts.bus import BackpressurePolicy, BusClosedError, EventBus, Subscription
from polymake.contracts.clock import Clock
from polymake.events import (
    Component,
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
    MarketDiscovered,
    MarketLifecycleChanged,
)
from polymake.events.base import EventBase
from polymake.events.feed import RESYNC_REASONS
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.connection import ShardConnection
from polymake.marketdata.mapping import SeqCounter
from polymake.marketdata.scope import TokenRef, select_markets, tokens_for
from polymake.marketdata.session import SessionCore, TokenFlags
from polymake.marketdata.shards import plan_shards
from polymake.marketdata.stats import MIRROR_CLASSES, MarketDataStats
from polymake.marketdata.transport import WsTransport
from polymake.marketdata.universe import Universe, eligible
from polymake.marketdata.universe import apply as fold

__all__ = ["MarketDataService", "MonotonicClock"]

_log = logging.getLogger(__name__)

RATE_LOG_SECONDS = 3600.0

BAND_COUNTERS = (
    "out_of_band",
    "awaiting_delta",
    "snapshot_unchanged",
    "book_not_recorded",
    "duplicate_entry",
    "unsequenced_entry",
    "stale_unsequenced_book",
    "pre_request_book",
)
"""``stats.dropped_by_reason`` keys the rate line always prints (book-storage M5, M6)."""

RESYNC_KEYS = tuple(r.value for r in RESYNC_REASONS)
"""``stats.resyncs_by_reason`` keys the rate line always prints: every ``RESYNC_REQUESTED``
reason."""


class MonotonicClock:
    """A clock whose ``now()`` never goes backwards (S13 criterion 9)."""

    def __init__(self, inner: Clock) -> None:
        self._inner = inner
        self._last: datetime | None = None

    def now(self) -> datetime:
        now = self._inner.now()
        if self._last is not None and now < self._last:
            now = self._last
        self._last = now
        return now


@dataclass(slots=True)
class _Shard:
    core: SessionCore
    conn: ShardConnection
    task: asyncio.Task[None]
    tokens: set[str]


def _bump(counts: dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1


def _counts(counts: dict[str, int]) -> str:
    return " ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"


def _named(counts: dict[str, int], names: tuple[str, ...]) -> str:
    """``k=v`` for every name, in order, zero when absent."""
    return " ".join(f"{k}={counts.get(k, 0)}" for k in names)


def _mirror(stats: MarketDataStats) -> str:
    """``class ok=n violation=n`` for every mirror class, zero when unseen."""
    parts: list[str] = []
    for cls in MIRROR_CLASSES:
        counts = stats.mirror.get(cls, {})
        parts.append(f"{cls} ok={counts.get('ok', 0)} violation={counts.get('violation', 0)}")
    return ", ".join(parts)


def _token_flags(ref: TokenRef, universe: Universe) -> TokenFlags:
    """A token's ``records_book`` (from scope) and its market's ``neg_risk``. ``ref`` comes from
    ``tokens_for`` on the same universe, so its market is there."""
    info = universe.markets[ref.market_id].info
    return TokenFlags(records_book=ref.records_book, neg_risk=info.neg_risk)


class MarketDataService:
    """Market data for the subscribed universe. See the module docstring."""

    def __init__(
        self,
        bus: EventBus,
        clock: Clock,
        cfg: MarketDataConfig,
        transport: WsTransport,
        *,
        universe: Universe | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        run_id: UUID | None = None,
    ) -> None:
        self._bus = bus
        self._clock = MonotonicClock(clock)
        self._cfg = cfg
        self._transport = transport
        self._universe = Universe() if universe is None else universe
        self._sleep = sleep
        self._rng = rng
        self.run_id = uuid4() if run_id is None else run_id
        self.stats = MarketDataStats(started_at=self._clock.now())
        self._seq = SeqCounter()
        self._shards: dict[int, _Shard] = {}
        self._market_of: dict[str, str] = {}
        """Market id of every placed token; gives a removal its reason."""
        self._flags: dict[str, TokenFlags] = {}
        """Flags of every desired token as of the last reconcile; read by cores when a token
        joins them."""
        self._window: dict[str, int] = {}
        """Events published per type since the last rate line."""
        self._sub: Subscription[EventBase] | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._dirty = asyncio.Event()
        """Set by the reader when the universe changed; cleared by the reconciler."""
        self._stopping: asyncio.Task[None] | None = None
        self._started = False
        self._start_done = asyncio.Event()
        """Set when ``start()`` returns, so ``STOPPED`` is never published before ``STARTED``."""

    # --- public ----------------------------------------------------------------------------

    async def start(self) -> None:
        if self._started:
            raise RuntimeError("MarketDataService.start() was already called")
        self._started = True
        try:
            await self._publish(self._status(FeedStatusKind.STARTED))
            if self._stopping is not None:
                return
            self._sub = sub = self._bus.subscribe(
                MarketDiscovered,
                MarketLifecycleChanged,
                name="marketdata.universe",
                policy=BackpressurePolicy.BLOCK,
            )
            await self._reconcile()
            self._tasks = [
                asyncio.create_task(self._guarded(self._read(sub))),
                asyncio.create_task(self._guarded(self._reconcile_loop())),
                asyncio.create_task(self._rate_log()),
            ]
        finally:
            self._start_done.set()

    async def stop(self) -> None:
        """Idempotent; a no-op before ``start()`` and after a fatal or bus-closed stop."""
        if self._started:
            await asyncio.shield(self._begin_stop(FeedReason.SHUTDOWN, None))

    # --- universe --------------------------------------------------------------------------

    async def _read(self, sub: Subscription[EventBase]) -> None:
        """Fold events only; never publish (criterion 15). Ends when the bus closes."""
        async for event in sub:
            warnings = fold(self._universe, event)
            for warning in warnings:
                _log.warning("universe: %s (event %s)", warning, event.event_id)
            self._dirty.set()
        raise BusClosedError("marketdata.universe subscription closed")

    async def _reconcile_loop(self) -> None:
        while True:
            await self._dirty.wait()
            self._dirty.clear()
            await self._reconcile()

    async def _guarded(self, work: Awaitable[None]) -> None:
        """A closed bus stops the service; any other exception takes the fatal path."""
        try:
            await work
        except BusClosedError:
            self._begin_stop(FeedReason.SHUTDOWN, None)
        except Exception as exc:
            _log.exception("market data task failed")
            self._fatal(f"{type(exc).__name__}: {exc}")

    async def _reconcile(self) -> None:
        u, cfg = self._universe, self._cfg
        selected = select_markets(u, cfg)
        desired = tokens_for(selected, u, cfg)
        current = {sid: frozenset(s.tokens) for sid, s in self._shards.items()}
        plan = plan_shards(desired, current, cfg)
        market_of = {ref.token_id: ref.market_id for ref in desired}
        self._flags = {ref.token_id: _token_flags(ref, u) for ref in desired}

        for sid, gone in plan.remove.items():
            shard = self._shards[sid]
            by_reason: dict[FeedReason, list[str]] = {}
            for token in gone:
                by_reason.setdefault(self._removal_reason(token), []).append(token)
                shard.tokens.discard(token)
                del self._market_of[token]
            for reason, tokens in by_reason.items():
                await shard.conn.apply(shard.core.remove_tokens(tokens, reason))

        for shard in self._shards.values():
            flags = {t: self._flags[t] for t in shard.tokens if t in self._flags}
            await shard.conn.apply(shard.core.set_token_flags(flags))

        for sid, tokens in plan.add.items():
            self._market_of.update((t, market_of[t]) for t in tokens)
            if sid in plan.new_shards:
                self._open_shard(sid, tokens)
            else:
                shard = self._shards[sid]
                shard.tokens.update(tokens)
                await shard.conn.apply(shard.core.add_tokens(tokens))

        for sid in plan.close:
            shard = self._shards[sid]
            await shard.conn.stop()
            await asyncio.wait({shard.task})
            del self._shards[sid]

        if plan.unassigned:
            _log.error("%d desired tokens could not be placed on a shard", len(plan.unassigned))

    def _removal_reason(self, token: str) -> FeedReason:
        view = self._universe.markets.get(self._market_of[token])
        return FeedReason.SCOPE if view is not None and eligible(view) else FeedReason.LIFECYCLE

    def _open_shard(self, sid: int, tokens: tuple[str, ...]) -> None:
        core = SessionCore(
            sid,
            self.run_id,
            self._cfg,
            self._seq,
            self._clock,
            tokens=tokens,
            stats=self.stats,
            records_book=lambda t: self._flags[t].records_book,
            neg_risk_of=lambda t: self._flags[t].neg_risk,
        )
        conn = ShardConnection(
            sid,
            core,
            self._transport,
            self._publish,
            self._clock,
            self._cfg,
            sleep=self._sleep,
            rng=self._rng,
            stats=self.stats,
        )
        task = asyncio.create_task(conn.run())
        task.add_done_callback(lambda t: self._shard_done(t, conn))
        self._shards[sid] = _Shard(core, conn, task, set(tokens))

    def _shard_done(self, task: asyncio.Task[None], conn: ShardConnection) -> None:
        """MD12 fatal hand-off, or any exception that escaped the shard (criterion 15)."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._fatal(f"{type(exc).__name__}: {exc}")
        elif conn.fatal is not None:
            self._fatal(conn.fatal)

    # --- shutdown --------------------------------------------------------------------------

    def _fatal(self, detail: str) -> None:
        """MD12: stop market data with one CRITICAL line. Ignored once stopping."""
        if self._stopping is None:
            _log.critical("market data stopped: %s", detail)
            self._begin_stop(FeedReason.ERROR, detail)

    def _begin_stop(self, reason: FeedReason, detail: str | None) -> asyncio.Task[None]:
        if self._stopping is None:
            self._stopping = asyncio.create_task(self._shutdown(reason, detail))
        return self._stopping

    async def _shutdown(self, reason: FeedReason, detail: str | None) -> None:
        await self._start_done.wait()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.wait(self._tasks)
        if self._sub is not None:
            await self._sub.close()
        shards = list(self._shards.values())
        await asyncio.gather(*(s.conn.stop(reason, detail) for s in shards), return_exceptions=True)
        if shards:
            await asyncio.wait([s.task for s in shards])
        stopped = FeedReason.SHUTDOWN if reason is FeedReason.SHUTDOWN else None
        with contextlib.suppress(BusClosedError):
            await self._publish(self._status(FeedStatusKind.STOPPED, stopped))

    # --- publishing and the rate log -------------------------------------------------------

    async def _publish(self, event: EventBase) -> None:
        await self._bus.publish(event)
        _bump(self.stats.events_by_type, event.type)
        _bump(self._window, event.type)

    def _status(self, kind: FeedStatusKind, reason: FeedReason | None = None) -> FeedStatus:
        payload = FeedStatusPayload(run_id=self.run_id, kind=kind, reason=reason)
        return FeedStatus(ts=self._clock.now(), source=Component.MARKETDATA, payload=payload)

    async def _rate_log(self) -> None:
        """MD9b: one INFO line per hour; the per-type window resets after each line."""
        while True:
            await self._sleep(RATE_LOG_SECONDS)
            s = self.stats
            _log.info(
                "market data, last hour: events %s; tokens=%d connections=%d; "
                "since start: resyncs %s; band %s book_mismatch_at_seq=%d; "
                "reconnects=%d snapshot_retries_exhausted=%d; "
                "overflow inbound_overflows=%d overflow_frames_dropped=%d "
                "overflow_trades_lost=%d; mirror %s",
                _counts(self._window),
                sum(len(shard.tokens) for shard in self._shards.values()),
                len(self._shards),
                _named(s.resyncs_by_reason, RESYNC_KEYS),
                _named(s.dropped_by_reason, BAND_COUNTERS),
                s.book_mismatch_at_seq,
                s.reconnects,
                s.snapshot_retries_exhausted,
                s.inbound_overflows,
                s.overflow_frames_dropped,
                s.overflow_trades_lost,
                _mirror(s),
            )
            self._window = {}
