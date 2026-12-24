"""Read-side helpers over a paper store, shared by ``polymake-explorer`` and the research
scripts: the ``PaperBook`` a paper config describes, and ``polymake-paper status``'s marks.

Top-level module: it wires the paper config and the store to the explorer's pure views. The
store is only read. Plan: docs/plans/explorer.md.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK, BandEvent
from polymake.events.feed import FeedStatus
from polymake.events.market import MarketInfo
from polymake.events.order import FillLevel
from polymake.explorer.paper import Fee, Limits, Marks, PaperBook
from polymake.paper import MARK_MAX_AGE, fee_model, sibling, stored_marks
from polymake.paper_config import PaperConfig
from polymake.store.sqlite import SqliteEventStore

__all__ = ["limits", "paper_book", "sell_fee", "stored_book_marks"]

_CHUNK = timedelta(minutes=15)


def sell_fee(cfg: PaperConfig) -> Fee:
    model = fee_model(cfg)

    def fee(shares: Decimal, price: Decimal) -> Decimal:
        if shares <= 0:
            return Decimal(0)
        return model.fee((FillLevel(price=price, size=shares),))

    return fee


def limits(cfg: PaperConfig) -> tuple[dict[str, Limits], Limits]:
    """Each following's limits, in config order, and the default for any other portfolio."""
    by_name = {
        f.name: Limits(s.bankroll, s.max_open)
        for f in cfg.followings
        for s in [cfg.settings_for(f.name)]
    }
    return by_name, Limits(cfg.portfolio.bankroll, cfg.portfolio.max_open)


def paper_book(cfg: PaperConfig, events: Iterable[EventBase]) -> PaperBook:
    by_name, default = limits(cfg)
    return PaperBook(events, by_name, default, sell_fee(cfg))


async def _band(store: SqliteEventStore, token_id: str, now: datetime) -> list[BandEvent]:
    """What ``stored_marks`` needs of the token's band events in ``[now - BAND_LOOKBACK, now)``.

    ``book_at`` seeds a fresh book at every snapshot, so the events from the newest snapshot on
    give the same book. Without a snapshot there is no book, and only the newest events count
    (for the age and the notes): they are looked for 15 min at a time, newest first.
    """
    band = [e async for e in store.read_book_from_snapshot(token_id, at=now)]
    end = now
    while not band and end > now - BAND_LOOKBACK:
        start = max(end - _CHUNK, now - BAND_LOOKBACK)
        band = [e async for e in store.read_book(token_id, start=start, end=end)]
        end = start
    return band


async def stored_book_marks(
    store: SqliteEventStore,
    tokens: Sequence[str],
    markets: Mapping[str, MarketInfo],
    feed: Sequence[FeedStatus],
    now: datetime,
) -> Marks:
    """``polymake-paper status``'s marks of ``tokens`` (``stored_marks``), as of ``now``."""
    bands: dict[str, list[BandEvent]] = {}

    async def band(token_id: str | None) -> list[BandEvent]:
        if token_id is None:
            return []
        if token_id not in bands:
            bands[token_id] = await _band(store, token_id, now)
        return bands[token_id]

    books: dict[str, tuple[list[BandEvent], list[BandEvent]]] = {}
    for tok in tokens:
        info = markets.get(tok)
        books[tok] = (await band(tok), await band(None if info is None else sibling(info, tok)))
    found = stored_marks(books, at=now, feed_events=feed)
    return Marks(
        as_of=now,
        max_age=MARK_MAX_AGE,
        bids=found.bids,
        marked_at=found.marked_at,
        newest={
            tok: max(e.ts for e in (*own, *sib)) for tok, (own, sib) in books.items() if own or sib
        },
        notes=found.notes,
    )
