"""Connection runner: one shard's WebSocket, reconnect loop and async tasks.

Plan: docs/plans/phase1-marketdata.md step S11 (MD8, MD12).

Per connection attempt the runner connects, carries out ``core.on_connected`` and then runs:

- the **reader**, which appends every frame to a bounded inbound queue and never awaits the
  bus (MD8). On overflow it clears the queue, counts it and flags it for the processor;
- the **pinger**, which sends ``PING`` every ``ping_interval`` and ends the connection
  (``PING_TIMEOUT``) once no frame at all has arrived for ``pong_timeout``;
- the **ticker**, which asks the processor for a ``core.on_tick()`` once a second;
- the **processor**, which per pass carries out ``on_overflow`` (when flagged), else a due
  ``on_tick``, else ``on_frame`` for one frame, awaiting ``publish`` for each event.

**One ordered output (criterion 17).** Every carry (``on_connected``, the processor, the
``DISCONNECTED`` carry, ``apply``, ``stop``) queues its events in ``_pending`` and takes the
shard lock right after the actions are computed, with no await in between, so wire order and
publish order equal compute order. Events left in ``_pending`` by an interrupted carry are
published by the next one, ``stop()`` included, so none is lost (criterion 18).

The first task to end decides the disconnect reason. The runner waits for the processor's
current carry, cancels the tasks (frames still queued are dropped), carries out
``core.on_disconnected``, closes the socket and waits a jittered exponential backoff before
reconnecting. A failed connect is one more backoff step with no extra ``DISCONNECTED``. Every
wait goes through the injected ``sleep``.

``run()`` returns on ``stop()``, on ``BusClosedError`` from ``publish`` (silently), or after a
fatal parse-error hand-off (MD12), which leaves the detail in ``fatal``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from typing import NamedTuple

from polymake.contracts.bus import BusClosedError
from polymake.contracts.clock import Clock
from polymake.events import FeedReason
from polymake.events.base import EventBase
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.frames import parse_frame
from polymake.marketdata.session import Actions, SessionCore
from polymake.marketdata.stats import MarketDataStats
from polymake.marketdata.transport import WsClosed, WsConnection, WsTransport

__all__ = ["ShardConnection"]

_log = logging.getLogger(__name__)

PING = "PING"
TICK_SECONDS = 1.0


class _End(NamedTuple):
    """Why a connection ended."""

    reason: FeedReason
    detail: str | None
    fatal: bool = False


class _FatalError(Exception):
    """Actions from the processor had ``fatal`` set (MD12)."""


def _seconds(td: timedelta) -> Decimal:
    return Decimal(td // timedelta(microseconds=1)) / 1_000_000


def _end_from(exc: BaseException) -> _End:
    if isinstance(exc, BusClosedError):
        raise exc
    if isinstance(exc, _FatalError):
        return _End(FeedReason.ERROR, str(exc), fatal=True)
    if isinstance(exc, WsClosed):
        detail = str(exc.code) if exc.code is not None else (exc.reason or None)
        return _End(FeedReason.SERVER_CLOSE, detail)
    return _End(FeedReason.ERROR, f"{type(exc).__name__}: {exc}")


class ShardConnection:
    """Runs one shard's connection for ``core``. See the module docstring."""

    def __init__(
        self,
        shard_id: int,
        core: SessionCore,
        transport: WsTransport,
        publish: Callable[[EventBase], Awaitable[None]],
        clock: Clock,
        cfg: MarketDataConfig,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        stats: MarketDataStats,
    ) -> None:
        self.shard_id = shard_id
        self.fatal: str | None = None
        """The fatal parse-error detail once ``run`` returned because of it (MD12)."""
        self._core = core
        self._transport = transport
        self._publish = publish
        self._clock = clock
        self._cfg = cfg
        self._sleep = sleep
        self._rng = rng
        self._stats = stats
        self._main: asyncio.Task[None] | None = None
        self._stopping: asyncio.Task[None] | None = None
        self._bus_closed = False
        self._conn: WsConnection | None = None
        self._attempts = 0
        self._k = 0
        self._lock = asyncio.Lock()
        self._pending: deque[EventBase] = deque()
        """Computed events not yet published, in compute order."""
        # Per-connection state shared by the tasks.
        self._queue: deque[str] = deque()
        self._wake = asyncio.Event()
        self._overflow = False
        self._tick_due = False
        self._last_frame = clock.now()

    # --- public ----------------------------------------------------------------------------

    async def run(self) -> None:
        """Connect and reconnect until stopped, the bus closes, or a fatal hand-off."""
        if self._main is not None:
            raise RuntimeError("ShardConnection.run() is already running or has run")
        if self._stopping is not None:
            return
        main = self._main = asyncio.create_task(self._loop())
        try:
            await main
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            # Cancelled by stop(), which finishes the shutdown.

    async def stop(
        self, reason: FeedReason = FeedReason.SHUTDOWN, detail: str | None = None
    ) -> None:
        """End ``run`` and never reconnect. Idempotent; a concurrent call waits for the first."""
        if self._stopping is None:
            self._stopping = asyncio.create_task(self._stop(reason, detail))
        await asyncio.shield(self._stopping)

    async def apply(self, actions: Actions) -> None:
        """Carry out actions made outside the runner (``add_tokens``/``remove_tokens``).

        Frames are dropped while not connected: the core already recorded the change and the
        next opening frame covers it.
        """
        await self._carry(actions, self._conn)

    # --- reconnect loop --------------------------------------------------------------------

    async def _stop(self, reason: FeedReason, detail: str | None) -> None:
        main = self._main
        if main is not None and not main.done():
            main.cancel()
            await asyncio.wait({main})
        try:
            if not self._bus_closed:
                await self._carry(self._core.on_disconnected(reason, detail))
        except BusClosedError:
            self._bus_closed = True
        finally:
            await self._close()

    async def _loop(self) -> None:
        try:
            while True:
                conn = await self._connect()
                try:
                    started = self._clock.now()
                    end = await self._session(conn, f"s{self.shard_id}.c{self._attempts}")
                    _log.warning(
                        "shard %d: disconnected: %s %s", self.shard_id, end.reason, end.detail
                    )
                    if end.fatal:
                        self.fatal = end.detail
                    await self._carry(self._core.on_disconnected(end.reason, end.detail))
                finally:
                    await self._close()
                if end.fatal:
                    return
                if self._clock.now() - started >= self._cfg.backoff_reset_after:
                    self._k = 0
                await self._backoff()
        except BusClosedError:
            self._bus_closed = True

    async def _connect(self) -> WsConnection:
        """Connect, backing off after each failure."""
        while True:
            try:
                conn = await self._transport.connect(self._cfg.ws_url)
            except Exception as exc:
                _log.warning("shard %d: connect failed: %r", self.shard_id, exc)
                await self._backoff()
                continue
            self._conn = conn
            self._attempts += 1
            if self._attempts > 1:
                self._stats.reconnects += 1
            return conn

    async def _backoff(self) -> None:
        cfg = self._cfg
        cap = _seconds(cfg.backoff_max)
        base = _seconds(cfg.backoff_initial) * cfg.backoff_multiplier**self._k
        if base < cap:
            self._k += 1
        jitter = 1 + cfg.backoff_jitter * (2 * Decimal(self._rng()) - 1)
        await self._sleep(float(min(cap, base) * jitter))

    async def _session(self, conn: WsConnection, conn_id: str) -> _End:
        self._queue.clear()
        self._overflow = False
        self._tick_due = False
        try:
            await self._carry(self._core.on_connected(conn_id), conn)
        except Exception as exc:
            return _end_from(exc)
        self._last_frame = self._clock.now()  # a slow CONNECTED publish is not silence
        *others, processor = tasks = [
            asyncio.create_task(coro)
            for coro in (self._read(conn), self._ping(conn), self._tick(), self._process(conn))
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in others:
                task.cancel()
            async with self._lock:  # let the processor finish its current carry
                processor.cancel()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        first = next(t for t in tasks if not t.cancelled())
        exc = first.exception()
        return first.result() if exc is None else _end_from(exc)

    async def _close(self) -> None:
        """Close the socket. ``_conn`` is cleared only once ``close()`` returns, so a
        cancelled close is retried by the next call."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # --- tasks -----------------------------------------------------------------------------

    async def _read(self, conn: WsConnection) -> _End:
        while True:
            text = await conn.recv()
            self._last_frame = self._clock.now()
            if len(self._queue) >= self._cfg.inbound_queue_max:
                self._queue.clear()
                self._overflow = True
                self._stats.inbound_overflows += 1
            self._queue.append(text)
            self._wake.set()

    async def _ping(self, conn: WsConnection) -> _End:
        next_ping = self._clock.now() + self._cfg.ping_interval
        while True:
            now = self._clock.now()
            deadline = self._last_frame + self._cfg.pong_timeout
            if now >= deadline:
                return _End(FeedReason.PING_TIMEOUT, None)
            if now >= next_ping:
                await conn.send(PING)
                next_ping = now + self._cfg.ping_interval  # no burst after a stall
            await self._sleep((min(next_ping, deadline) - now).total_seconds())

    async def _tick(self) -> _End:
        while True:
            await self._sleep(TICK_SECONDS)
            self._tick_due = True
            self._wake.set()

    async def _process(self, conn: WsConnection) -> _End:
        while True:
            if self._overflow:
                self._overflow = False
                # Interim (M5): every token that is not awaiting, until M6 names them.
                await self._carry_checked(self._core.on_overflow(None), conn)
                continue
            if self._tick_due:
                self._tick_due = False
                await self._carry_checked(self._core.on_tick(), conn)
                continue
            if self._queue:
                msgs = parse_frame(self._queue.popleft())
                # Interim (M5): processing time stands in for the receive time until M6.
                actions = self._core.on_frame(msgs, received_at=self._clock.now())
                await self._carry_checked(actions, conn)
                continue
            self._wake.clear()
            await self._wake.wait()

    # --- carrying out actions --------------------------------------------------------------

    async def _carry(self, actions: Actions, conn: WsConnection | None = None) -> None:
        """Send ``actions`` on ``conn`` (if given), then publish every pending event.

        Call right after computing ``actions``: the events are queued and the lock is taken
        before anything else can run. A send on a closed socket is skipped; the reader sees
        the close and the runner reconnects.
        """
        self._pending.extend(actions.publish)
        async with self._lock:
            if conn is not None:
                with contextlib.suppress(WsClosed):
                    for frame in actions.send:
                        await conn.send(frame)
            while self._pending:
                await self._publish(self._pending[0])
                self._pending.popleft()

    async def _carry_checked(self, actions: Actions, conn: WsConnection) -> None:
        """``_carry``, then hand off a fatal parse error (MD12)."""
        await self._carry(actions, conn)
        if actions.fatal is not None:
            raise _FatalError(actions.fatal)
