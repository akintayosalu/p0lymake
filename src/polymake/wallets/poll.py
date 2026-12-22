"""Live trade poller: new orders per wallet from ``/v2/trades``, as ``WalletTradeSeen``.

Each poll asks for ``start = max_ts - 600`` (inclusive epoch seconds; ``max_ts`` is the
newest ``at`` seen for the wallet, or the caller's ``start`` before any row). The overlap
covers same-second ties and late-indexed rows; rows are deduped on the S1 trade key, and
keys older than the next ``start`` are forgotten. Only new fills are grouped into orders,
so a fill indexed after its order was emitted becomes its own order event (rare).
Every league is kept; pacing and retries are the source's. An order's ``event_id`` is derived
from the wallet and its fills' S1 keys only, so any poller seeing the same fills gives the same id.

Plan: docs/plans/phase3-signals.md step L1. API facts: docs/polymarket/phase3-signals-backtest.md.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from polymake.contracts import Clock
from polymake.events.primitives import Component
from polymake.events.signal import WalletTradeSeen, WalletTradeSeenPayload, group_fills
from polymake.events.wallet import WalletTrade
from polymake.wallets.data_api import DataApiError, DataApiSource, iter_pages
from polymake.wallets.history import TradeKey, trade_key
from polymake.wallets.parse import DataApiParseError, parse_trade

__all__ = ["OVERLAP", "TradePoller", "order_id"]

logger = logging.getLogger(__name__)

OVERLAP = timedelta(seconds=600)
_LIMIT = 100
_MAX_PAGES = 10
_ID_NAMESPACE = uuid5(NAMESPACE_URL, "polymake.wallets.poll.WalletTradeSeen")


def order_id(wallet: str, fills: Iterable[WalletTrade]) -> UUID:
    """``uuid5`` of the wallet and the sorted S1 keys of ``fills``; no poll time."""
    keys = sorted(
        f"{tx}|{token}|{side.value}|{price.normalize():f}|{size.normalize():f}|{at.isoformat()}"
        for tx, token, side, price, size, at in map(trade_key, fills)
    )
    return uuid5(_ID_NAMESPACE, "\n".join([wallet.lower(), *keys]))


class TradePoller:
    """Per-wallet ``max_ts`` and seen keys across polls.

    ``failed`` counts wallet polls lost to a Data API error; ``bad_rows`` counts rows
    skipped as unparsable; ``truncated`` counts polls that hit the page cap with rows left.
    All are cumulative. ``polled`` holds the wallets with at least one successful poll.
    """

    def __init__(self, source: DataApiSource, *, clock: Clock, start: datetime) -> None:
        self._source = source
        self._clock = clock
        self._start = start
        self._max_ts: dict[str, datetime] = {}
        self._seen: dict[str, set[TradeKey]] = {}
        self.failed = 0
        self.bad_rows = 0
        self.truncated = 0
        self.polled: set[str] = set()

    async def poll_once(self, wallets: Iterable[str]) -> list[WalletTradeSeen]:
        """One request run per wallet; new orders in ``(seen_at, at)`` order."""
        async with asyncio.TaskGroup() as tg:
            tasks = [tg.create_task(self._poll(w)) for w in dict.fromkeys(wallets)]
        events = [e for t in tasks for e in t.result()]
        return sorted(events, key=lambda e: (e.ts, e.payload.at))

    def _since(self, wallet: str) -> datetime:
        mark = self._max_ts.get(wallet)
        return self._start if mark is None else mark - OVERLAP

    async def _poll(self, wallet: str) -> list[WalletTradeSeen]:
        params = {
            "user": wallet,
            "taker_only": "false",
            "start": str(int(self._since(wallet).timestamp())),
            "limit": str(_LIMIT),
        }
        got: dict[TradeKey, WalletTrade] = {}
        pages = 0
        more = False
        try:
            async for page in iter_pages(self._source, "/v2/trades", params, max_pages=_MAX_PAGES):
                pages += 1
                more = page.next_cursor is not None
                for row in page.rows:
                    try:
                        trade = parse_trade(row)
                    except DataApiParseError as exc:
                        self.bad_rows += 1
                        logger.debug("wallet %s: skipped bad trade row: %s", wallet, exc)
                        continue
                    got.setdefault(trade_key(trade), trade)
        except (DataApiError, DataApiParseError) as exc:
            self.failed += 1
            logger.warning("wallet %s: trade poll failed: %s", wallet, exc)
            return []
        if pages == _MAX_PAGES and more:
            # Rows come newest first, so the oldest rows past the cap are never fetched.
            self.truncated += 1
            logger.warning("wallet %s: poll hit %d pages; older rows dropped", wallet, pages)
        self.polled.add(wallet)
        now = self._clock.now()
        seen = self._seen.setdefault(wallet, set())
        new = [t for k, t in got.items() if k not in seen]
        seen.update(got)
        newest = max((t.at for t in got.values()), default=None)
        if newest is not None and (wallet not in self._max_ts or newest > self._max_ts[wallet]):
            self._max_ts[wallet] = newest
        floor = self._since(wallet)
        self._seen[wallet] = {k for k in seen if k[-1] >= floor}
        return [self._event(wallet, fills, now) for fills in group_fills(new)]

    @staticmethod
    def _event(wallet: str, fills: tuple[WalletTrade, ...], now: datetime) -> WalletTradeSeen:
        # A local clock behind the venue's must not fail validation (seen_at >= at).
        seen_at = max(now, *(f.at for f in fills))
        payload = WalletTradeSeenPayload(wallet=wallet, fills=fills, seen_at=seen_at)
        return WalletTradeSeen(
            event_id=order_id(wallet, fills), ts=seen_at, source=Component.WALLETS, payload=payload
        )
