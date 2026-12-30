"""History fold and the single no-lookahead ``as_of`` cut (plan phase2-wallets, S7).

Every row counts by its own timestamps, whenever it was fetched (RQ10, RQ10b).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from polymake.contracts.plugins import ScoringInput
from polymake.events.base import EventBase
from polymake.events.primitives import Side
from polymake.events.wallet import (
    ClosesResolved,
    TokenClose,
    WalletPosition,
    WalletPositionsFetched,
    WalletTrade,
    WalletTradesFetched,
)

__all__ = [
    "History",
    "TradeKey",
    "cut",
    "fold",
    "known_at",
    "newest_position_at",
    "newest_trade_at",
    "trade_key",
]

_RESOLVE_LAG = timedelta(days=2)
"""``end_date`` is the kickoff's UTC date; resolution lands before ``end_date + 2 d`` (DAA-RQ5)."""


@dataclass(frozen=True)
class History:
    positions: Mapping[str, Mapping[str, Sequence[WalletPosition]]]
    """wallet -> token_id -> every stored version, in event order."""
    trades: Mapping[str, Sequence[WalletTrade]]
    """wallet -> trades, deduped on the S1 trade key, in event order."""
    closes: Mapping[str, TokenClose]
    """token_id -> first close seen."""
    capped: frozenset[str]
    """Wallets with any ``capped=True`` positions or trades fetch."""


def known_at(p: WalletPosition) -> datetime:
    """When the position's outcome was knowable (never before ``last_event_at``)."""
    if p.run == "CLOSED":
        return p.last_event_at
    if p.end_date is None:
        return p.last_event_at + _RESOLVE_LAG
    return max(p.last_event_at, datetime.combine(p.end_date, time(), UTC) + _RESOLVE_LAG)


TradeKey = tuple[str, str, Side, Decimal, Decimal, datetime]


def trade_key(t: WalletTrade) -> TradeKey:
    """The S1 uniqueness key ``(tx_hash, token_id, side, price, size, at)``."""
    return (t.tx_hash, t.token_id, t.side, t.price, t.size, t.at)


# A watermark counts rows read but not stored (``scanned_through``: league-dropped or
# unchanged rows), so a wallet betting mostly outside ``store_leagues`` is not re-read from
# its last stored row on every run. ``fetch --full`` ignores watermarks.


def newest_position_at(e: WalletPositionsFetched) -> datetime | None:
    """The event's positions watermark."""
    p = e.payload
    ats = (p.scanned_through, *(r.last_event_at for r in p.positions))
    return max((at for at in ats if at is not None), default=None)


def newest_trade_at(e: WalletTradesFetched) -> datetime | None:
    """The event's trades watermark."""
    p = e.payload
    ats = (p.scanned_through, *(t.at for t in p.trades))
    return max((at for at in ats if at is not None), default=None)


def fold(events: Iterable[EventBase]) -> History:
    """Fold wallet events; other event types are ignored.

    Events must come in store order (the store replays by ``ts`` then ``seq``), which
    makes the latest stored version of a row the one from the latest fetch.
    """
    positions: dict[str, dict[str, list[WalletPosition]]] = {}
    trades: dict[str, dict[TradeKey, WalletTrade]] = {}
    closes: dict[str, TokenClose] = {}
    capped: set[str] = set()
    for e in events:
        if isinstance(e, WalletPositionsFetched):
            by_token = positions.setdefault(e.payload.wallet, {})
            for p in e.payload.positions:
                by_token.setdefault(p.token_id, []).append(p)
            if e.payload.capped:
                capped.add(e.payload.wallet)
        elif isinstance(e, WalletTradesFetched):
            seen = trades.setdefault(e.payload.wallet, {})
            for t in e.payload.trades:
                seen.setdefault(trade_key(t), t)
            if e.payload.capped:
                capped.add(e.payload.wallet)
        elif isinstance(e, ClosesResolved):
            for c in e.payload.closes:
                closes.setdefault(c.token_id, c)
    return History(
        positions=positions,
        trades={w: tuple(ts.values()) for w, ts in trades.items()},
        closes=closes,
        capped=frozenset(capped),
    )


def cut(history: History, as_of: datetime) -> ScoringInput:
    """Only what was knowable at ``as_of`` (inclusive); wallets left empty are omitted."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError(f"as_of must be timezone-aware, got {as_of!r}")
    positions: dict[str, tuple[WalletPosition, ...]] = {}
    for wallet, by_token in history.positions.items():
        kept: list[WalletPosition] = []
        for versions in by_token.values():
            latest = next((p for p in reversed(versions) if known_at(p) <= as_of), None)
            if latest is not None:
                kept.append(latest)
        if kept:
            positions[wallet] = tuple(kept)
    trades = {
        wallet: known
        for wallet, ts in history.trades.items()
        if (known := tuple(t for t in ts if t.at <= as_of))
    }
    closes = {tok: c for tok, c in history.closes.items() if c.kickoff_at <= as_of}
    return ScoringInput(positions=positions, trades=trades, closes=closes)
