"""The wallets store folded into compact rows, for the explorer's views.

Holds only what the views read: each wallet's trades, deduped, and the latest
stored version of each position. Order matches ``wallets.history.fold``: the views
name a market after the first wallet that titles it. Plan: docs/plans/explorer-memory.md (F1).
"""

from __future__ import annotations

from collections.abc import AsyncIterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from polymake.events.base import EventBase
from polymake.events.primitives import Side
from polymake.events.wallet import (
    PositionRun,
    SmartWalletSet,
    WalletPosition,
    WalletPositionsFetched,
    WalletTrade,
    WalletTradesFetched,
)

__all__ = ["Fill", "Holding", "Ledger", "fold_wallets"]

_TradeKey = tuple[str, str, Side, Decimal, Decimal, datetime]
"""What makes a trade unique, as ``WalletTradesPayload`` says."""


@dataclass(frozen=True, slots=True)
class Fill:
    """One trade."""

    token_id: str
    condition_id: str
    outcome_index: int
    side: Side
    price: Decimal
    size: Decimal
    at: datetime
    event_slug: str


@dataclass(frozen=True, slots=True)
class Holding:
    """The latest stored version of one wallet's position."""

    token_id: str
    condition_id: str
    outcome_index: int
    current_price: Decimal
    total_pnl: Decimal
    run: PositionRun
    slug: str
    event_slug: str
    title: str | None
    outcome: str | None


@dataclass(frozen=True)
class Ledger:
    """Every fetched wallet has an entry in ``trades`` or ``positions``, even an empty one."""

    trades: Mapping[str, tuple[Fill, ...]]
    positions: Mapping[str, Mapping[str, Holding]]
    """wallet -> token_id -> latest version."""
    capped: frozenset[str]
    """Wallets with any ``capped`` fetch."""
    sets: tuple[SmartWalletSet, ...]
    """In store order."""


class _Interner:
    """One object per equal value: the same ids, slugs and prices repeat across rows."""

    def __init__(self) -> None:
        self._strings: dict[str, str] = {}
        self._numbers: dict[Decimal, Decimal] = {}

    def text(self, s: str) -> str:
        return self._strings.setdefault(s, s)

    def name(self, s: str | None) -> str | None:
        return None if s is None else self.text(s)

    def number(self, d: Decimal) -> Decimal:
        return self._numbers.setdefault(d, d)

    def fill(self, t: WalletTrade) -> Fill:
        return Fill(
            token_id=self.text(t.token_id),
            condition_id=self.text(t.condition_id),
            outcome_index=t.outcome_index,
            side=t.side,
            price=self.number(t.price),
            size=self.number(t.size),
            at=t.at,
            event_slug=self.text(t.event_slug),
        )

    def holding(self, p: WalletPosition) -> Holding:
        return Holding(
            token_id=self.text(p.token_id),
            condition_id=self.text(p.condition_id),
            outcome_index=p.outcome_index,
            current_price=self.number(p.current_price),
            total_pnl=self.number(p.total_pnl),
            run=p.run,
            slug=self.text(p.slug),
            event_slug=self.text(p.event_slug),
            title=self.name(p.title),
            outcome=self.name(p.outcome),
        )


async def fold_wallets(events: AsyncIterable[EventBase]) -> Ledger:
    """Fold wallet events, in store order, one at a time; other event types are ignored."""
    one = _Interner()
    positions: dict[str, dict[str, Holding]] = {}
    keyed: dict[str, dict[_TradeKey, Fill]] = {}
    capped: set[str] = set()
    sets: list[SmartWalletSet] = []
    async for e in events:
        if isinstance(e, SmartWalletSet):
            sets.append(e)
        elif isinstance(e, WalletPositionsFetched):
            held = positions.setdefault(e.payload.wallet, {})
            for p in e.payload.positions:
                row = one.holding(p)
                held[row.token_id] = row
            if e.payload.capped:
                capped.add(e.payload.wallet)
        elif isinstance(e, WalletTradesFetched):
            seen = keyed.setdefault(e.payload.wallet, {})
            for t in e.payload.trades:
                f = one.fill(t)  # the key shares the row's objects
                seen.setdefault((t.tx_hash, f.token_id, f.side, f.price, f.size, f.at), f)
            if e.payload.capped:
                capped.add(e.payload.wallet)
    # each wallet's keys are freed as its rows are taken
    trades = {w: tuple(keyed.pop(w).values()) for w in list(keyed)}
    return Ledger(trades=trades, positions=positions, capped=frozenset(capped), sets=tuple(sets))
