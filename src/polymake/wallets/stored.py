"""The stored wallet history, read one wallet at a time.

Holding every wallet's rows takes gigabytes and grows daily, so only each wallet's event
numbers and watermarks stay in memory. Plan: docs/plans/wallets-memory.md.
"""

from __future__ import annotations

from collections.abc import AsyncIterable, Awaitable, Callable, Sequence
from datetime import datetime

from polymake.contracts.store import StoredEvent
from polymake.events.base import EventBase
from polymake.events.wallet import ClosesResolved, WalletPositionsFetched, WalletTradesFetched
from polymake.wallets.history import newest_position_at, newest_trade_at

__all__ = ["StoredWallets"]


class StoredWallets:
    """An index over the wallet events stored when it was built."""

    def __init__(self, read: Callable[[Sequence[int]], Awaitable[list[StoredEvent]]]) -> None:
        self._read = read
        self._seqs: dict[str, list[int]] = {}
        self.closes: list[ClosesResolved] = []
        self.position_marks: dict[str, datetime] = {}
        self.trade_marks: dict[str, datetime] = {}
        self.position_wallets: dict[str, None] = {}
        """Wallets with a positions fetch, in first-seen order."""

    @classmethod
    async def index(
        cls,
        events: AsyncIterable[StoredEvent],
        read: Callable[[Sequence[int]], Awaitable[list[StoredEvent]]],
    ) -> StoredWallets:
        """``events`` in replay order; ``read`` returns the events with the given numbers,
        in the order asked for."""
        self = cls(read)
        async for se in events:
            e = se.event
            if isinstance(e, ClosesResolved):
                self.closes.append(e)
            elif isinstance(e, WalletPositionsFetched):
                self.position_wallets.setdefault(e.payload.wallet)
                self._add(e.payload.wallet, se.seq, self.position_marks, newest_position_at(e))
            elif isinstance(e, WalletTradesFetched):
                self._add(e.payload.wallet, se.seq, self.trade_marks, newest_trade_at(e))
        return self

    def _add(
        self, wallet: str, seq: int, marks: dict[str, datetime], newest: datetime | None
    ) -> None:
        self._seqs.setdefault(wallet, []).append(seq)
        if newest is not None:
            marks[wallet] = max(newest, marks.get(wallet, newest))

    @property
    def wallets(self) -> list[str]:
        """Every stored wallet, in first-seen order."""
        return list(self._seqs)

    async def events(self, wallet: str) -> list[EventBase]:
        """The wallet's events in replay order; empty if it has none."""
        seqs = self._seqs.get(wallet)
        return [se.event for se in await self._read(seqs)] if seqs else []
