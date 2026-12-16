"""Seed wallets from the sports leaderboard and fetch their positions incrementally.

Plan: docs/plans/phase2-wallets.md step S6 (with 5.3b C1 and C3). API facts:
docs/polymarket/data-api-wallets.md (DAA-RQ2 status runs, RQ5, RQ6 ``start``, RQ7 paging).

Every league is stored (OP9); only new or changed rows are emitted. Functions take
explicit keyword arguments, not ``WalletsConfig``.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from polymake.contracts import Clock
from polymake.events.base import EventBase
from polymake.events.primitives import Component, utc_now
from polymake.events.wallet import (
    PositionRun,
    WalletPosition,
    WalletPositionsFetched,
    WalletPositionsPayload,
)
from polymake.wallets.data_api import DataApiError, DataApiResponse, DataApiSource, iter_pages
from polymake.wallets.parse import DataApiParseError, league_of, parse_leaderboard, parse_position

__all__ = [
    "PAGE_CAP",
    "FetchReport",
    "fetch_wallet",
    "latest_positions",
    "run_fetch",
    "seed",
    "watermarks",
]

logger = logging.getLogger(__name__)

PAGE_CAP = 10
"""Most pages read per status run (OP10); hitting it sets ``capped``."""
_RUNS: tuple[PositionRun, ...] = ("REDEEMABLE", "REDEEMABLE_LOST", "CLOSED")
"""Fetch order; on a ``last_event_at`` tie the later run wins the dedupe."""
_START_SLACK = timedelta(days=1)
_MAX_LIMIT = 1000


@dataclass(frozen=True)
class FetchReport:
    seeded: int
    fetched: int
    failed: int
    """Wallets whose fetch failed (logged); the next run retries them."""
    capped: int
    requests: int
    """Calls to ``source.get``; HTTP retries inside the client are not counted."""
    new: int
    """Rows stored (new or changed)."""
    unchanged: int
    """Rows equal to the latest stored version (not stored again)."""
    bad_rows: int
    """Rows skipped because they failed to parse (C3)."""
    rows_by_league: Mapping[str, int]
    """New rows per ``league_of`` prefix; ``"untagged"`` for ``None``."""


async def seed(source: DataApiSource, *, periods: Iterable[str], top_n: int) -> list[str]:
    """Union of the top ``top_n`` sports-PnL wallets per period, in first-seen order."""
    seen: dict[str, None] = {}
    for period in periods:
        params = {
            "category": "sports",
            "sort_by": "PNL",
            "time_period": period,
            "limit": str(min(top_n, _MAX_LIMIT)),
        }
        got: list[str] = []
        cursor: str | None = None
        while len(got) < top_n:
            query = params if cursor is None else {**params, "cursor": cursor}
            wallets, cursor = parse_leaderboard((await source.get("/v2/leaderboard", query)).text)
            got += wallets
            if cursor is None or not wallets:
                break
        seen.update(dict.fromkeys(got[:top_n]))
    return list(seen)


@dataclass(frozen=True)
class _Fetched:
    event: WalletPositionsFetched
    unchanged: int
    bad_rows: int


async def _fetch(
    source: DataApiSource,
    wallet: str,
    *,
    since: datetime | None,
    known: Mapping[str, WalletPosition],
    now: datetime,
) -> _Fetched | None:
    best: dict[str, WalletPosition] = {}
    capped, bad_rows = False, 0
    try:
        for run in _RUNS:
            params = {
                "user": wallet,
                "status": run,
                "sort_by": "TIMESTAMP",
                "sort_direction": "DESC",
                "limit": str(_MAX_LIMIT),
            }
            # Unredeemed runs are read in full: their last_event_at precedes resolution.
            if run == "CLOSED" and since is not None:
                params["start"] = str(int((since - _START_SLACK).timestamp()))
            # Under OP10, an incremental CLOSED run that hits PAGE_CAP drops the oldest
            # changed rows in its window, and the watermark moves past them. Accepted: only
            # market-maker-scale wallets hit the cap, and the event is flagged ``capped``.
            pages = 0
            async for page in iter_pages(source, "/v2/positions", params, max_pages=PAGE_CAP):
                pages += 1
                capped |= pages == PAGE_CAP and page.next_cursor is not None
                for row in page.rows:
                    try:
                        pos = parse_position(row, run=run)
                    except DataApiParseError as exc:
                        bad_rows += 1
                        logger.debug("wallet %s: skipped bad %s row: %s", wallet, run, exc)
                        continue
                    cur = best.get(pos.token_id)
                    if cur is None or pos.last_event_at >= cur.last_event_at:
                        best[pos.token_id] = pos
    except (DataApiError, DataApiParseError) as exc:
        logger.warning("wallet %s: positions fetch failed: %s", wallet, exc)
        return None
    new = tuple(p for token_id, p in best.items() if known.get(token_id) != p)
    payload = WalletPositionsPayload(wallet=wallet, since=since, capped=capped, positions=new)
    event = WalletPositionsFetched(ts=now, source=Component.WALLETS, payload=payload)
    return _Fetched(event, unchanged=len(best) - len(new), bad_rows=bad_rows)


async def fetch_wallet(
    source: DataApiSource,
    wallet: str,
    *,
    since: datetime | None,
    known: Mapping[str, WalletPosition],
    now: datetime | None = None,
) -> WalletPositionsFetched | None:
    """One positions fetch for ``wallet``: new or changed rows only, or ``None`` on failure.

    ``known`` maps ``token_id`` to the latest stored row; ``since`` is the watermark for
    the CLOSED run's ``start``. ``now`` is the event ``ts`` (system clock if omitted).
    """
    ts = utc_now() if now is None else now
    got = await _fetch(source, wallet, since=since, known=known, now=ts)
    return None if got is None else got.event


def _positions(events: Iterable[EventBase]) -> list[WalletPositionsFetched]:
    return [e for e in events if isinstance(e, WalletPositionsFetched)]


def latest_positions(
    events: Iterable[EventBase],
) -> dict[tuple[str, str], WalletPosition]:
    """The latest stored row per ``(wallet, token_id)``, in event order."""
    return {
        (e.payload.wallet, p.token_id): p for e in _positions(events) for p in e.payload.positions
    }


def watermarks(events: Iterable[EventBase]) -> dict[str, datetime]:
    """Max ``last_event_at`` per wallet over stored rows of any run."""
    marks: dict[str, datetime] = {}
    for e in _positions(events):
        for p in e.payload.positions:
            mark = marks.get(e.payload.wallet)
            if mark is None or p.last_event_at > mark:
                marks[e.payload.wallet] = p.last_event_at
    return marks


class _Counting:
    """Counts requests made through a source."""

    def __init__(self, source: DataApiSource) -> None:
        self._source = source
        self.requests = 0

    async def get(self, path: str, params: Mapping[str, str]) -> DataApiResponse:
        self.requests += 1
        return await self._source.get(path, params)


async def run_fetch(
    source: DataApiSource,
    store_events: Iterable[EventBase],
    *,
    periods: Iterable[str],
    top_n: int,
    clock: Clock,
) -> tuple[list[WalletPositionsFetched], FetchReport]:
    """Seed, then fetch every seeded or stored wallet; one event per fetched wallet."""
    now = clock.now()
    counting = _Counting(source)
    seeded = await seed(counting, periods=periods, top_n=top_n)
    stored = _positions(store_events)
    marks = watermarks(stored)
    known: defaultdict[str, dict[str, WalletPosition]] = defaultdict(dict)
    for (wallet, token_id), pos in latest_positions(stored).items():
        known[wallet][token_id] = pos
    wallets = list(dict.fromkeys([*seeded, *(e.payload.wallet for e in stored)]))
    async with asyncio.TaskGroup() as tg:
        tasks = [
            tg.create_task(_fetch(counting, w, since=marks.get(w), known=known.get(w, {}), now=now))
            for w in wallets
        ]
    done = [r for t in tasks if (r := t.result()) is not None]
    events = [r.event for r in done]
    leagues = Counter(
        league_of(p.event_slug) or "untagged" for e in events for p in e.payload.positions
    )
    report = FetchReport(
        seeded=len(seeded),
        fetched=len(done),
        failed=len(tasks) - len(done),
        capped=sum(e.payload.capped for e in events),
        requests=counting.requests,
        new=sum(leagues.values()),
        unchanged=sum(r.unchanged for r in done),
        bad_rows=sum(r.bad_rows for r in done),
        rows_by_league=dict(leagues),
    )
    return events, report
