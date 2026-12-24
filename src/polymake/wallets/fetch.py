"""Seed wallets from the sports leaderboard and fetch their positions and trades incrementally.

Plan: docs/plans/phase2-wallets.md steps S6 (with 5.3b C1 and C3) and S11a. API facts:
docs/polymarket/data-api-wallets.md (DAA-RQ2 status runs, RQ5, RQ6 ``start``, RQ7 paging).

Only rows in ``store_leagues`` are kept (OP9, re-revised 2026-12-17; ``("*",)`` keeps all)
and only new or changed ones are emitted. ``full`` ignores stored watermarks (backfill after
widening). Functions take explicit keyword arguments, not ``WalletsConfig``.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TypeVar

from polymake.contracts import Clock
from polymake.events.base import EventBase
from polymake.events.primitives import Component, utc_now
from polymake.events.wallet import (
    PositionRun,
    WalletPosition,
    WalletPositionsFetched,
    WalletPositionsPayload,
    WalletTrade,
    WalletTradesFetched,
    WalletTradesPayload,
)
from polymake.wallets.data_api import DataApiError, DataApiResponse, DataApiSource, iter_pages
from polymake.wallets.history import TradeKey, trade_key
from polymake.wallets.parse import (
    DataApiParseError,
    league_of,
    parse_leaderboard,
    parse_position,
    parse_trade,
)

__all__ = [
    "PAGE_CAP",
    "FetchReport",
    "fetch_trades",
    "fetch_wallet",
    "latest_positions",
    "run_fetch",
    "run_fetch_trades",
    "seed",
    "trade_watermarks",
    "watermarks",
]

logger = logging.getLogger(__name__)

PAGE_CAP = 10
"""Most pages read per status run (OP10); hitting it sets ``capped``."""
_RUNS: tuple[PositionRun, ...] = ("REDEEMABLE", "REDEEMABLE_LOST", "CLOSED")
"""Fetch order; on a ``last_event_at`` tie the later run wins the dedupe."""
_START_SLACK = timedelta(days=1)
_MAX_LIMIT = 1000
_UNTAGGED = "untagged"

Leagues = frozenset[str] | None
"""``league_of`` prefixes to keep; ``None`` keeps every row (``"*"``)."""
_Row = TypeVar("_Row", WalletPosition, WalletTrade)


def _leagues(store_leagues: Iterable[str]) -> Leagues:
    keep = frozenset(store_leagues)
    return None if "*" in keep else keep


def _label(slug: str) -> str:
    return league_of(slug) or _UNTAGGED


def _keep(rows: Iterable[_Row], leagues: Leagues) -> tuple[list[_Row], Counter[str]]:
    """Rows in ``leagues`` and the dropped count per label (untagged dropped unless all)."""
    kept: list[_Row] = []
    dropped: Counter[str] = Counter()
    for row in rows:
        if leagues is None or league_of(row.event_slug) in leagues:
            kept.append(row)
        else:
            dropped[_label(row.event_slug)] += 1
    return kept, dropped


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
    """Stored (new) rows per ``league_of`` prefix; ``"untagged"`` for ``None``."""
    dropped_by_league: Mapping[str, int]
    """Rows dropped as outside ``store_leagues``, per prefix; ``"untagged"`` for ``None``."""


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
    dropped: Counter[str]


def _same(stored: WalletPosition | None, fetched: WalletPosition) -> bool:
    """Equal apart from the display names, so rows stored without names are not re-stored."""
    if stored is None:
        return False
    names = {"title": stored.title, "outcome": stored.outcome}
    return stored == fetched.model_copy(update=names)


async def _fetch(
    source: DataApiSource,
    wallet: str,
    *,
    since: datetime | None,
    known: Mapping[str, WalletPosition],
    now: datetime,
    leagues: Leagues,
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
    kept, dropped = _keep(best.values(), leagues)
    new = tuple(p for p in kept if not _same(known.get(p.token_id), p))
    scanned = max((p.last_event_at for p in best.values()), default=None)
    payload = WalletPositionsPayload(
        wallet=wallet, since=since, capped=capped, positions=new, scanned_through=scanned
    )
    event = WalletPositionsFetched(ts=now, source=Component.WALLETS, payload=payload)
    return _Fetched(event, unchanged=len(kept) - len(new), bad_rows=bad_rows, dropped=dropped)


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
    Every league is kept.
    """
    ts = utc_now() if now is None else now
    got = await _fetch(source, wallet, since=since, known=known, now=ts, leagues=None)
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


def _newest(pairs: Iterable[tuple[str, datetime | None]]) -> dict[str, datetime]:
    marks: dict[str, datetime] = {}
    for wallet, at in pairs:
        if at is not None and (wallet not in marks or at > marks[wallet]):
            marks[wallet] = at
    return marks


# A watermark counts rows read but not stored (``scanned_through``: league-dropped or
# unchanged rows), so a wallet betting mostly outside ``store_leagues`` is not re-read from
# its last stored row on every run. ``full`` ignores watermarks.


def watermarks(events: Iterable[EventBase]) -> dict[str, datetime]:
    """Max over stored rows' ``last_event_at`` and ``scanned_through`` per wallet."""
    return _newest(
        (e.payload.wallet, at)
        for e in _positions(events)
        for at in (e.payload.scanned_through, *(p.last_event_at for p in e.payload.positions))
    )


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
    store_leagues: Iterable[str],
    full: bool = False,
) -> tuple[list[WalletPositionsFetched], FetchReport]:
    """Seed, then fetch every seeded or stored wallet; one event per fetched wallet.

    Rows outside ``store_leagues`` are dropped before comparison with stored rows. ``full``
    sends no CLOSED ``start`` (unchanged rows are still skipped).
    """
    now = clock.now()
    counting = _Counting(source)
    seeded = await seed(counting, periods=periods, top_n=top_n)
    stored = _positions(store_events)
    marks = watermarks(stored)
    known: defaultdict[str, dict[str, WalletPosition]] = defaultdict(dict)
    for (wallet, token_id), pos in latest_positions(stored).items():
        known[wallet][token_id] = pos
    wallets = list(dict.fromkeys([*seeded, *(e.payload.wallet for e in stored)]))
    leagues = _leagues(store_leagues)

    async def fetch(w: str) -> _Fetched | None:
        since = None if full else marks.get(w)
        return await _fetch(
            counting, w, since=since, known=known.get(w, {}), now=now, leagues=leagues
        )

    async with asyncio.TaskGroup() as tg:
        tasks = [tg.create_task(fetch(w)) for w in wallets]
    done = [r for t in tasks if (r := t.result()) is not None]
    events = [r.event for r in done]
    slugs = (p.event_slug for e in events for p in e.payload.positions)
    report = _report(
        seeded=len(seeded), attempted=len(tasks), done=done, requests=counting.requests, slugs=slugs
    )
    return events, report


def _report(
    *,
    seeded: int,
    attempted: int,
    done: Sequence[_Fetched | _TradesFetched],
    requests: int,
    slugs: Iterable[str],
) -> FetchReport:
    """Totals for one fetch run; ``slugs`` are the new rows' ``event_slug``s."""
    leagues = Counter(_label(slug) for slug in slugs)
    dropped: Counter[str] = Counter()
    for r in done:
        dropped.update(r.dropped)
    return FetchReport(
        seeded=seeded,
        fetched=len(done),
        failed=attempted - len(done),
        capped=sum(r.event.payload.capped for r in done),
        requests=requests,
        new=sum(leagues.values()),
        unchanged=sum(r.unchanged for r in done),
        bad_rows=sum(r.bad_rows for r in done),
        rows_by_league=dict(leagues),
        dropped_by_league=dict(dropped),
    )


# --- trades (S11a) -------------------------------------------------------------------


@dataclass(frozen=True)
class _TradesFetched:
    event: WalletTradesFetched
    unchanged: int
    bad_rows: int
    dropped: Counter[str]


async def _fetch_trades(
    source: DataApiSource,
    wallet: str,
    *,
    since: datetime | None,
    stored: Set[TradeKey],
    now: datetime,
    leagues: Leagues,
) -> _TradesFetched | None:
    params = {"user": wallet, "taker_only": "false", "limit": str(_MAX_LIMIT)}
    if since is not None:
        params["start"] = str(int(since.timestamp()))
    seen: dict[TradeKey, WalletTrade] = {}
    capped, bad_rows, pages = False, 0, 0
    # A capped run never reads the trades between ``since`` and its oldest row, and as
    # trades never change, later runs (from the newer watermark) never return them.
    # Accepted as in S6: only market-maker-scale wallets hit the cap, and the event (and
    # so ``History.capped`` and ``WalletScore.capped``) is flagged ``capped``.
    try:
        async for page in iter_pages(source, "/v2/trades", params, max_pages=PAGE_CAP):
            pages += 1
            capped |= pages == PAGE_CAP and page.next_cursor is not None
            for row in page.rows:
                try:
                    trade = parse_trade(row)
                except DataApiParseError as exc:
                    bad_rows += 1
                    logger.debug("wallet %s: skipped bad trade row: %s", wallet, exc)
                    continue
                seen.setdefault(trade_key(trade), trade)
    except (DataApiError, DataApiParseError) as exc:
        logger.warning("wallet %s: trades fetch failed: %s", wallet, exc)
        return None
    kept, dropped = _keep(seen.values(), leagues)
    new = tuple(t for t in kept if trade_key(t) not in stored)
    scanned = max((t.at for t in seen.values()), default=None)
    payload = WalletTradesPayload(
        wallet=wallet, since=since, capped=capped, trades=new, scanned_through=scanned
    )
    event = WalletTradesFetched(ts=now, source=Component.WALLETS, payload=payload)
    unchanged = len(kept) - len(new)
    return _TradesFetched(event, unchanged=unchanged, bad_rows=bad_rows, dropped=dropped)


async def fetch_trades(
    source: DataApiSource,
    wallet: str,
    *,
    since: datetime | None,
    now: datetime | None = None,
) -> WalletTradesFetched | None:
    """One ``/v2/trades`` paging run for ``wallet`` from ``since``, or ``None`` on failure.

    Every league is kept; rows are deduped on the S1 trade key. ``now`` is the
    event ``ts`` (system clock if omitted). ``payload.since`` is the ``start`` actually
    sent, after the 1-day slack and the floor (unlike positions events, where it is the
    raw watermark).
    """
    ts = utc_now() if now is None else now
    got = await _fetch_trades(source, wallet, since=since, stored=frozenset(), now=ts, leagues=None)
    return None if got is None else got.event


def _trades(events: Iterable[EventBase]) -> list[WalletTradesFetched]:
    return [e for e in events if isinstance(e, WalletTradesFetched)]


def trade_watermarks(events: Iterable[EventBase]) -> dict[str, datetime]:
    """Max over stored trades' ``at`` and ``scanned_through`` per wallet (see ``watermarks``)."""
    return _newest(
        (e.payload.wallet, at)
        for e in _trades(events)
        for at in (e.payload.scanned_through, *(t.at for t in e.payload.trades))
    )


async def run_fetch_trades(
    source: DataApiSource,
    wallets: Iterable[str],
    store_events: Iterable[EventBase],
    *,
    floor: datetime,
    clock: Clock,
    store_leagues: Iterable[str],
    full: bool = False,
) -> tuple[list[WalletTradesFetched], FetchReport]:
    """Fetch trades for each wallet from ``max(watermark - 1 d, floor)`` (``full``: ``floor``).

    Rows outside ``store_leagues`` are dropped; rows already stored are counted as unchanged
    and left out. ``seeded`` is 0: no leaderboard read happens here.
    """
    now = clock.now()
    counting = _Counting(source)
    stored = _trades(store_events)
    marks = trade_watermarks(stored)
    keys: defaultdict[str, set[TradeKey]] = defaultdict(set)
    for e in stored:
        keys[e.payload.wallet].update(trade_key(t) for t in e.payload.trades)

    def since(wallet: str) -> datetime:
        mark = None if full else marks.get(wallet)
        return floor if mark is None else max(mark - _START_SLACK, floor)

    leagues = _leagues(store_leagues)

    async def fetch(w: str) -> _TradesFetched | None:
        stored_keys = keys.get(w, set())
        return await _fetch_trades(
            counting, w, since=since(w), stored=stored_keys, now=now, leagues=leagues
        )

    async with asyncio.TaskGroup() as tg:
        tasks = [tg.create_task(fetch(w)) for w in dict.fromkeys(wallets)]
    done = [r for t in tasks if (r := t.result()) is not None]
    events = [r.event for r in done]
    slugs = (t.event_slug for e in events for t in e.payload.trades)
    report = _report(
        seeded=0, attempted=len(tasks), done=done, requests=counting.requests, slugs=slugs
    )
    return events, report
