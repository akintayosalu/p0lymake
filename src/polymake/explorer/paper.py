"""Read-only views of the paper portfolios, for the explorer's Paper tab.

Pure: ``polymake.explorer_cli`` reads the paper store and computes the marks as
``polymake-paper status`` does (``polymake.paper.stored_marks``, one ``now``). Stored events
are folded in write order with the shared ``Portfolio``; each change in a portfolio's realized
P&L and fees is attributed to the entry whose position it touched, so closed trades plus open
positions' realized add up to the portfolio's realized P&L. Unrealized P&L follows ``status``:
value at a fresh bid less cost and entry fees; a position without one (no book, a stale book,
a feed break, or no bids) is valued at cost and stays in the totals.
Plan: docs/plans/explorer.md.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered, MarketInfo
from polymake.events.order import OrderFilled, OrderIntent, OrderIntentPayload
from polymake.events.portfolio import Portfolio, Position
from polymake.events.position import PositionSettled
from polymake.events.signal import SmartFlowSignal, SmartFlowSignalPayload, WalletTradeSeen

__all__ = ["Copy", "Fee", "Held", "Limits", "Marks", "PaperBook", "Seen"]

Json = dict[str, object]
Fee = Callable[[Decimal, Decimal], Decimal]
"""Taker fee to sell ``shares`` at ``price``: ``fee(shares, price)``."""

_ZERO = Decimal(0)

MarkState = Literal["bid", "no_bid", "stale", "no_book"]


@dataclass(frozen=True)
class Limits:
    bankroll: Decimal
    max_open: int


@dataclass(frozen=True)
class Marks:
    """``polymake-paper status``'s marks of the open tokens, as of one ``now``."""

    as_of: datetime
    max_age: timedelta
    bids: Mapping[str, Decimal]
    """Best bid of each token with a fresh book that has bids."""
    marked_at: Mapping[str, datetime]
    """Newest event of each fresh book, with or without bids."""
    newest: Mapping[str, datetime]
    """Newest band event read (own or sibling) of every token, fresh or not."""
    notes: tuple[str, ...] = ()

    def state(self, token_id: str) -> tuple[MarkState, datetime | None]:
        """The token's mark state and the time of the book event it rests on."""
        if (at := self.marked_at.get(token_id)) is not None:
            return ("bid" if token_id in self.bids else "no_bid"), at
        newest = self.newest.get(token_id)
        if newest is not None and self.as_of - newest > self.max_age:
            return "stale", newest
        return "no_book", newest  # nothing read, or recent events without a valid book


@dataclass(frozen=True)
class Seen:
    """A wallet's orders in the paper store (``wallet.trade_seen``)."""

    orders: int
    last: datetime


@dataclass(frozen=True)
class Copy:
    """A filled entry that copied a wallet's signal."""

    portfolio: str
    wallet: str
    token_id: str
    condition_id: str
    realized: Decimal
    closed: bool

    @property
    def result(self) -> str:
        if not self.closed:
            return "open"
        return "won" if self.realized > 0 else "lost" if self.realized < 0 else "even"


@dataclass(frozen=True)
class Held:
    """A filled entry in exact money: a closed trade, or an open position."""

    portfolio: str
    token_id: str
    condition_id: str
    event_slug: str | None
    wallet: str | None
    opened_at: datetime
    closed_at: datetime | None
    shares: Decimal
    """Every entry share of a closed trade; the open shares of a position."""
    cost: Decimal
    """Price paid for ``shares``, fees excluded."""
    entry_fees: Decimal
    """Entry fees on ``shares``."""
    fees: Decimal
    """Every fee paid on the entry so far: entry fills and exit fills."""
    realized: Decimal
    closed_by: tuple[str, ...]


@dataclass(frozen=True)
class _Close:
    kind: str
    """The exit intent's reason, or ``settled``."""
    shares: Decimal
    price: Decimal
    """Average exit price, or the settlement payout."""
    proceeds: Decimal
    """Exit notional, or shares times payout."""
    fees: Decimal
    at: datetime


@dataclass
class _Trade:
    """One entry's life: its fills, every close, and the P&L the portfolio booked for it."""

    portfolio: str
    entry_id: UUID
    intent: OrderIntentPayload
    signal_id: UUID | None
    opened_at: datetime
    shares: Decimal = _ZERO
    cost: Decimal = _ZERO
    entry_fees: Decimal = _ZERO
    closes: list[_Close] = field(default_factory=list[_Close])
    realized: Decimal = _ZERO
    closed_at: datetime | None = None


def _money(d: Decimal | None) -> float | None:
    return None if d is None else float(round(d, 2))


def _price(d: Decimal | None) -> float | None:
    return None if d is None else float(round(d, 4))


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.isoformat()


def _label(c: _Close) -> str:
    if c.kind != "settled":
        return c.kind
    return {Decimal(1): "settled won", _ZERO: "settled lost"}.get(c.price, "settled half")


class PaperBook:
    """Every paper portfolio folded from its stored events (write order)."""

    def __init__(
        self,
        events: Iterable[EventBase],
        limits: Mapping[str, Limits],
        default: Limits,
        fee: Fee,
    ) -> None:
        self._configured = list(limits)
        self._limits = dict(limits)
        self._default = default
        self._fee = fee
        self._books = {n: Portfolio(n, b.bankroll) for n, b in limits.items()}
        self._markets: dict[str, MarketInfo] = {}
        self._discovered: dict[str, MarketDiscovered] = {}
        self._orphans: list[PositionSettled] = []
        """Settlements naming a portfolio before its first intent."""
        self._signals: dict[UUID, SmartFlowSignalPayload] = {}
        self._intents: dict[UUID, OrderIntent] = {}
        self._trades: dict[UUID, _Trade] = {}
        self._days: dict[str, set[date]] = {n: set() for n in limits}
        self._series: dict[str, list[tuple[datetime, Decimal]]] = {n: [] for n in limits}
        self._seen: dict[str, Seen] = {}
        self.extend(events)

    def extend(self, events: Iterable[EventBase]) -> None:
        """Fold events stored after those already folded, in write order."""
        for e in events:
            if isinstance(e, OrderIntent) and e.payload.portfolio not in self._books:
                self._add(e.payload.portfolio)
            self._apply(e)

    def _add(self, name: str) -> None:
        """A portfolio first named by an intent, as if it had seen every event before."""
        book = Portfolio(name, self._default.bankroll)
        for e in (*self._discovered.values(), *self._orphans):
            if not isinstance(e, PositionSettled) or e.payload.portfolio == name:
                book.apply(e)  # markets for their sport; orphan settlements as anomalies
        self._limits[name] = self._default
        self._books[name] = book
        self._days[name] = set()
        self._series[name] = []

    def copy(self) -> PaperBook:
        """A copy to extend while this one is still read; stored events are shared."""
        new = copy.copy(self)
        new._configured = list(self._configured)
        new._limits = dict(self._limits)
        new._books = {n: copy.deepcopy(b) for n, b in self._books.items()}
        new._markets = dict(self._markets)
        new._discovered = dict(self._discovered)
        new._orphans = list(self._orphans)
        new._signals = dict(self._signals)
        new._intents = dict(self._intents)
        new._trades = {k: replace(t, closes=list(t.closes)) for k, t in self._trades.items()}
        new._days = {n: set(d) for n, d in self._days.items()}
        new._series = {n: list(s) for n, s in self._series.items()}
        new._seen = dict(self._seen)
        return new

    @property
    def names(self) -> list[str]:
        """The configured portfolios, then the others by name."""
        others = sorted(set(self._books) - set(self._configured))
        return [*self._configured, *others]

    def open_tokens(self) -> list[str]:
        return sorted({t for book in self._books.values() for t in book.positions})

    def entry_result(self, entry_id: UUID) -> str | None:
        """``open``, ``won``, ``lost`` or ``even`` for an entry that filled, else ``None``."""
        t = self._trades.get(entry_id)
        if t is None:
            return None
        if t.closed_at is None:
            return "open"
        return "won" if t.realized > 0 else "lost" if t.realized < 0 else "even"

    def seen(self, wallet: str) -> Seen | None:
        return self._seen.get(wallet)

    def signal_counts(self, name: str) -> dict[str, int]:
        """Signals per wallet that the following ``name`` emitted."""
        counts: dict[str, int] = {}
        for sig in self._signals.values():
            if sig.following == name:
                counts[sig.wallet] = counts.get(sig.wallet, 0) + 1
        return counts

    def copies(self) -> list[Copy]:
        out: list[Copy] = []
        for t in self._trades.values():
            sig = None if t.signal_id is None else self._signals.get(t.signal_id)
            if sig is not None:
                out.append(
                    Copy(
                        t.portfolio,
                        sig.wallet,
                        t.intent.token_id,
                        t.intent.condition_id,
                        t.realized,
                        t.closed_at is not None,
                    )
                )
        return out

    def on_market(self, condition_id: str, marks: Marks) -> list[Json]:
        """Each portfolio's open positions and closed trades on the market (any outcome)."""
        out: list[Json] = []
        for name, book in self._books.items():
            positions = [
                self._position(p, marks) for p in self._open(book) if p.condition_id == condition_id
            ]
            trades = [
                self._trade(t) for t in self._closed(name) if t.intent.condition_id == condition_id
            ]
            if positions or trades:
                out.append({"portfolio": name, "positions": positions, "trades": trades})
        return out

    def held(self, name: str) -> list[Held]:
        """The portfolio's closed trades, then its open positions."""
        book = self._books.get(name)
        if book is None:
            return []
        out = [
            self._held(t, t.shares, t.cost, t.entry_fees, t.closed_at) for t in self._closed(name)
        ]
        for p in self._open(book):
            trade = self._trades.get(p.entry_intent_id)
            if trade is None:  # every applied entry fill records its trade
                raise ValueError(f"no trade for the open position {p.entry_intent_id}")
            out.append(self._held(trade, p.shares, p.cost, p.fees, None))
        return out

    def _held(
        self,
        t: _Trade,
        shares: Decimal,
        cost: Decimal,
        entry_fees: Decimal,
        closed_at: datetime | None,
    ) -> Held:
        sig = None if t.signal_id is None else self._signals.get(t.signal_id)
        info = self._markets.get(t.intent.condition_id)
        return Held(
            portfolio=t.portfolio,
            token_id=t.intent.token_id,
            condition_id=t.intent.condition_id,
            event_slug=None if info is None else info.event_slug,
            wallet=None if sig is None else sig.wallet,
            opened_at=t.opened_at,
            closed_at=closed_at,
            shares=shares,
            cost=cost,
            entry_fees=entry_fees,
            fees=t.entry_fees + sum((c.fees for c in t.closes), _ZERO),
            realized=t.realized,
            closed_by=tuple(_label(c) for c in t.closes),
        )

    def realized_series(self, name: str) -> list[tuple[datetime, Decimal]]:
        """``(at, cumulative realized)`` after each close (exit fill or settlement)."""
        return list(self._series.get(name, ()))

    # --- fold ------------------------------------------------------------------------------

    def _apply(self, e: EventBase) -> None:
        if isinstance(e, MarketDiscovered):
            self._markets[e.payload.market.condition_id] = e.payload.market
            self._discovered[e.payload.market.condition_id] = e
        elif isinstance(e, SmartFlowSignal):
            self._signals[e.event_id] = e.payload
        elif isinstance(e, OrderIntent):
            self._intents[e.event_id] = e
        elif isinstance(e, WalletTradeSeen):
            old = self._seen.get(e.payload.wallet)
            at = e.payload.seen_at
            self._seen[e.payload.wallet] = (
                Seen(1, at) if old is None else Seen(old.orders + 1, max(old.last, at))
            )
            return
        name: str | None = None
        token = ""
        if isinstance(e, OrderFilled):
            intent = self._intents.get(e.payload.intent_id)
            name = None if intent is None else intent.payload.portfolio
            token = e.payload.token_id
        elif isinstance(e, PositionSettled):
            name, token = e.payload.portfolio, e.payload.token_id
            if name not in self._books:
                self._orphans.append(e)
        book = self._books.get(name) if name is not None else None
        if book is None:
            for b in self._books.values():
                b.apply(e)
            return
        before = book.positions.get(token)
        realized, fees = book.realized, book.fees_paid
        for b in self._books.values():
            b.apply(e)
        after = book.positions.get(token)
        if after is before and book.fees_paid == fees:
            return  # not applied (unknown, rejected or blocked intent)
        held = after if after is not None else before
        if held is None:
            return  # an anomaly the portfolio recorded; nothing to attribute
        if not isinstance(e, OrderFilled | PositionSettled):
            return
        self._record(book.name, e, held, before, after, book.realized - realized)

    def _record(
        self,
        name: str,
        e: OrderFilled | PositionSettled,
        held: Position,
        before: Position | None,
        after: Position | None,
        pnl: Decimal,
    ) -> None:
        entry_id = held.entry_intent_id
        trade = self._trades.get(entry_id)
        if trade is None:
            entry = self._intents[entry_id]
            trade = _Trade(name, entry_id, entry.payload, entry.causation_id, held.opened_at)
            self._trades[entry_id] = trade
        if isinstance(e, OrderFilled):
            intent = self._intents[e.payload.intent_id].payload
            fill = e.payload
            if intent.purpose == "entry":
                trade.shares += fill.filled_size
                trade.cost += fill.notional
                trade.entry_fees += fill.fees
                return
            close = _Close(
                intent.reason, fill.filled_size, fill.avg_price, fill.notional, fill.fees, e.ts
            )
        else:
            shares = _ZERO if before is None else before.shares
            close = _Close(
                "settled", shares, e.payload.payout, shares * e.payload.payout, _ZERO, e.ts
            )
        trade.closes.append(close)
        trade.realized += pnl
        self._days[name].add(e.ts.date())
        self._series[name].append((e.ts, self._books[name].realized))
        if after is None:
            trade.closed_at = e.ts

    # --- views -----------------------------------------------------------------------------

    def _market(self, condition_id: str, token_id: str) -> Json:
        info = self._markets.get(condition_id)
        outcome = None
        if info is not None:
            outcome = next((o.outcome for o in info.outcomes if o.token_id == token_id), None)
        return {
            "condition_id": condition_id,
            "token_id": token_id,
            "title": condition_id if info is None else info.question,
            "outcome": outcome or "?",
            "name": f"{condition_id if info is None else info.question} · {outcome or '?'}",
            "event_slug": None if info is None else info.event_slug,
            "kickoff_at": None if info is None else _iso(info.game_start_at),
        }

    def _signal(self, trade: _Trade) -> Json:
        sig = None if trade.signal_id is None else self._signals.get(trade.signal_id)
        if sig is None:
            return {"wallet": None, "rank": None, "wallet_set": None}
        s = sig.wallet_set
        return {
            "wallet": sig.wallet,
            "rank": sig.wallet_rank,
            "wallet_set": f"{s.definition_id}@{s.version}",
        }

    def _pnl(self, p: Position, bid: Decimal | None) -> tuple[Decimal, Decimal]:
        """``(unrealized, if sold now)``: at the bid less the fee to sell there, else at cost."""
        if bid is None:
            return -p.fees, -p.fees
        unrealized = p.shares * bid - p.cost - p.fees
        return unrealized, unrealized - self._fee(p.shares, bid)

    def _position(self, p: Position, marks: Marks) -> Json:
        trade = self._trades.get(p.entry_intent_id)
        bid = marks.bids.get(p.token_id)
        unrealized, if_sold_now = self._pnl(p, bid)
        state, at = marks.state(p.token_id)
        plan = p.exit_plan
        return {
            "entry_id": str(p.entry_intent_id),
            **self._market(p.condition_id, p.token_id),
            "shares": _money(p.shares),
            "avg_cost": _price(p.cost / p.shares) if p.shares else None,
            "cost": _money(p.cost),
            "fees": _money(p.fees),
            "opened_at": _iso(p.opened_at),
            "exit_plan": {
                "exit_at": _iso(plan.exit_at),
                "take_profit": _price(plan.take_profit),
                "stop_loss": _price(plan.stop_loss),
            },
            "mark": _price(bid),
            "mark_state": state,
            "mark_at": _iso(at),
            "mark_age_s": None if at is None else round((marks.as_of - at).total_seconds()),
            "unrealized": _money(unrealized),
            "if_sold_now": _money(if_sold_now),
            "realized": _money(_ZERO if trade is None else trade.realized),
            **({} if trade is None else self._signal(trade)),
        }

    def _trade(self, t: _Trade) -> Json:
        proceeds = sum((c.proceeds for c in t.closes), _ZERO)
        fees = t.entry_fees + sum((c.fees for c in t.closes), _ZERO)
        return {
            "entry_id": str(t.entry_id),
            **self._market(t.intent.condition_id, t.intent.token_id),
            "entered_at": _iso(t.opened_at),
            "shares": _money(t.shares),
            "avg_price": _price(t.cost / t.shares) if t.shares else None,
            "cost": _money(t.cost),
            "closed_at": _iso(t.closed_at),
            "closed_by": [_label(c) for c in t.closes],
            "closes": [
                {
                    "kind": c.kind,
                    "shares": _money(c.shares),
                    "price": _price(c.price),
                    "fees": _money(c.fees),
                    "at": _iso(c.at),
                }
                for c in t.closes
            ],
            "proceeds": _money(proceeds),
            "fees": _money(fees),
            "pnl": _money(t.realized),
            **self._signal(t),
        }

    def _closed(self, name: str) -> list[_Trade]:
        return sorted(
            (t for t in self._trades.values() if t.portfolio == name and t.closed_at is not None),
            key=lambda t: (t.opened_at, str(t.entry_id)),
        )

    def summary(self, name: str, marks: Marks) -> Json | None:
        book = self._books.get(name)
        if book is None:
            return None
        bids = [marks.bids.get(p.token_id) for p in self._open(book)]
        pnls = [self._pnl(p, bid) for p, bid in zip(self._open(book), bids, strict=True)]
        closed = self._closed(name)
        return {
            "name": name,
            "bankroll": _money(book.bankroll),
            "equity": _money(book.equity),
            "realized": _money(book.realized),
            "realized_by_day": [
                {"day": d.isoformat(), "pnl": _money(book.realized_on(d))}
                for d in sorted(self._days[name])
            ],
            "fees": _money(book.fees_paid),
            "open": book.open_count,
            "max_open": self._limits[name].max_open,
            "exposure": _money(book.exposure()),
            "unrealized": _money(sum((u for u, _ in pnls), _ZERO)),
            "if_sold_now": _money(sum((s for _, s in pnls), _ZERO)),
            "unmarked": sum(1 for b in bids if b is None),
            "closed": len(closed),
            "won": sum(1 for t in closed if t.realized > 0),
            "lost": sum(1 for t in closed if t.realized < 0),
            "anomalies": list(book.anomalies),
        }

    def detail(self, name: str, marks: Marks) -> Json | None:
        summary = self.summary(name, marks)
        if summary is None:
            return None
        book = self._books[name]
        return {
            **summary,
            "positions": [self._position(p, marks) for p in self._open(book)],
            "trades": [self._trade(t) for t in self._closed(name)],
        }

    @staticmethod
    def _open(book: Portfolio) -> list[Position]:
        return sorted(book.positions.values(), key=lambda p: (p.opened_at, p.token_id))
