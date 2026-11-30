"""Discovery service: the Gamma poller, the clock-only pass and the run loop.

Plan: docs/plans/phase1-discovery.md steps S12 (``poll``, ``evaluate``) and S13
(``run``, ``stop``); decisions OD4, OD10, OD13 and carry-forward notes CF8 to CF11.

This is the I/O edge of ``discovery/``: it reads Gamma through a ``GammaSource``,
time through a ``Clock`` and publishes through an ``EventBus``. Everything it
decides is delegated to the pure modules (mapping, lifecycle, emit, schedule).

Invariants:
- Each tick (``poll`` or ``evaluate``) reads ``clock.now()`` exactly once, at the
  start. Every event built in that tick has ``ts == now``.
- State is committed per published event, so a ``BusClosedError`` partway
  through a tick leaves the state consistent with what reached the bus, and a
  later tick never repeats a published event (S12 criterion 11).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from polymake.contracts.bus import BusClosedError, EventBus
from polymake.contracts.clock import Clock
from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.emit import build_events
from polymake.discovery.gamma_client import MAX_MARKET_IDS, GammaError, GammaSource
from polymake.discovery.gamma_parse import GammaParseError, parse_page, parse_sports
from polymake.discovery.lifecycle import WARN_UNPARSEABLE_KICKOFF, StepResult, step
from polymake.discovery.mapping import extract_observations
from polymake.discovery.model import DiscoveryState, LeagueRef, MarketObservation, Track
from polymake.discovery.rehydrate import rehydrate
from polymake.discovery.schedule import next_boundary
from polymake.events.base import EventBase
from polymake.events.primitives import LifecycleState

__all__ = ["DiscoveryConfigError", "DiscoveryService", "TickReport"]

logger = logging.getLogger(__name__)

WARN_NON_OBJECT_EVENT = "non_object_event"
"""A listing page held an ``events`` entry that was not a JSON object (dropped)."""

Sleep = Callable[[float], Awaitable[None]]


class DiscoveryConfigError(ValueError):
    """The configuration cannot work against Gamma (e.g. a league code missing from ``/sports``)."""


@dataclass(frozen=True)
class TickReport:
    """What one ``poll`` or ``evaluate`` did. Plan S12."""

    markets_seen: int = 0
    """Distinct markets mapped to an observation from the listings in this tick."""
    rejected: Counter[str] = field(default_factory=Counter[str])
    """Mapper rejections by reason."""
    warnings: Counter[str] = field(default_factory=Counter[str])
    """Warnings by name (``unparseable_kickoff``, ``identity_conflict``, ...)."""
    events_published: int = 0
    errors: tuple[str, ...] = ()
    """One entry per failed Gamma fetch (``/sports``, a league listing, a re-fetch
    batch) or per market whose events could not be built."""
    truncated: bool = False
    """True when some league listing stopped at ``max_pages`` with more pages left."""
    gamma_calls: int = 0
    """``GammaSource`` calls made in this tick, failed ones included."""


@dataclass
class _Tally:
    markets_seen: int = 0
    rejected: Counter[str] = field(default_factory=Counter[str])
    warnings: Counter[str] = field(default_factory=Counter[str])
    events_published: int = 0
    errors: list[str] = field(default_factory=lambda: list[str]())
    truncated: bool = False
    gamma_calls: int = 0

    def error(self, message: str) -> None:
        self.errors.append(message)

    def freeze(self) -> TickReport:
        return TickReport(
            markets_seen=self.markets_seen,
            rejected=Counter(self.rejected),
            warnings=Counter(self.warnings),
            events_published=self.events_published,
            errors=tuple(self.errors),
            truncated=self.truncated,
            gamma_calls=self.gamma_calls,
        )


class _FrozenClock:
    """A ``Clock`` stuck at one instant: every event of a tick gets the tick's ``now``."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


@dataclass(frozen=True)
class _Work:
    """One market to step in this tick."""

    market_id: str
    track: Track | None
    obs: MarketObservation | None
    result: StepResult


@dataclass(frozen=True)
class _Listing:
    """The outcome of listing every configured league once."""

    observations: dict[str, MarketObservation]
    failed_leagues: frozenset[str]


class DiscoveryService:
    """Market discovery (architecture component 1) over Gamma, the bus and a clock.

    Rehydrate state from the store before the first tick (OD10, CF11) and pass it
    as ``state``. Stop it first on shutdown (CF6, CF11): ``stop()``, then
    ``bus.close(drain=True)``.
    """

    def __init__(
        self,
        source: GammaSource,
        bus: EventBus,
        clock: Clock,
        cfg: DiscoveryConfig,
        *,
        state: DiscoveryState | None = None,
    ) -> None:
        self._source = source
        self._bus = bus
        self._clock = clock
        self._cfg = cfg
        self._tracks: dict[str, Track] = dict(state.tracks) if state is not None else {}
        self._leagues: tuple[LeagueRef, ...] | None = None
        self._tick_lock = asyncio.Lock()
        self._stop_requested = asyncio.Event()
        self._run_done = asyncio.Event()
        self._run_task: asyncio.Task[Any] | None = None
        self._unbuildable: set[str] = set()
        """Markets whose events failed to build since the last poll: ``evaluate`` skips
        them and the run loop does not wake for their boundaries."""

    @property
    def state(self) -> DiscoveryState:
        """A snapshot of the committed state."""
        return DiscoveryState(tracks=dict(self._tracks))

    # --- S13: run loop ----------------------------------------------------------------------

    async def run(self, *, sleep: Sleep = asyncio.sleep) -> None:
        """Poll at start-up and every ``poll_interval``; evaluate at every boundary between.

        Wakes at ``min(next_poll_at, next_boundary)``. ``next_poll_at`` is
        ``poll_interval`` after the start of the last poll attempt, failed or not,
        so Gamma is listed at most once per interval. A boundary that falls on a
        poll instant is handled by that poll.

        Returns on ``stop()`` or ``BusClosedError``. ``DiscoveryConfigError``
        propagates. Any other error is logged at ERROR and the loop goes on at its
        next scheduled wake; after a failed ``evaluate`` it waits for the next poll
        instead of retrying the boundary (no spin).
        """
        self._run_task = asyncio.current_task()
        try:
            await self._loop(sleep)
        finally:
            self._run_done.set()

    async def stop(self, timeout: float | None = None) -> None:
        """Make ``run`` return after the current tick, interrupting any sleep. Idempotent.

        Called from outside the run loop, it waits until ``run`` has returned, so
        nothing is published after it returns. Called from inside a tick, it only
        requests the stop.

        ``timeout`` (seconds) bounds that wait. When it expires with the tick still
        in progress, ``stop`` logs a WARNING and returns; ``run`` keeps going until
        its tick ends. ``None`` waits for as long as the tick takes. With the bus's
        BLOCK backpressure policy, a publish to a stalled subscriber can stall the
        tick, and so ``stop()`` with ``timeout=None``.
        """
        self._stop_requested.set()
        task = self._run_task
        if task is None or task.done() or asyncio.current_task() is task:
            return
        waiter = asyncio.ensure_future(self._run_done.wait())
        done, _ = await asyncio.wait({waiter}, timeout=timeout)
        if not done:
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter
            logger.warning(
                "discovery: stop() timed out after %ss with a tick still in progress; "
                "run() will return when that tick ends",
                timeout,
            )

    async def _loop(self, sleep: Sleep) -> None:
        interval = self._cfg.poll_interval
        next_poll_at: datetime | None = None
        backoff = False
        while not self._stop_requested.is_set():
            tick_now = self._read_now()
            if next_poll_at is None or tick_now >= next_poll_at:
                next_poll_at = tick_now + interval
                backoff = False
                tick, name = self.poll, "poll"
            else:
                tick, name = self.evaluate, "evaluate"
            try:
                await tick()
            except BusClosedError:
                logger.info("discovery: bus closed during %s; run loop ends", name)
                return
            except DiscoveryConfigError:
                raise
            except Exception:
                logger.exception("discovery: %s failed unexpectedly", name)
                if name == "evaluate":
                    backoff = True  # cannot be pinned to a market: wait for the next poll
            if self._stop_requested.is_set():
                return
            now = self._read_now()
            wake = next_poll_at
            if not backoff:
                boundary = next_boundary(self._schedulable_state(), now=now, cfg=self._cfg)
                if boundary is not None and boundary <= tick_now:
                    # Spin guard: the tick just ran at tick_now and applied everything due
                    # then (unbuildable markets are excluded), so a boundary still at or
                    # before tick_now cannot make progress. Wait for the next poll.
                    backoff = True
                    logger.warning(
                        "discovery: next boundary %s is not after the %s at %s; "
                        "ignoring boundaries until the next poll at %s",
                        boundary.isoformat(),
                        name,
                        tick_now.isoformat(),
                        next_poll_at.isoformat(),
                    )
                elif boundary is not None and boundary < wake:
                    wake = boundary
            await self._sleep_unless_stopped(sleep, max(0.0, (wake - now).total_seconds()))

    def _schedulable_state(self) -> DiscoveryState:
        """The tracks whose boundaries the loop wakes for: all but the unbuildable ones."""
        if not self._unbuildable:
            return self.state
        return DiscoveryState(
            tracks={m: t for m, t in self._tracks.items() if m not in self._unbuildable}
        )

    async def _sleep_unless_stopped(self, sleep: Sleep, delay: float) -> None:
        sleeper = asyncio.ensure_future(sleep(delay))
        stopper = asyncio.ensure_future(self._stop_requested.wait())
        try:
            await asyncio.wait({sleeper, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleeper, stopper):
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if sleeper.done() and not sleeper.cancelled():
            sleeper.result()  # re-raise an error from the injected sleep

    # --- S12: ticks -------------------------------------------------------------------------

    async def poll(self) -> TickReport:
        """List Gamma once, step every market and publish the results.

        Raises ``DiscoveryConfigError`` (before publishing anything) when a
        configured league is missing from ``/sports``, and ``BusClosedError`` when
        the bus closes. Gamma failures are reported, not raised.
        """
        async with self._tick_lock:
            now = self._read_now()
            tally = _Tally()
            self._unbuildable.clear()  # the poll retries every market
            leagues = await self._resolve_leagues(tally)
            if leagues is None:
                # /sports failed: no listing, so every tracked market is clock-only.
                work = self._clock_only_work(now)
            else:
                listing = await self._list_leagues(leagues, now=now, tally=tally)
                await self._refetch_missing(listing, tally=tally)
                work = self._poll_work(listing, now=now)
            await self._publish(work, now=now, tally=tally)
            return tally.freeze()

    async def evaluate(self) -> TickReport:
        """The clock-only pass: step every non-resolved track with ``obs=None``.

        Makes no ``GammaSource`` call. Raises ``BusClosedError`` when the bus closes.
        """
        async with self._tick_lock:
            now = self._read_now()
            tally = _Tally()
            work = self._clock_only_work(now, skip=self._unbuildable)
            await self._publish(work, now=now, tally=tally)
            return tally.freeze()

    def _read_now(self) -> datetime:
        now = self._clock.now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock.now() must be timezone-aware")
        return now.astimezone(UTC)

    async def _resolve_leagues(self, tally: _Tally) -> tuple[LeagueRef, ...] | None:
        """The configured leagues with their tag ids; cached after the first success."""
        if self._leagues is not None:
            return self._leagues
        tally.gamma_calls += 1
        try:
            response = await self._source.get_sports()
            tags = parse_sports(response.text)
        except (GammaError, GammaParseError) as exc:
            message = f"/sports fetch failed: {exc}"
            logger.warning("discovery: %s", message)
            tally.error(message)
            return None
        missing = [lg.code for lg in self._cfg.leagues if lg.code not in tags]
        if missing:
            raise DiscoveryConfigError(
                f"configured league codes missing from Gamma /sports: {', '.join(missing)}"
            )
        self._leagues = tuple(
            LeagueRef(code=lg.code, sport=lg.sport, tag_id=tags[lg.code])
            for lg in self._cfg.leagues
        )
        return self._leagues

    async def _list_leagues(
        self, leagues: Sequence[LeagueRef], *, now: datetime, tally: _Tally
    ) -> _Listing:
        end_date_max = now + self._cfg.horizon + self._cfg.listing_end_slack
        observations: dict[str, MarketObservation] = {}
        failed: set[str] = set()
        for league in leagues:
            try:
                items = await self._list_league(league, end_date_max=end_date_max, tally=tally)
            except (GammaError, GammaParseError) as exc:
                message = f"listing failed for league {league.code!r}: {exc}"
                logger.warning("discovery: %s", message)
                tally.error(message)
                failed.add(league.code)
                continue
            # One call over every page of the league, so duplicates dedup across pages.
            extracted = extract_observations(items, league=league, cfg=self._cfg)
            tally.rejected.update(extracted.rejected)
            tally.warnings.update(extracted.warnings)
            for obs in extracted.observations:
                observations.setdefault(obs.info.market_id, obs)
        tally.markets_seen = len(observations)
        return _Listing(observations=observations, failed_leagues=frozenset(failed))

    async def _list_league(
        self, league: LeagueRef, *, end_date_max: datetime, tally: _Tally
    ) -> list[Mapping[str, Any]]:
        items: list[Mapping[str, Any]] = []
        cursor: str | None = None
        pages = 0
        while True:
            tally.gamma_calls += 1
            response = await self._source.list_events(
                tag_id=league.tag_id, after_cursor=cursor, end_date_max=end_date_max
            )
            page = parse_page(response.text)
            pages += 1
            items.extend(page.items)
            if page.skipped:
                tally.warnings[WARN_NON_OBJECT_EVENT] += page.skipped
            if page.next_cursor is None:
                return items
            if pages >= self._cfg.max_pages:
                tally.truncated = True
                logger.warning(
                    "discovery: listing for league %r truncated at max_pages=%d; "
                    "tracked markets not listed are re-fetched by id",
                    league.code,
                    self._cfg.max_pages,
                )
                return items
            cursor = page.next_cursor

    async def _refetch_missing(self, listing: _Listing, *, tally: _Tally) -> None:
        """Re-fetch tracked, non-resolved markets the listing did not return.

        F-ID (the by-id response shape) is unsettled, so the response is not
        parsed yet: these markets get clock-only steps (plan R5). Markets of a
        league whose listing failed are not re-fetched.
        """
        missing = sorted(
            mid
            for mid, track in self._tracks.items()
            if track.state is not LifecycleState.RESOLVED
            and mid not in listing.observations
            and track.info.league not in listing.failed_leagues
        )
        for start in range(0, len(missing), MAX_MARKET_IDS):
            batch = missing[start : start + MAX_MARKET_IDS]
            tally.gamma_calls += 1
            try:
                await self._source.get_markets(market_ids=batch)
            except GammaError as exc:
                message = f"re-fetch of {len(batch)} tracked markets failed: {exc}"
                logger.warning("discovery: %s", message)
                tally.error(message)
            # TODO(F-ID): parse the by-id body into observations once spike run 2
            # settles its envelope (S12 criterion 7).

    def _poll_work(self, listing: _Listing, *, now: datetime) -> list[_Work]:
        ids = set(listing.observations) | {
            mid for mid, t in self._tracks.items() if t.state is not LifecycleState.RESOLVED
        }
        return self._step_all(
            ((mid, self._tracks.get(mid), listing.observations.get(mid)) for mid in ids), now=now
        )

    def _clock_only_work(
        self, now: datetime, *, skip: Collection[str] = frozenset()
    ) -> list[_Work]:
        return self._step_all(
            (
                (mid, track, None)
                for mid, track in self._tracks.items()
                if track.state is not LifecycleState.RESOLVED and mid not in skip
            ),
            now=now,
        )

    def _step_all(
        self,
        markets: Iterable[tuple[str, Track | None, MarketObservation | None]],
        *,
        now: datetime,
    ) -> list[_Work]:
        """Step every market, then order by (kickoff, market_id), unknown kickoffs last."""
        work = [
            _Work(mid, track, obs, step(track, obs, now=now, cfg=self._cfg))
            for mid, track, obs in markets
        ]
        work.sort(key=_order_key)
        return work

    async def _publish(self, work: Sequence[_Work], *, now: datetime, tally: _Tally) -> None:
        clock = _FrozenClock(now)
        for item in work:
            result = item.result
            # The mapper already counted every unparseable kickoff it saw.
            tally.warnings.update(w for w in result.warnings if w != WARN_UNPARSEABLE_KICKOFF)
            if result.track is None:
                continue  # a new market that is not discovered (closed or beyond the horizon)
            if not result.outputs:
                self._tracks[item.market_id] = result.track
                continue
            try:
                events = build_events(
                    result.outputs, track_before=item.track, obs=item.obs, clock=clock
                )
            except ValueError as exc:
                message = f"could not build events for market {item.market_id!r}: {exc}"
                logger.error("discovery: %s; skipped until the next poll", message)
                tally.error(message)
                self._unbuildable.add(item.market_id)
                continue
            for index, event in enumerate(events):
                await self._bus.publish(event)
                tally.events_published += 1
                self._tracks[item.market_id] = _committed(item, events, index)


def _order_key(item: _Work) -> tuple[bool, datetime, str]:
    track = item.result.track
    kickoff = track.game_start_at if track is not None else None
    return (kickoff is None, kickoff or datetime.min.replace(tzinfo=UTC), item.market_id)


def _committed(item: _Work, events: Sequence[EventBase], index: int) -> Track:
    """The track to commit once ``events[: index + 1]`` are on the bus."""
    event_id = events[index].event_id
    if index == len(events) - 1:
        assert item.result.track is not None
        return item.result.track.model_copy(update={"last_event_id": event_id})
    if item.track is None:
        # A new market part-way through its batch: fold what was published, exactly
        # as a restart would (S10), so the next tick continues from there.
        return rehydrate(events[: index + 1])[0].tracks[item.market_id]
    raise AssertionError(
        f"step gave tracked market {item.market_id!r} {len(events)} outputs; S8 allows one"
    )
