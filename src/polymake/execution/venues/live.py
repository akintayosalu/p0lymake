"""Quote source over live market-data events, read with the backtest's book rules.

Answers exactly like ``simulated.quote_from`` over what it has received (own book, else
the binary sibling's complement, CF21 via ``book_at``), so paper and backtest read books
the same way. Memory is bounded: per token only the band events since its latest
snapshot and within ``BAND_LOOKBACK`` of its newest event; feed statuses only if breaking
and within ``BAND_LOOKBACK`` of the newest market-data event. Queries are assumed to be
near the newest event (paper asks at "now"); older times may see a pruned history.

The first-book wait only works if market-data events reach ``handle`` from their own task,
not through the same serial dispatcher whose handler is awaiting ``quote``: otherwise the
snapshot cannot arrive during the wait and every first quote times out to ``no_book``.

Liveness differs from the backtest in one way: while a market-feed connection of this process
is open (``CONNECTED`` or ``SUBSCRIBED`` seen, no ``DISCONNECTED`` and no ``STARTED`` or
``STOPPED`` since), the feed counts as alive at ``clock.now()``, so a quiet book still quotes.
Otherwise the newest market-data event is the liveness mark, as in the backtest. Token-level
breaks (resync, unsubscribe) still void that token's book through ``book_at``.

Plan: docs/plans/phase4-paper.md step E1 (PD1 b).
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

from polymake.contracts.clock import Clock
from polymake.contracts.venue import NoQuote, Quote
from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK, BREAKING_KINDS, BandDelta, BandEvent, BandSnapshot
from polymake.events.feed import FeedName, FeedStatus, FeedStatusKind
from polymake.events.market import MarketDiscovered
from polymake.events.marketdata import TradeObserved
from polymake.execution.venues.simulated import quote_from

__all__ = ["FIRST_BOOK_WAIT", "LiveQuoteSource"]

FIRST_BOOK_WAIT: Final = timedelta(seconds=10)
_AFTER: Final = timedelta(microseconds=1)


@dataclass
class _Awaiting:
    deadline: datetime
    arrived: asyncio.Event = field(default_factory=asyncio.Event)
    snapshot_ts: datetime | None = None


class LiveQuoteSource:
    def __init__(self, clock: Clock, *, first_book_wait: timedelta = FIRST_BOOK_WAIT) -> None:
        self._clock = clock
        self._first_book_wait = first_book_wait
        self._bands: dict[str, list[BandEvent]] = {}
        self._feed: deque[FeedStatus] = deque()
        self._siblings: dict[str, str] = {}
        self._latest: datetime | None = None
        self._awaiting: dict[str, _Awaiting] = {}
        self._open: set[str] = set()
        """Market-feed connection ids open now."""

    @property
    def accepts(self) -> tuple[type[EventBase], ...]:
        return (BandSnapshot, BandDelta, FeedStatus, TradeObserved, MarketDiscovered)

    async def handle(self, event: EventBase) -> Sequence[EventBase]:
        if isinstance(event, MarketDiscovered):
            tokens = [o.token_id for o in event.payload.market.outcomes]
            if len(tokens) == 2:
                self._siblings[tokens[0]], self._siblings[tokens[1]] = tokens[1], tokens[0]
            return ()
        if isinstance(event, BandSnapshot | BandDelta):
            self._add_band(event)
        elif isinstance(event, FeedStatus):
            p = event.payload
            if p.feed is FeedName.CLOB_MARKET:
                self._track(event)
                if p.kind in BREAKING_KINDS:
                    self._feed.append(event)
        elif not isinstance(event, TradeObserved):
            return ()
        if self._latest is None or event.ts > self._latest:
            self._latest = event.ts
        while self._feed and self._feed[0].ts < self._latest - BAND_LOOKBACK:
            self._feed.popleft()
        return ()

    def expect(self, token_ids: Iterable[str]) -> None:
        """Quotes for these tokens wait up to ``first_book_wait`` from now for a snapshot."""
        deadline = self._clock.now() + self._first_book_wait
        for token_id in token_ids:
            self._awaiting[token_id] = _Awaiting(deadline)

    async def quote(self, token_id: str, at: datetime) -> Quote | NoQuote:
        if token_id in self._awaiting:
            at = await self._first_snapshot(token_id, at)
        sibling = self._siblings.get(token_id)
        alive = self._latest
        if self._open:
            now = self._clock.now()
            alive = now if alive is None else max(alive, now)
        return quote_from(
            self._bands.get(token_id, ()),
            self._bands.get(sibling, ()) if sibling is not None else (),
            at=at,
            feed_events=self._feed,
            recorder_alive_at=alive,
        )

    def _track(self, status: FeedStatus) -> None:
        p = status.payload
        if p.kind in (FeedStatusKind.STARTED, FeedStatusKind.STOPPED):
            self._open.clear()
        elif p.connection_id is None:
            return
        elif p.kind in (FeedStatusKind.CONNECTED, FeedStatusKind.SUBSCRIBED):
            self._open.add(p.connection_id)
        elif p.kind is FeedStatusKind.DISCONNECTED:
            self._open.discard(p.connection_id)

    def _add_band(self, event: BandEvent) -> None:
        token_id = event.payload.token_id
        if isinstance(event, BandSnapshot):
            self._bands[token_id] = [event]
            if (waiter := self._awaiting.pop(token_id, None)) is not None:
                waiter.snapshot_ts = event.ts
                waiter.arrived.set()
            return
        band = self._bands.setdefault(token_id, [])
        band.append(event)
        start = event.ts - BAND_LOOKBACK
        if band[0].ts < start:
            band[:] = [e for e in band if e.ts >= start]

    async def _first_snapshot(self, token_id: str, at: datetime) -> datetime:
        """The time to quote at once the token's first snapshot arrived, else ``at``."""
        waiter = self._awaiting[token_id]
        remaining = (waiter.deadline - self._clock.now()).total_seconds()
        if remaining > 0:
            try:
                async with asyncio.timeout(remaining):
                    await waiter.arrived.wait()
            except TimeoutError:
                pass
        if waiter.snapshot_ts is None:
            if self._awaiting.get(token_id) is waiter:
                del self._awaiting[token_id]
            return at
        return max(at, self._clock.now(), waiter.snapshot_ts + _AFTER)
