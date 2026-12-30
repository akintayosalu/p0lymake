"""Paper engine: the live handler chain, dispatched serially, restored from its own store.

Same flow as the backtest: SignalEngine -> StrategyEngine (watchers own exits) -> RiskGate
-> gated Oms on the simulated venue -> WatcherEngine. One bankroll per portfolio feeds the
strategy and the gate. ``dispatch`` delivers an event and then each output, FIFO, to every
handler that accepts it. ``restore`` replays stored events to every handler except the Oms
with the gate in restore mode, so no stored intent is re-decided and no order is re-placed.
Paper only: the Oms refuses a non-paper venue.

Plan: docs/plans/phase4-paper.md step P1.
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final
from uuid import UUID

from polymake.backtest.config import FollowingConfig
from polymake.backtest.replay import TimeTravelError
from polymake.contracts.clock import Clock
from polymake.contracts.handler import EventHandler
from polymake.contracts.plugins import PluginRef
from polymake.contracts.venue import NoQuote, QuoteSource
from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK, BandEvent, book_at, complement
from polymake.events.feed import FeedStatus
from polymake.events.market import MarketDiscovered, MarketInfo
from polymake.events.marketdata import TradeObserved
from polymake.events.order import ExitPlan, FillLevel, OrderFilled, OrderIntent
from polymake.events.position import PositionSettled
from polymake.events.primitives import Sport
from polymake.execution.fees import INTL_TAKER, US_TAKER, FeeModel
from polymake.execution.oms import Oms
from polymake.execution.venues.simulated import SimulatedVenue
from polymake.paper_config import PaperConfig, PortfolioSettings
from polymake.risk.gate import RiskGate
from polymake.signals.engine import Following, SignalEngine
from polymake.strategy.engine import StrategyEngine
from polymake.watchers import ExitReason, WatcherEngine

__all__ = [
    "MARK_MAX_AGE",
    "NOT_STATE",
    "PaperEngine",
    "PaperStatus",
    "PortfolioStatus",
    "PositionStatus",
    "StoredMarks",
    "build",
    "fee_model",
    "fetch_marks",
    "file_kill_switch",
    "following_of",
    "format_status",
    "markets_by_token",
    "open_tokens",
    "sibling",
    "status",
    "stored_marks",
]

_ZERO = Decimal(0)
_EXIT_REASONS: frozenset[str] = frozenset({"kill", "exit_at", "take_profit", "stop_loss"})


def file_kill_switch(path: Path) -> Callable[[], bool]:
    return path.exists


def fee_model(cfg: PaperConfig) -> FeeModel:
    base = US_TAKER if cfg.fee == "us" else INTL_TAKER
    return base if cfg.fee_theta is None else FeeModel(cfg.fee_theta, base.places)


def following_of(f: FollowingConfig) -> Following:
    return Following(
        rule=PluginRef(kind="signal_rule", **f.rule.model_dump()),
        set_key=(f.set.definition_id, f.set.version),
        max_rank=f.max_rank,
        name=f.name,
    )


NOT_STATE: Final = (TradeObserved,)
"""Stored event types that ``PaperEngine.restore`` does not need (market data, half the store)."""


class PaperEngine:
    def __init__(
        self,
        settings: Mapping[str, PortfolioSettings],
        *,
        signals: SignalEngine,
        strategy: StrategyEngine,
        risk: RiskGate,
        oms: Oms,
        watchers: WatcherEngine,
        kill_switch: Callable[[], bool],
        fee: FeeModel | None = None,
    ) -> None:
        self.settings = dict(settings)
        """Portfolio (following) name to its settings, in config order."""
        self.fee = fee
        """The taker fee model, also used to estimate what selling now would cost."""
        self.signals = signals
        self.strategy = strategy
        self.risk = risk
        self.oms = oms
        self.watchers = watchers
        self.kill_switch = kill_switch
        self._handlers: tuple[EventHandler, ...] = (signals, strategy, risk, oms, watchers)
        self._exits: dict[UUID, tuple[str, ExitReason]] = {}
        self._close_days: defaultdict[str, set[date]] = defaultdict(set)
        self.exit_fills: Counter[str] = Counter()
        """Exit fills by reason, from the event stream (the same after a restore)."""

    async def dispatch(self, event: EventBase) -> list[EventBase]:
        """Every event ``event`` causes, in dispatch order (``event`` itself excluded)."""
        produced: list[EventBase] = []
        queue = deque([event])
        while queue:
            cause = queue.popleft()
            self._observe(cause)
            for handler in self._handlers:
                if not isinstance(cause, handler.accepts):
                    continue
                for out in await handler.handle(cause):
                    if out.ts < cause.ts:
                        raise TimeTravelError(
                            f"{type(out).__name__} at {out.ts} caused by "
                            f"{type(cause).__name__} at {cause.ts}"
                        )
                    produced.append(out)
                    queue.append(out)
        return produced

    async def restore(self, stored: Iterable[EventBase]) -> int:
        """Rebuild state from stored events, in write order (a smart set dispatched late keeps
        its older ``ts``), discarding outputs; returns the count. May be called in parts."""
        handlers = [h for h in self._handlers if h is not self.oms]
        n = 0
        self.risk.restoring = True
        try:
            for event in stored:
                self._observe(event)
                for handler in handlers:
                    if isinstance(event, handler.accepts):
                        await handler.handle(event)
                n += 1
        finally:
            self.risk.restoring = False
        return n

    def _observe(self, event: EventBase) -> None:
        if isinstance(event, OrderIntent):
            p = event.payload
            if p.purpose == "exit" and p.reason != "entry":
                self._exits[event.event_id] = (p.portfolio, p.reason)
        elif isinstance(event, OrderFilled):
            exit_ = self._exits.get(event.payload.intent_id)
            if exit_ is not None:
                self.exit_fills[exit_[1]] += 1
                self._close_days[exit_[0]].add(event.ts.date())
        elif isinstance(event, PositionSettled):
            self._close_days[event.payload.portfolio].add(event.ts.date())

    def close_days(self, portfolio: str) -> list[date]:
        """UTC days with an exit fill or a settlement in ``portfolio``, ascending."""
        return sorted(self._close_days.get(portfolio, ()))


def build(
    cfg: PaperConfig,
    *,
    quotes: QuoteSource,
    clock: Clock,
    kill_switch: Callable[[], bool],
) -> PaperEngine:
    settings = {f.name: cfg.settings_for(f.name) for f in cfg.followings}
    strategy = StrategyEngine(
        PluginRef(kind="strategy", **cfg.strategy.model_dump()),
        bankrolls={n: s.bankroll for n, s in settings.items()},
        default_bankroll=cfg.portfolio.bankroll,
        exit_rules={n: s.exit_rules() for n, s in settings.items()},
        schedule_exits=False,
    )
    for name in settings:
        strategy.portfolio(name)  # exists before any market event, so it learns every sport
    risk = RiskGate(
        {n: s.risk() for n, s in settings.items()},
        default=cfg.portfolio.risk(),
        kill_switch=kill_switch,
    )
    return PaperEngine(
        settings,
        signals=SignalEngine(following_of(f) for f in cfg.followings),
        strategy=strategy,
        risk=risk,
        oms=Oms(SimulatedVenue(quotes, clock), fees=fee_model(cfg), gated=True),
        watchers=WatcherEngine(quotes, kill_switch=kill_switch),
        kill_switch=kill_switch,
        fee=fee_model(cfg),
    )


# --- status ---------------------------------------------------------------------------

MARK_MAX_AGE: Final = timedelta(minutes=15)
"""A stored book whose newest event is older than this gives no mark."""
_NAME_WIDTH: Final = 36


@dataclass(frozen=True)
class PositionStatus:
    token_id: str
    condition_id: str
    sport: Sport | None
    shares: Decimal
    cost: Decimal
    fees: Decimal
    opened_at: datetime
    exit_plan: ExitPlan
    mark: Decimal | None
    """Best bid; ``None`` when unknown, and the position is then valued at cost."""
    sell_fee: Decimal
    """Taker fee to sell every share at the mark now (0 without a mark)."""
    market: str | None = None
    """The market's question, when a stored market event names it."""
    outcome: str | None = None
    marked_at: datetime | None = None
    """``ts`` of the newest event of the book the mark was read from (set even when that
    book has no bids)."""

    @property
    def if_sold_now(self) -> Decimal:
        """Unrealized P&L less the fee to sell at the mark now."""
        return self.unrealized - self.sell_fee

    @property
    def unrealized(self) -> Decimal:
        """Value at the mark (at cost without one) less the basis, entry fees included: the
        open positions' fees are not in equity until they close."""
        value = self.cost if self.mark is None else self.shares * self.mark
        return value - self.cost - self.fees


@dataclass(frozen=True)
class PortfolioStatus:
    name: str
    bankroll: Decimal
    equity: Decimal
    """Bankroll plus realized P&L (open positions at cost)."""
    realized: Decimal
    realized_by_day: tuple[tuple[date, Decimal], ...]
    fees_paid: Decimal
    positions: tuple[PositionStatus, ...]
    exposure: Decimal
    exposure_limit: Decimal
    by_sport: tuple[tuple[Sport, Decimal, Decimal], ...]
    """(sport, exposure, limit) for each sport with an open position."""
    open_count: int
    max_open: int
    anomalies: tuple[str, ...]

    @property
    def unrealized(self) -> Decimal:
        return sum((p.unrealized for p in self.positions), _ZERO)

    @property
    def if_sold_now(self) -> Decimal:
        return sum((p.if_sold_now for p in self.positions), _ZERO)


@dataclass(frozen=True)
class PaperStatus:
    portfolios: tuple[PortfolioStatus, ...]
    kill_switch: bool
    risk: Mapping[str, int]
    """Risk decisions by verdict and reason."""
    exits: Mapping[str, int]
    """Exit fills by reason."""
    watchers: Mapping[str, int]
    """Watcher counts other than exit intents; ``no_quote`` and ``quote_stale`` count only
    since this process started (ticks are not stored)."""
    as_of: datetime | None = None
    """When the marks were read; mark ages are shown against it."""
    notes: tuple[str, ...] = ()


def open_tokens(engine: PaperEngine) -> list[str]:
    """Every token held by some portfolio, sorted."""
    return sorted(
        {tok for name in engine.settings for tok in engine.strategy.portfolio(name).positions}
    )


async def fetch_marks(engine: PaperEngine, at: datetime, quotes: QuoteSource) -> dict[str, Decimal]:
    """Best bid of every open token that has one at ``at``."""
    out: dict[str, Decimal] = {}
    for tok in open_tokens(engine):
        q = await quotes.quote(tok, at)
        if not isinstance(q, NoQuote) and q.bids:
            out[tok] = q.bids[-1].price
    return out


def markets_by_token(events: Iterable[EventBase]) -> dict[str, MarketInfo]:
    """Each token's market from the market events, the latest discovery winning."""
    out: dict[str, MarketInfo] = {}
    for event in events:
        if isinstance(event, MarketDiscovered):
            info = event.payload.market
            out.update((o.token_id, info) for o in info.outcomes)
    return out


def sibling(info: MarketInfo, token_id: str) -> str | None:
    """The other token of a binary market."""
    tokens = [o.token_id for o in info.outcomes]
    if len(tokens) != 2 or token_id not in tokens:
        return None
    return tokens[1] if tokens[0] == token_id else tokens[0]


@dataclass(frozen=True)
class _BookMark:
    bid: Decimal | None
    """Best bid; ``None`` for a book without bids."""
    at: datetime
    """``ts`` of the newest event of the book read."""


def _book_mark(
    band: Sequence[BandEvent], *, at: datetime, feed_events: Sequence[FeedStatus], sibling: bool
) -> _BookMark | None:
    """The best bid of the band's book as known strictly before ``at`` (``book_at``), of its
    complement for a ``sibling`` band; ``None`` without a valid book."""
    if (book := book_at(band, at=at, feed_events=feed_events)) is None:
        return None
    bids = complement(book)[0] if sibling else book.bids()
    newest = max(e.ts for e in band if at - BAND_LOOKBACK <= e.ts < at)
    return _BookMark(bid=bids[-1].price if bids else None, at=newest)


@dataclass(frozen=True)
class StoredMarks:
    bids: dict[str, Decimal]
    marked_at: dict[str, datetime]
    """Newest book event of each token with a fresh book, with or without bids."""
    notes: tuple[str, ...]
    """Why some tokens have no mark, if any."""


def stored_marks(
    books: Mapping[str, tuple[Sequence[BandEvent], Sequence[BandEvent]]],
    *,
    at: datetime,
    feed_events: Sequence[FeedStatus],
    max_age: timedelta = MARK_MAX_AGE,
) -> StoredMarks:
    """Marks from each token's (own, sibling) band events in ``[at - BAND_LOOKBACK, at)``:
    the own book, else the sibling's complement, each only if its newest event is within
    ``max_age``. Recent events without a valid book mean a feed break, not staleness."""
    bids: dict[str, Decimal] = {}
    marked_at: dict[str, datetime] = {}
    stale: list[datetime | None] = []
    broken = 0
    for tok, (own, sib) in books.items():
        found = (
            _book_mark(own, at=at, feed_events=feed_events, sibling=False),
            _book_mark(sib, at=at, feed_events=feed_events, sibling=True),
        )
        mark = next((m for m in found if m is not None and m.at >= at - max_age), None)
        if mark is not None:
            marked_at[tok] = mark.at
            if mark.bid is not None:
                bids[tok] = mark.bid
            continue
        newest = max((e.ts for e in (*own, *sib)), default=None)
        if newest is not None and newest >= at - max_age:
            broken += 1
        else:
            stale.append(newest)
    notes: list[str] = []
    of = f"of {len(books)} open positions, valued at cost"
    if stale:
        times = [t for t in stale if t is not None]
        last = f"{_span(at - max(times))} ago" if times else "none in the last 2h"
        notes.append(
            f"no fresh book (newer than {_span(max_age)}) for {len(stale)} {of}; "
            f"newest book event: {last}. Is `polymake-paper run` running?"
        )
    if broken:
        notes.append(
            f"no usable book for {broken} {of}: the feed disconnected, resynced or stopped "
            "since the last snapshot."
        )
    return StoredMarks(bids=bids, marked_at=marked_at, notes=tuple(notes))


def _sell_fee(fee: FeeModel | None, shares: Decimal, mark: Decimal | None) -> Decimal:
    if fee is None or mark is None or shares <= 0:
        return _ZERO
    return fee.fee((FillLevel(price=mark, size=shares),))


def _outcome(info: MarketInfo, token_id: str) -> str | None:
    return next((o.outcome for o in info.outcomes if o.token_id == token_id), None)


def status(
    engine: PaperEngine,
    marks: Mapping[str, Decimal] | None = None,
    *,
    marked_at: Mapping[str, datetime] | None = None,
    markets: Mapping[str, MarketInfo] | None = None,
    as_of: datetime | None = None,
    notes: Sequence[str] = (),
) -> PaperStatus:
    """Per-portfolio state; ``marks`` (best bid by token) values open positions, else cost.
    ``markets`` (by token) names them; ``marked_at`` and ``as_of`` give the marks' ages."""
    marks = marks or {}
    marked_at = marked_at or {}
    names = {tok: (info.question, _outcome(info, tok)) for tok, info in (markets or {}).items()}
    portfolios: list[PortfolioStatus] = []
    for name, s in engine.settings.items():
        book = engine.strategy.portfolio(name)
        equity = book.equity
        positions = tuple(
            PositionStatus(
                token_id=p.token_id,
                condition_id=p.condition_id,
                sport=book.sport_of(p.condition_id),
                shares=p.shares,
                cost=p.cost,
                fees=p.fees,
                opened_at=p.opened_at,
                exit_plan=p.exit_plan,
                mark=marks.get(p.token_id),
                sell_fee=_sell_fee(engine.fee, p.shares, marks.get(p.token_id)),
                market=names.get(p.token_id, (None, None))[0],
                outcome=names.get(p.token_id, (None, None))[1],
                marked_at=marked_at.get(p.token_id),
            )
            for p in sorted(book.positions.values(), key=lambda p: (p.opened_at, p.token_id))
        )
        sports = sorted({p.sport for p in positions if p.sport is not None})
        portfolios.append(
            PortfolioStatus(
                name=name,
                bankroll=book.bankroll,
                equity=equity,
                realized=book.realized,
                realized_by_day=tuple((d, book.realized_on(d)) for d in engine.close_days(name)),
                fees_paid=book.fees_paid,
                positions=positions,
                exposure=book.exposure(),
                exposure_limit=equity * s.total,
                by_sport=tuple(
                    (sp, book.exposure(sport=sp), equity * s.per_sport) for sp in sports
                ),
                open_count=book.open_count,
                max_open=s.max_open,
                anomalies=tuple(book.anomalies),
            )
        )
    return PaperStatus(
        portfolios=tuple(portfolios),
        kill_switch=engine.kill_switch(),
        risk=dict(engine.risk.counts),
        exits=dict(engine.exit_fills),
        watchers={k: v for k, v in engine.watchers.counts.items() if k not in _EXIT_REASONS},
        as_of=as_of,
        notes=tuple(notes),
    )


def _usd(d: Decimal) -> str:
    return f"{d:,.2f}"


def _counts(c: Mapping[str, int]) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(c.items())) or "-"


def _span(age: timedelta) -> str:
    secs = max(int(age.total_seconds()), 0)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{secs % 3600 // 60:02d}m"


def _plan(plan: ExitPlan) -> str:
    parts = [
        f"{label} {value}"
        for label, value in (
            ("at", None if plan.exit_at is None else f"{plan.exit_at:%Y-%m-%d %H:%M}Z"),
            ("tp", plan.take_profit),
            ("sl", plan.stop_loss),
        )
        if value is not None
    ]
    return ", ".join(parts) or "hold"


def _label(pos: PositionStatus, width: int = _NAME_WIDTH) -> str:
    """``question · outcome`` cut to ``width``, the outcome kept whole when it fits; a
    short token id when the market is unknown."""
    if pos.market is None or pos.outcome is None:
        return pos.token_id[:16]
    tail = f" · {pos.outcome}"
    full = pos.market + tail
    if len(full) <= width:
        return full
    room = width - len(tail) - 1
    if room >= 10:
        return pos.market[:room].rstrip() + "…" + tail
    return full[: width - 1] + "…"


def _mark(pos: PositionStatus, as_of: datetime | None) -> str:
    if pos.marked_at is None or as_of is None:
        return "-" if pos.mark is None else f"{pos.mark:.3f}"
    price = "no bid" if pos.mark is None else f"{pos.mark:.3f}"
    return f"{price} · {_span(as_of - pos.marked_at)} ago"


def format_status(st: PaperStatus) -> str:
    lines = [f"kill switch: {'ON' if st.kill_switch else 'off'}"]
    lines += [f"note: {n}" for n in st.notes]
    for p in st.portfolios:
        lines += [
            "",
            f"== {p.name}",
            f"bankroll {_usd(p.bankroll)}  equity {_usd(p.equity)}  "
            f"realized {_usd(p.realized)}  unrealized {_usd(p.unrealized)} "
            f"(if sold now {_usd(p.if_sold_now)})  "
            f"fees {_usd(p.fees_paid)}",
            f"exposure {_usd(p.exposure)} / {_usd(p.exposure_limit)}  "
            f"open {p.open_count} / {p.max_open}",
        ]
        lines += [f"  {sp}: {_usd(x)} / {_usd(lim)}" for sp, x, lim in p.by_sport]
        if p.realized_by_day:
            lines.append(
                "realized by day: " + "  ".join(f"{d} {_usd(v)}" for d, v in p.realized_by_day)
            )
        if p.positions:
            lines.append(
                f"  {'position':<{_NAME_WIDTH}} {'sport':<7} {'shares':>10} {'cost':>9} "
                f"{'bid':<16} {'unreal':>8} {'if sold':>8}  {'opened':<17} exit"
            )
        for pos in p.positions:
            lines.append(
                f"  {_label(pos):<{_NAME_WIDTH}} {pos.sport or '-':<7} {pos.shares:>10.2f} "
                f"{_usd(pos.cost):>9} {_mark(pos, st.as_of):<16} {_usd(pos.unrealized):>8} "
                f"{_usd(pos.if_sold_now):>8}  "
                f"{pos.opened_at:%Y-%m-%d %H:%M}Z {_plan(pos.exit_plan)}"
            )
        lines += [f"  anomaly: {a}" for a in p.anomalies]
    lines += [
        "",
        f"risk: {_counts(st.risk)}",
        f"exit fills: {_counts(st.exits)}",
        f"watchers: {_counts(st.watchers)}",
    ]
    return "\n".join(lines) + "\n"
