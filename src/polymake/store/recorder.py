"""Recorder: writes every event on the bus into the event store (plan S16, S17, O6, CF1, CF7).

Depends only on the ``EventBus`` and ``EventStore`` Protocols. A reader task pulls from a
``subscribe_all`` subscription (``BLOCK`` policy) into a small bounded buffer, and a
writer task drains that buffer in opportunistic batches of up to ``batch_max`` through
``append_many``.

Write-failure policy (CF7, with the "unwritable file vs bad event" amendment):

1. A failed batch is retried unchanged up to ``max_attempts`` times in total, sleeping
   with exponential backoff (0.05s, doubling, capped) after each failed attempt. This is
   safe because the store treats a re-appended identical event as a no-op (O7).
2. If every attempt fails, each event of the batch is retried once on its own, so good
   events are still stored.
3. If no single-event write of the batch succeeds, the file is treated as unwritable
   (disk full, database locked, I/O error), not as bad data: one ERROR names the number
   of events dropped and the whole batch is counted in ``Recorder.abandoned`` (not
   ``failed``), whatever its size. For a batch of at least 3 events the fallback stops
   early once the first 3 singles have all failed. Such a batch is a failed batch.
4. Otherwise (at least one single succeeded), each event that failed is logged at
   ERROR (with its ``event_id`` and type) and counted in ``Recorder.failed``; failures
   seen before the first success are held back and resolved this way once it happens.
   The batch is not a failed batch: like a clean batch, it resets the consecutive
   counter.
5. Every event the recorder pulled ends up in exactly one of stored, ``failed`` or
   ``abandoned``.
6. After ``max_consecutive_failures`` failed batches in a row, or once ``failed``
   reaches ``max_failed_events``, the recorder trips: it stops writing, ends its
   reader, counts every event it still holds (the unattempted rest of the current
   batch, its buffer and any event the reader holds) in ``abandoned``, logs CRITICAL
   with that count, closes its subscription so a ``BLOCK`` subscriber cannot freeze the
   bus, and ``stop()`` raises ``RecorderFailedError``. Events still queued inside the
   bus subscription are invisible to the recorder and are not counted.

Unexpected task errors: if the writer dies, the reader is cancelled, every event the
recorder holds is counted in ``abandoned``, the subscription is closed and ``stop()``
re-raises the error. If the reader dies, the writer is left running: it flushes what is
already buffered, then closes the subscription, and ``stop()`` re-raises the reader's
error.

Shutdown order (CF6): stop the feeds, then ``bus.close(drain=True)``, then
``Recorder.stop()``, then ``store.close()``. The recorder never closes its own
subscription on the normal path: ``stop()`` waits until the reader sees end-of-stream
(the bus closed and its queue drained) and the writer has written every buffered event.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

from polymake.contracts.bus import BackpressurePolicy, BusClosedError, EventBus, Subscription
from polymake.contracts.store import STORE_LOGGER_NAME, EventStore
from polymake.events.base import EventBase
from polymake.events.marketdata import BookDelta, BookSnapshot

__all__ = [
    "RECORDER_SUBSCRIPTION_NAME",
    "Recorder",
    "RecorderConfig",
    "RecorderFailedError",
    "strip_book_raw",
]

RECORDER_SUBSCRIPTION_NAME: Final = "store.recorder"

_RETRY_INITIAL_S: Final = 0.05
_RETRY_MAX_S: Final = 5.0
_UNWRITABLE_PROBE: Final = 3
"""Leading single-event writes that must all fail for a batch to count as unwritable."""

logger = logging.getLogger(f"{STORE_LOGGER_NAME}.recorder")


class RecorderFailedError(Exception):
    """Raised by ``Recorder.stop()`` after the recorder tripped on write failures (CF7)."""


class RecorderConfig(BaseModel):
    """Recorder settings. Frozen; a future config loader builds it via ``model_validate``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    batch_max: int = Field(default=500, ge=1, strict=True)
    """Upper bound on events per ``append_many`` call."""
    retain_raw_book_events: bool = True
    """Keep ``payload.raw`` on ``book.snapshot`` / ``book.delta`` events (O6)."""
    max_attempts: int = Field(default=3, ge=1, strict=True)
    """Total ``append_many`` attempts per batch before falling back to per-event writes."""
    max_consecutive_failures: int = Field(default=5, ge=1, strict=True)
    """Failed batches in a row that trip the recorder (CF7)."""
    max_failed_events: int = Field(default=100, ge=1, strict=True)
    """Total failed events that trip the recorder (CF7)."""


def strip_book_raw(event: EventBase) -> EventBase:
    """Return ``event`` with ``payload.raw`` cleared if it is a book event.

    Deterministic, so a re-recorded event stays an identical duplicate. Every other
    field, including ``event_id``, is unchanged.
    """
    if isinstance(event, BookSnapshot | BookDelta) and event.payload.raw is not None:
        return event.model_copy(update={"payload": event.payload.model_copy(update={"raw": None})})
    return event


class _EndOfStream:
    """Wake-up marker put in the buffer (if there is room) once the reader finishes.

    The authoritative end-of-stream signal is the reader's ``ended`` event; the marker
    only wakes a writer that is blocked on an empty buffer.
    """


_END: Final = _EndOfStream()


class Recorder:
    def __init__(
        self,
        bus: EventBus,
        store: EventStore,
        config: RecorderConfig | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._bus = bus
        self._store = store
        self._config = config if config is not None else RecorderConfig()
        self._sleep = sleep
        self._subscription: Subscription[EventBase] | None = None
        self._buffer: asyncio.Queue[EventBase | _EndOfStream] | None = None
        self._reader: asyncio.Task[None] | None = None
        self._writer: asyncio.Task[None] | None = None
        self._ended: asyncio.Event | None = None
        self._tasks: tuple[asyncio.Task[None], ...] = ()
        """Both tasks, kept after ``stop()`` so ``wait_finished()`` still works."""
        self._started = False
        self._failed = 0
        self._abandoned = 0
        self._consecutive_failed_batches = 0
        self._failure: RecorderFailedError | None = None
        self._aborting = False
        self._reader_died = False
        self._held: EventBase | None = None
        """The event the reader took from the subscription but has not buffered yet."""
        self._unresolved = 0
        """Events of the writer's current batch not yet written, failed or abandoned."""

    @property
    def config(self) -> RecorderConfig:
        return self._config

    @property
    def failed(self) -> int:
        """Bad events: failed on their own while others in the same batch were written (CF7)."""
        return self._failed

    @property
    def abandoned(self) -> int:
        """Events dropped without being judged bad (CF7 amendment).

        Counts whole batches given up because the store looked unwritable, and every
        event the recorder still held (unattempted, buffered or held by the reader) when
        it tripped or stopped on an error. Events dropped because ``stop()`` itself was
        cancelled are not counted.
        """
        return self._abandoned

    async def start(self) -> None:
        if self._started:
            raise RuntimeError("Recorder.start() called twice")
        self._started = True
        self._subscription = self._bus.subscribe_all(
            name=RECORDER_SUBSCRIPTION_NAME, policy=BackpressurePolicy.BLOCK
        )
        # Bounded so a slow store still pushes back on the bus (BLOCK, R1).
        self._buffer = asyncio.Queue(maxsize=self._config.batch_max)
        self._ended = asyncio.Event()
        self._writer = asyncio.create_task(
            self._guard_writer(self._write_loop(self._buffer, self._ended))
        )
        self._reader = asyncio.create_task(
            self._guard_reader(self._read_loop(self._subscription, self._buffer, self._ended))
        )
        self._tasks = (self._writer, self._reader)

    async def wait_finished(self) -> None:
        """Return once the reader and writer tasks have both ended, for any reason.

        That is the normal end after ``bus.close(drain=True)``, a trip (CF7) or a task
        error. Never raises the outcome; ``stop()`` still reports it. Safe to call
        concurrently, and cancelling a waiter does not affect the recorder. Raises
        ``RuntimeError`` if called before ``start()``.
        """
        if not self._started:
            raise RuntimeError("Recorder.wait_finished() called before start()")
        await asyncio.wait(self._tasks)

    async def stop(self) -> None:
        """Wait until every event delivered to the recorder has been written.

        Does not close the subscription (CF6). Call it after ``bus.close(drain=True)``;
        it returns once the reader has seen end-of-stream and the writer has flushed the
        buffer. Called while the bus is still open, it simply waits, so callers that need
        a bound should wrap it in ``asyncio.wait_for``.

        If the recorder tripped on write failures (CF7), the subscription has already
        been closed and both tasks have ended; ``stop()`` then raises
        ``RecorderFailedError`` (on this and every later call).

        If the writer died on an unexpected exception, it has already cancelled the
        reader, counted the events it held in ``abandoned`` and closed the subscription.
        If the reader died, the writer has flushed the buffered events and then closed
        the subscription. Either way ``stop()`` re-raises the exception (the reader's
        first if both died). If the reader dies and the writer later trips, the
        ``RecorderFailedError`` wins and the reader's error is only logged.

        If ``stop()`` itself is cancelled (for example by ``asyncio.wait_for``), the
        reader and writer tasks are cancelled and awaited, and the abandoned subscription
        is closed so a ``BLOCK`` subscriber cannot stall the bus, before the cancellation
        propagates. The close still happens if ``stop()`` is cancelled again meanwhile.
        """
        if self._subscription is None:
            if self._failure is not None:
                raise self._failure
            return
        subscription = self._subscription
        tasks = [t for t in (self._reader, self._writer) if t is not None]
        try:
            if tasks:
                await asyncio.wait(tasks)
        except asyncio.CancelledError:
            try:
                await _cancel_and_wait(tasks)
            finally:
                await _close_shielded(subscription)
            raise
        finally:
            self._subscription = None
            self._reader = None
            self._writer = None
        if self._failure is not None:
            raise self._failure
        for task in tasks:
            if not task.cancelled() and (exc := task.exception()) is not None:
                raise exc

    async def _guard_reader(self, body: Coroutine[Any, Any, None]) -> None:
        """Run the reader loop; on an unexpected exception, let the writer flush.

        The read loop's ``finally`` marks end-of-stream, so the writer drains the buffer
        and then closes the subscription (see ``_guard_writer``). The exception is
        re-raised for ``stop()``. End-of-stream and cancellation are not unexpected.
        """
        try:
            await body
        except Exception as exc:
            if not self._aborting:
                self._reader_died = True
                lost = self._take_held()
                self._abandoned += lost
                logger.error(
                    "recorder reader died; %d held events abandoned; flushing buffered "
                    "events before closing the subscription",
                    lost,
                    exc_info=exc,
                )
            raise

    async def _guard_writer(self, body: Coroutine[Any, Any, None]) -> None:
        """Run the writer loop; on an unexpected exception, abort the recorder.

        A trip and cancellation are not unexpected. Anything else cancels and awaits the
        reader, counts every event still held in ``abandoned``, closes the subscription
        (so a ``BLOCK`` subscriber cannot freeze the bus) and re-raises for ``stop()``.
        After a normal end following a reader death, closes the subscription.
        """
        try:
            await body
        except Exception as exc:
            if not self._aborting:
                self._aborting = True
                lost = 0
                try:
                    reader = self._reader
                    if reader is not None:
                        await _cancel_and_wait([reader])
                    lost = self._collect_abandoned()
                finally:
                    if self._subscription is not None:
                        await _close_shielded(self._subscription)
                logger.error(
                    "recorder writer died; %d events abandoned; closed subscription",
                    lost,
                    exc_info=exc,
                )
            raise
        if self._reader_died and self._subscription is not None:
            await _close_shielded(self._subscription)

    def _take_held(self) -> int:
        """Drop the event the reader holds, if any; return how many were dropped."""
        if self._held is None:
            return 0
        self._held = None
        return 1

    def _collect_abandoned(self) -> int:
        """Count (and drop) every event the recorder still holds; add it to ``abandoned``.

        Call only once the reader has finished. Covers the unattempted rest of the
        writer's current batch, the buffer and the reader's held event.
        """
        lost = self._unresolved + self._take_held()
        self._unresolved = 0
        buffer = self._buffer
        if buffer is not None:
            while not buffer.empty():
                if not isinstance(buffer.get_nowait(), _EndOfStream):
                    lost += 1
        self._abandoned += lost
        return lost

    async def _read_loop(
        self,
        subscription: Subscription[EventBase],
        buffer: asyncio.Queue[EventBase | _EndOfStream],
        ended: asyncio.Event,
    ) -> None:
        try:
            while True:
                try:
                    event = await subscription.get()
                except BusClosedError:
                    return
                self._held = event
                if not self._config.retain_raw_book_events:
                    event = strip_book_raw(event)
                    self._held = event
                await buffer.put(event)
                self._held = None
        finally:
            # Never block here: the buffer may be full and the writer may be gone.
            ended.set()
            with contextlib.suppress(asyncio.QueueFull):
                buffer.put_nowait(_END)

    async def _write_loop(
        self, buffer: asyncio.Queue[EventBase | _EndOfStream], ended: asyncio.Event
    ) -> None:
        done = False
        while not done:
            # Checked with no await in between, so a writer only blocks on an empty
            # buffer while the reader is still running; the reader's wake-up marker
            # always fits in an empty buffer.
            if buffer.empty() and ended.is_set():
                return
            first = await buffer.get()
            if isinstance(first, _EndOfStream):
                return
            batch: list[EventBase] = [first]
            while len(batch) < self._config.batch_max and not buffer.empty():
                item = buffer.get_nowait()
                if isinstance(item, _EndOfStream):
                    done = True
                    break
                batch.append(item)
            self._unresolved = len(batch)
            if not await self._write_batch(batch):
                await self._trip()
                return
            self._unresolved = 0

    async def _write_batch(self, batch: list[EventBase]) -> bool:
        """Write ``batch`` under the CF7 policy. Returns False if the recorder must trip.

        On a trip, ``_unresolved`` is left at the number of events never resolved (not
        stored, failed or abandoned), which ``_trip`` then counts in ``abandoned``.
        """
        if await self._append_with_retry(batch):
            self._unresolved = 0
            self._consecutive_failed_batches = 0
            return True
        outcome = await self._write_singly(batch)
        if outcome is None:
            return False
        self._unresolved = 0
        if outcome:
            # At least one write succeeded: not a failed batch (CF7 clarification).
            self._consecutive_failed_batches = 0
            return True
        self._consecutive_failed_batches += 1
        if self._consecutive_failed_batches >= self._config.max_consecutive_failures:
            self._failure = RecorderFailedError(
                f"recorder tripped: {self._consecutive_failed_batches} consecutive failed "
                f"batches reached max_consecutive_failures="
                f"{self._config.max_consecutive_failures}"
            )
            return False
        return True

    async def _write_singly(self, batch: list[EventBase]) -> bool | None:
        """Per-event fallback. Returns whether any single-event write succeeded.

        Returns None if ``max_failed_events`` was reached (the recorder must trip); then
        ``_unresolved`` is the number of held-back plus unattempted events, and no
        further event is written.

        Failures seen before the first success are held back. On the first success they
        are recorded as bad events (``failed``); if no write succeeds, the batch is
        unwritable and all of it goes to ``abandoned``. A batch of at least
        ``_UNWRITABLE_PROBE`` events stops early once that many leading singles failed.
        """
        pending: list[tuple[EventBase, Exception]] = []
        succeeded = False
        for i, event in enumerate(batch):
            remaining = len(batch) - i - 1
            self._unresolved = len(pending) + len(batch) - i
            error: Exception | None = None
            try:
                await self._store.append_many([event])
            except Exception as exc:
                error = exc
            if error is None:
                self._unresolved = len(pending) + remaining
                if not succeeded:
                    succeeded = True
                    if self._resolve_pending_as_failed(pending, remaining):
                        return None
                continue
            if succeeded:
                self._unresolved = remaining
                if self._record_failed(event, error):
                    return None
                continue
            pending.append((event, error))
            self._unresolved = len(pending) + remaining
            if len(batch) >= _UNWRITABLE_PROBE and len(pending) == _UNWRITABLE_PROBE:
                self._abandon_unwritable(batch, len(pending), error)
                return False
        if not succeeded:
            self._abandon_unwritable(batch, len(pending), pending[-1][1])
            return False
        return True

    def _resolve_pending_as_failed(
        self, pending: list[tuple[EventBase, Exception]], remaining: int
    ) -> bool:
        """Record held-back failures as bad events. Returns True if the recorder trips.

        Keeps ``_unresolved`` at the held-back events not yet recorded plus the
        ``remaining`` unattempted events of the batch.
        """
        for n, (held_event, held_error) in enumerate(pending, start=1):
            self._unresolved = len(pending) - n + remaining
            if self._record_failed(held_event, held_error):
                return True
        pending.clear()
        return False

    def _abandon_unwritable(self, batch: list[EventBase], attempted: int, error: Exception) -> None:
        """Count the whole batch in ``abandoned``: no single-event write succeeded."""
        self._unresolved = 0
        self._abandoned += len(batch)
        logger.error(
            "store looks unwritable: no single-event write succeeded (%d attempted); "
            "abandoning all %d events of this batch",
            attempted,
            len(batch),
            exc_info=error,
        )

    def _record_failed(self, event: EventBase, error: Exception) -> bool:
        """Log and count one bad event. Returns True if ``max_failed_events`` is reached."""
        logger.error(
            "dropping event %s (%s): write failed after %d batch attempts and a per-event retry",
            event.event_id,
            event.type,
            self._config.max_attempts,
            exc_info=error,
        )
        self._failed += 1
        if self._failed >= self._config.max_failed_events:
            self._failure = RecorderFailedError(
                f"recorder tripped: {self._failed} failed events reached "
                f"max_failed_events={self._config.max_failed_events}"
            )
            return True
        return False

    async def _append_with_retry(self, batch: list[EventBase]) -> bool:
        """Try ``append_many(batch)`` up to ``max_attempts`` times with backoff."""
        delay = _RETRY_INITIAL_S
        for attempt in range(1, self._config.max_attempts + 1):
            try:
                await self._store.append_many(batch)
                return True
            except Exception:
                if attempt < self._config.max_attempts:
                    logger.warning(
                        "append_many of %d events failed (attempt %d of %d); backing off %.2fs",
                        len(batch),
                        attempt,
                        self._config.max_attempts,
                        delay,
                        exc_info=True,
                    )
                else:
                    logger.warning(
                        "append_many of %d events failed (attempt %d of %d); "
                        "falling back to per-event writes after %.2fs",
                        len(batch),
                        attempt,
                        self._config.max_attempts,
                        delay,
                        exc_info=True,
                    )
            await self._sleep(delay)
            delay = min(delay * 2, _RETRY_MAX_S)
        return False

    async def _trip(self) -> None:
        """Stop recording after too many write failures (CF7).

        Runs in the writer task: ends the reader, counts every event still held in
        ``abandoned``, logs CRITICAL with that count, then closes the subscription so the
        bus is not blocked by an abandoned ``BLOCK`` subscriber.
        """
        assert self._failure is not None
        self._aborting = True
        reader = self._reader
        if reader is not None and not reader.done():
            reader.cancel()
            await asyncio.wait([reader])
        lost = self._collect_abandoned()
        logger.critical(
            "%s; %d held events abandoned at the trip, %d abandoned in total; closing "
            "subscription and stopping the recorder",
            self._failure,
            lost,
            self._abandoned,
        )
        if self._subscription is not None:
            await self._subscription.close()


async def _cancel_and_wait(tasks: list[asyncio.Task[None]]) -> None:
    """Cancel ``tasks`` and wait until every one has finished."""
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks)


async def _close_shielded(subscription: Subscription[EventBase]) -> None:
    """Close ``subscription``; cancelling the caller cannot interrupt the close itself."""
    await asyncio.shield(asyncio.ensure_future(subscription.close()))
