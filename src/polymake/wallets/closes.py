"""Kickoff times and kickoff prices ("closes"), pure (plan phase2-wallets, S11 and S11b).

Kickoffs come from recorded discovery events; a close is tried in the order
``band_mid`` -> ``band_sibling`` -> ``data_api_trade`` -> ``none``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from polymake.events.base import EventBase
from polymake.events.book import BandBook, BandEvent, BandSnapshot
from polymake.events.feed import FeedName, FeedStatus, FeedStatusKind
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.wallet import TokenClose, WalletTrade
from polymake.wallets.history import History

__all__ = [
    "BAND_LOOKBACK",
    "BREAKING_KINDS",
    "LIVENESS_WINDOW",
    "RESOLVE_DELAY",
    "TRADE_WINDOW",
    "Kickoff",
    "band_mid",
    "kickoffs_from",
    "resolve_close",
    "tokens_to_resolve",
    "trade_close",
]

_Source = Literal["band_mid", "band_sibling", "data_api_trade", "none"]

BAND_LOOKBACK = timedelta(hours=2)
"""Band events and feed statuses in ``[K - 2 h, K)`` are folded (C6): a quiet book can go
long without a snapshot (BS7 snapshots only after a book message)."""
BREAKING_KINDS: frozenset[FeedStatusKind] = frozenset(
    {
        FeedStatusKind.RESYNC_REQUESTED,
        FeedStatusKind.UNSUBSCRIBED,
        FeedStatusKind.DISCONNECTED,
        FeedStatusKind.STOPPED,
        FeedStatusKind.STARTED,
    }
)
"""Feed status kinds that end a token's CF21-valid interval when they name the token
(``STARTED`` and ``STOPPED`` name no tokens and end every token's interval)."""
LIVENESS_WINDOW = timedelta(minutes=5)
"""Band sources count only if the recording run wrote some event in ``[K - 5 min, K)``: an
outage that writes no status (crash, kill, sleep) must not leave a stale mid."""
TRADE_WINDOW = timedelta(minutes=30)
"""Trades in ``[K - 30 min, K]`` can give the close."""
RESOLVE_DELAY = timedelta(hours=1)
"""Closes are worked out once ``now >= K + 1 h``."""


@dataclass(frozen=True)
class Kickoff:
    condition_id: str
    kickoff_at: datetime
    token_ids: tuple[str, ...]


def kickoffs_from(events: Iterable[EventBase]) -> dict[str, Kickoff]:
    """Latest known game start per ``condition_id``, in event order; unknown removes it.

    A lifecycle event counts only if it changes the start (rule L3), and only for a
    market already discovered (its tokens come from ``market.discovered``).
    """
    tokens: dict[str, tuple[str, ...]] = {}
    starts: dict[str, datetime | None] = {}
    for e in events:
        if isinstance(e, MarketDiscovered):
            m = e.payload.market
            tokens[m.condition_id] = tuple(o.token_id for o in m.outcomes)
            starts[m.condition_id] = m.game_start_at
        elif isinstance(e, MarketLifecycleChanged):
            p = e.payload
            moved = p.new_game_start_at is not None or p.previous_game_start_at is not None
            if moved and p.condition_id in tokens:
                starts[p.condition_id] = p.new_game_start_at
    return {
        cid: Kickoff(condition_id=cid, kickoff_at=start, token_ids=tokens[cid])
        for cid, start in starts.items()
        if start is not None
    }


def _breaks(status: FeedStatus, token_id: str) -> bool:
    """Does this CLOB feed status end ``token_id``'s valid interval (CF21)?"""
    p = status.payload
    if p.feed is not FeedName.CLOB_MARKET or p.kind not in BREAKING_KINDS:
        return False
    return not p.token_ids or token_id in p.token_ids


def band_mid(
    band_events: Iterable[BandEvent],
    *,
    kickoff: datetime,
    feed_events: Iterable[FeedStatus],
) -> Decimal | None:
    """Mid of one token's band book at ``kickoff``, honouring CF21 (plan S11 close step 1, C6).

    Band events and feed statuses in ``[kickoff - 2 h, kickoff)`` are merged by ``ts``
    (statuses first on a tie, band events otherwise in the given store order). Every
    snapshot seeds a fresh book, so the result comes from the latest snapshot and the
    deltas after it. The book is discarded until the next snapshot on a ``local_seq``
    break within a run, a band event of another run, or a breaking feed status naming the
    token (or all tokens). The token is the first band event's; events of other tokens are
    ignored. ``None`` without a valid base or without both a best bid and a best ask.
    """
    start = kickoff - BAND_LOOKBACK
    band = [e for e in band_events if start <= e.ts < kickoff]
    if not band:
        return None
    token_id = band[0].payload.token_id
    timeline: list[tuple[datetime, int, int, BandEvent | FeedStatus]] = [
        (s.ts, 0, i, s)
        for i, s in enumerate(feed_events)
        if start <= s.ts < kickoff and _breaks(s, token_id)
    ]
    timeline += [(e.ts, 1, i, e) for i, e in enumerate(band) if e.payload.token_id == token_id]
    timeline.sort(key=lambda row: row[:3])

    book: BandBook | None = None
    last: tuple[UUID, int] | None = None  # (run_id, local_seq) of the previous band event
    for _, _, _, e in timeline:
        if isinstance(e, FeedStatus):
            book = None
            continue
        p = e.payload
        if last is not None and (p.run_id != last[0] or p.local_seq != last[1] + 1):
            book = None
        last = (p.run_id, p.local_seq)
        if isinstance(e, BandSnapshot):
            book = BandBook()
        if book is not None:
            book.apply(e)
    if book is None or not book.has_base:
        return None
    bid, ask = book.best_bid(), book.best_ask()
    if bid is None or ask is None:
        return None
    return (bid + ask) / 2


def trade_close(
    trades: Iterable[WalletTrade], *, token_id: str, kickoff: datetime
) -> Decimal | None:
    """Price of the last trade on ``token_id`` with ``at`` in ``[kickoff - 30 min, kickoff]``.

    ``at`` has whole-second resolution, so several trades can share the last second; then
    the close is the midpoint of their lowest and highest price (side-neutral and
    independent of input order).
    """
    window = [
        t for t in trades if t.token_id == token_id and kickoff - TRADE_WINDOW <= t.at <= kickoff
    ]
    if not window:
        return None
    last_at = max(t.at for t in window)
    prices = [t.price for t in window if t.at == last_at]
    return (min(prices) + max(prices)) / 2


def resolve_close(
    token_id: str,
    kickoff: Kickoff,
    *,
    own_band: Sequence[BandEvent],
    sibling_band: Sequence[BandEvent],
    trades: Iterable[WalletTrade],
    feed_events: Sequence[FeedStatus],
    recorder_alive_at: datetime | None,
) -> TokenClose:
    """The close of ``token_id``, trying band_mid, band_sibling, data_api_trade, then none.

    ``feed_events`` are the recording store's feed statuses (at least those in
    ``[K - 2 h, K)``); both band folds use them for CF21 validity. ``recorder_alive_at`` is
    the latest ``ts`` of any event of the recording run (any token or status) before K;
    if it is ``None`` or before ``K - 5 min``, both band sources are skipped.
    """
    k = kickoff.kickoff_at

    def close(price: Decimal | None, source: _Source) -> TokenClose:
        return TokenClose(
            token_id=token_id,
            condition_id=kickoff.condition_id,
            kickoff_at=k,
            price=price,
            source=source,
        )

    if recorder_alive_at is not None and recorder_alive_at >= k - LIVENESS_WINDOW:
        if (mid := band_mid(own_band, kickoff=k, feed_events=feed_events)) is not None:
            return close(mid, "band_mid")
        if (sib := band_mid(sibling_band, kickoff=k, feed_events=feed_events)) is not None:
            return close(1 - sib, "band_sibling")
    if (last := trade_close(trades, token_id=token_id, kickoff=k)) is not None:
        return close(last, "data_api_trade")
    return close(None, "none")


def tokens_to_resolve(
    history: History, kickoffs: Mapping[str, Kickoff], *, now: datetime
) -> list[str]:
    """Traded tokens with a kickoff, ``now >= K + 1 h`` and no stored close (sorted)."""
    kick_of = {tok: k for k in kickoffs.values() for tok in k.token_ids}
    traded = {t.token_id for ts in history.trades.values() for t in ts}
    return sorted(
        tok
        for tok in traded
        if tok in kick_of
        and tok not in history.closes
        and now >= kick_of[tok].kickoff_at + RESOLVE_DELAY
    )
