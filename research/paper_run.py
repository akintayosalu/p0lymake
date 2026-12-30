"""Finding 8: what did paper trading earn, and does a backtest over the same days agree?

Reads the paper store read-only as it stood at the cut-off (``--end``, default its newest
trading event), folded in write order by the explorer's ``PaperBook``: realized P&L and fees
per following, closed trades, and the open positions valued at their fresh best bid as of the
cut-off (``polymake-paper status``'s marks; at cost without one). A position's return is its
P&L over cost plus entry fees, as in the backtest ledger. "Both sides" means one following
holding two outcomes of one game (event slug) at the same time; Polymarket US nets the two
sides of one market, so these games are counted and their P&L disclosed.

The backtest replays each paper following (``replay_following``) from the paper run's first
event with the paper's strategy, limits, wallets config and tick, at one delay, scoring entry
fills held to the result under the paper's fee model. A fetch after the cut-off counts, for
wallets known by then; if the last one is earlier, the window ends there and only paper
entries before that are compared. Config paths in the ``*.toml`` files resolve against the
folder above ``--config-dir``. Plan: docs/plans/phase4-paper.md (N1).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic

from polymake._cli import SystemClock
from polymake.backtest.report import cluster_bootstrap, ledger, position_return
from polymake.backtest_cli import Job, load_job, replay_following
from polymake.contracts.plugins import PluginRef
from polymake.events.base import EventBase
from polymake.events.feed import FeedStatus
from polymake.events.market import MarketDiscovered
from polymake.events.order import OrderFilled, OrderIntent, OrderRejected
from polymake.events.position import PositionSettled
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal
from polymake.explorer.paper import Held
from polymake.paper import fee_model, following_of, markets_by_token
from polymake.paper_book import limits, paper_book, stored_book_marks
from polymake.paper_config import PaperConfig, load_config
from polymake.wallets_cli import load_config as load_wallets_config
from research._common import Table, base_parser, load_history, open_store, pct, write_tables

NAME = "paper_run"
DELAY_S = 170
# Specific to the 2026-12-23 paper run, from the operator's logs (not read from a store).
RUN_GAPS = (
    "the paper run restarted 2026-12-24 08:02-08:03 UTC (state restored from its store)",
    "the recorder was down 2026-12-24 15:12-15:43 UTC, so the backtest has no books then; "
    "the paper run reads its own feed",
    "both were stopped 2026-12-25 04:00-06:08 UTC, so orders seen then were not traded",
)
RUN_DELAY = "measured delay p50 ~141 s"
_PAPER_TYPES: tuple[type[EventBase], ...] = (
    MarketDiscovered,
    SmartFlowSignal,
    OrderIntent,
    RiskDecision,
    OrderFilled,
    OrderRejected,
    PositionSettled,
    FeedStatus,
)
_ZERO = Decimal(0)


# --- pure ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Trade:
    """One paper entry: closed, or open at the cut-off."""

    portfolio: str
    token_id: str
    condition_id: str
    game: str
    """The event slug, else the condition id."""
    wallet: str | None
    opened_at: datetime
    closed_at: datetime | None
    cost: Decimal
    """Price paid for the entry shares (of an open position: its open shares)."""
    entry_fees: Decimal
    fees: Decimal
    """Every fee paid on it so far, entry and exits."""
    realized: Decimal
    unrealized: Decimal = _ZERO
    """Open only: at the mark less the open shares' entry fees (at cost: less the fees)."""
    marked: bool = False
    closed_by: tuple[str, ...] = ()

    @property
    def closed(self) -> bool:
        return self.closed_at is not None

    @property
    def settled(self) -> bool:
        """Held to the result (closed by settlements only)."""
        return self.closed and all(c.startswith("settled") for c in self.closed_by)

    @property
    def pnl(self) -> Decimal:
        return self.realized + self.unrealized

    @property
    def ret(self) -> Decimal:
        return self.pnl / (self.cost + self.entry_fees)


def trade_of(h: Held, bids: Mapping[str, Decimal]) -> Trade:
    bid = None if h.closed_at is not None else bids.get(h.token_id)
    if h.closed_at is not None:
        unrealized = _ZERO
    elif bid is None:
        unrealized = -h.entry_fees
    else:
        unrealized = h.shares * bid - h.cost - h.entry_fees
    return Trade(
        portfolio=h.portfolio,
        token_id=h.token_id,
        condition_id=h.condition_id,
        game=h.event_slug or h.condition_id,
        wallet=h.wallet,
        opened_at=h.opened_at,
        closed_at=h.closed_at,
        cost=h.cost,
        entry_fees=h.entry_fees,
        fees=h.fees,
        realized=h.realized,
        unrealized=unrealized,
        marked=bid is not None,
        closed_by=h.closed_by,
    )


@dataclass(frozen=True)
class Mean:
    n: int
    value: float | None
    ci: tuple[float, float] | None
    """95% bootstrap interval clustered by market."""


def mean_ci(rets: Sequence[tuple[str, Decimal]]) -> Mean:
    """Mean of ``(market, return)`` pairs, with its interval resampling whole markets."""
    if not rets:
        return Mean(0, None, None)
    by_market: dict[str, list[Decimal]] = {}
    for market, r in rets:
        by_market.setdefault(market, []).append(r)
    lo, hi = cluster_bootstrap(list(by_market.values()))
    value = float(sum((r for _, r in rets), _ZERO) / len(rets))
    return Mean(len(rets), value, (float(lo), float(hi)))


@dataclass(frozen=True)
class BothSides:
    groups: tuple[tuple[Trade, ...], ...]
    """Per game, the trades in an overlapping pair."""
    same_market: int
    """Games with an overlapping pair in one market (what Polymarket US would net)."""

    @property
    def games(self) -> int:
        return len(self.groups)

    @property
    def positions(self) -> int:
        return sum(len(g) for g in self.groups)

    @property
    def realized(self) -> Decimal:
        return sum((t.realized for g in self.groups for t in g), _ZERO)

    @property
    def pnl(self) -> Decimal:
        """Realized plus open positions at their mark."""
        return sum((t.pnl for g in self.groups for t in g), _ZERO)


def both_sides(trades: Sequence[Trade], cutoff: datetime) -> BothSides:
    """Per (portfolio, game), the pairs of trades on different outcomes whose holding periods
    overlap (an open position is held until ``cutoff``)."""
    games: dict[tuple[str, str], list[Trade]] = {}
    for t in trades:
        games.setdefault((t.portfolio, t.game), []).append(t)
    groups: list[tuple[Trade, ...]] = []
    same_market = 0
    for game in games.values():
        hit: set[int] = set()
        same = False
        for i, a in enumerate(game):
            for j in range(i + 1, len(game)):
                b = game[j]
                if a.token_id != b.token_id and _overlap(a, b, cutoff):
                    hit |= {i, j}
                    same = same or a.condition_id == b.condition_id
        if hit:
            groups.append(tuple(game[i] for i in sorted(hit)))
            same_market += same
    return BothSides(tuple(groups), same_market)


def _overlap(a: Trade, b: Trade, cutoff: datetime) -> bool:
    return a.opened_at < (b.closed_at or cutoff) and b.opened_at < (a.closed_at or cutoff)


@dataclass(frozen=True)
class Summary:
    name: str
    bankroll: Decimal
    realized: Decimal
    fees: Decimal
    closed: int
    won: int
    lost: int
    mean: Mean
    """Return per closed position, after fees."""
    open: int
    unmarked: int
    unrealized: Decimal
    both: BothSides

    @property
    def equity(self) -> Decimal:
        return self.bankroll + self.realized

    @property
    def return_on_bankroll(self) -> float:
        return float(self.realized / self.bankroll)

    @property
    def realized_one_side(self) -> Decimal:
        """Realized P&L without the trades of both-sides games."""
        return self.realized - self.both.realized

    @property
    def win_rate(self) -> float | None:
        return self.won / self.closed if self.closed else None


def summarise(name: str, bankroll: Decimal, trades: Sequence[Trade], cutoff: datetime) -> Summary:
    mine = [t for t in trades if t.portfolio == name]
    closed = [t for t in mine if t.closed]
    held = [t for t in mine if not t.closed]
    return Summary(
        name=name,
        bankroll=bankroll,
        realized=sum((t.realized for t in mine), _ZERO),
        fees=sum((t.fees for t in mine), _ZERO),
        closed=len(closed),
        won=sum(1 for t in closed if t.realized > 0),
        lost=sum(1 for t in closed if t.realized < 0),
        mean=mean_ci([(t.condition_id, t.ret) for t in closed]),
        open=len(held),
        unmarked=sum(1 for t in held if not t.marked),
        unrealized=sum((t.unrealized for t in held), _ZERO),
        both=both_sides(mine, cutoff),
    )


def realized_steps(
    trades: Sequence[Trade], name: str, start: datetime, cutoff: datetime
) -> list[tuple[datetime, Decimal]]:
    """Cumulative realized P&L of ``name``'s closed positions: 0 at ``start``, a step at each
    close time (positions closed at the same instant share it), flat to ``cutoff``."""
    closed = sorted(
        (t for t in trades if t.portfolio == name and t.closed_at is not None),
        key=lambda t: (t.closed_at or cutoff, t.token_id),
    )
    out = [(start, _ZERO)]
    total = _ZERO
    for t in closed:
        total += t.realized
        when = t.closed_at or cutoff
        if out[-1][0] == when:  # settled together: one step, no spike
            out.pop()
        out.append((when, total))
    out.append((cutoff, total))
    return out


@dataclass(frozen=True)
class Entry:
    """An entry fill, for comparing paper with the backtest."""

    token_id: str
    wallet: str | None
    condition_id: str
    ret: Decimal | None
    """Held to the result, after fees; ``None`` when not settled."""


def paper_entries(
    trades: Sequence[Trade], name: str, start: datetime, before: datetime
) -> list[Entry]:
    return [
        Entry(t.token_id, t.wallet, t.condition_id, t.ret if t.settled else None)
        for t in trades
        if t.portfolio == name and start <= t.opened_at < before
    ]


@dataclass(frozen=True)
class Comparison:
    name: str
    paper: int
    backtest: int
    shared: int
    """Entries in both (same token and wallet)."""
    paper_mean: Mean
    backtest_mean: Mean
    paired_paper: Mean
    """Over the shared entries resolved on both sides; the same n as ``paired_backtest``."""
    paired_backtest: Mean
    paired_diff: Mean
    """Paper minus backtest, per paired entry."""


def compare(name: str, paper: Sequence[Entry], backtest: Sequence[Entry]) -> Comparison:
    p = {(e.token_id, e.wallet): e for e in paper}
    b = {(e.token_id, e.wallet): e for e in backtest}
    shared = p.keys() & b.keys()
    pairs = [(p[k], b[k]) for k in sorted(shared, key=str)]
    paired = [
        (x.condition_id, x.ret, y.ret) for x, y in pairs if x.ret is not None and y.ret is not None
    ]
    return Comparison(
        name,
        len(paper),
        len(backtest),
        len(shared),
        mean_ci([(e.condition_id, e.ret) for e in paper if e.ret is not None]),
        mean_ci([(e.condition_id, e.ret) for e in backtest if e.ret is not None]),
        mean_ci([(m, x) for m, x, _ in paired]),
        mean_ci([(m, y) for m, _, y in paired]),
        mean_ci([(m, x - y) for m, x, y in paired]),
    )


def _span_words(span: timedelta) -> str:
    hours = span.total_seconds() / 3600
    return f"{round(hours)}-hour" if hours < 48 else f"{hours / 24:.1f}-day"


def _range(values: Sequence[str]) -> str:
    return values[0] if values[0] == values[-1] else f"{values[0]} to {values[-1]}"


def headline(summaries: Sequence[Summary], span: timedelta, fees: str) -> str:
    """The finding: the sign of each following's realized P&L over the run, and whether any
    mean return per position is distinguishable from zero at 95%."""
    n = len(summaries)
    up = sum(1 for s in summaries if s.realized > 0)
    if up == n:
        who = f"all {n} followings ended with positive realized P&L"
    elif up == 0:
        who = f"none of the {n} followings ended with positive realized P&L"
    else:
        who = f"{up} of {n} followings ended with positive realized P&L"
    on_bankroll = _range([pct(r) for r in sorted(s.return_on_bankroll for s in summaries)])
    closed = sorted(s.closed for s in summaries)
    count = str(closed[0]) if closed[0] == closed[-1] else f"{closed[0]} to {closed[-1]}"
    cis = [(s.name, s.mean.ci) for s in summaries if s.mean.ci is not None]
    if not cis:
        tail = "no position has closed yet"
    else:
        apart = [
            f"{name} ({'above' if lo > 0 else 'below'} zero)"
            for name, (lo, hi) in cis
            if lo > 0 or hi < 0
        ]
        tail = f"with {count} closed positions each, " + (
            "no mean return per position is yet distinguishable from zero"
            if not apart
            else f"the mean return per position differs from zero at 95% for {', '.join(apart)}"
        )
    return (
        f"Over a {_span_words(span)} paper run, {who} after {fees} fees "
        f"({on_bankroll} of bankroll); {tail}"
    )


# --- reading ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Paper:
    start: datetime
    cutoff: datetime
    bankrolls: Mapping[str, Decimal]
    trades: Sequence[Trade]
    summaries: Mapping[str, Mapping[str, object]]
    """``PaperBook.summary`` per following, to check the two folds agree."""
    notes: tuple[str, ...]


async def read_paper(cfg: PaperConfig, store_path: Path, end: datetime | None) -> Paper:
    store = await open_store(store_path)
    try:
        stored = sorted(
            [se async for se in store.replay(types=_PAPER_TYPES)], key=lambda se: se.seq
        )
        if not stored:
            raise SystemExit(f"no paper events in {store_path}")
        cutoff = end or max(se.recorded_at for se in stored)
        events = [se.event for se in stored if se.recorded_at <= cutoff]
        book = paper_book(cfg, events)
        feed = [e for e in events if isinstance(e, FeedStatus)]
        markets = markets_by_token(events)
        marks = await stored_book_marks(store, book.open_tokens(), markets, feed, cutoff)
    finally:
        await store.close()
    by_name, _ = limits(cfg)
    trades = [trade_of(h, marks.bids) for name in by_name for h in book.held(name)]
    summaries = {n: s for n in by_name if (s := book.summary(n, marks)) is not None}
    return Paper(
        start=min(e.ts for e in events),
        cutoff=cutoff,
        bankrolls={n: lim.bankroll for n, lim in by_name.items()},
        trades=trades,
        summaries=summaries,
        notes=marks.notes,
    )


def _check(paper: Paper, summaries: Sequence[Summary]) -> list[str]:
    """Differences over a cent per position from ``PaperBook.summary`` (rounded to cents)."""
    out: list[str] = []
    for s in summaries:
        j = paper.summaries.get(s.name, {})
        tolerance = Decimal("0.01") * (s.closed + s.open + 1)
        for label, mine in (("realized", s.realized), ("fees", s.fees)):
            theirs = j.get(label)
            if isinstance(theirs, float) and abs(mine - Decimal(str(theirs))) > tolerance:
                out.append(f"{s.name}: {label} {mine} here, {theirs} in the explorer's view")
    return out


# --- backtest --------------------------------------------------------------------------


def paper_job(base: Job, cfg: PaperConfig, name: str, start: datetime, end: datetime) -> Job:
    """The backtest job of one paper following: its rule, set, strategy, limits and tick,
    over ``[start, end)``, with the backtest config's recording store."""
    following = following_of(next(f for f in cfg.followings if f.name == name))
    d, v = following.set_key
    window = {"start": start, "end": end, "tick_seconds": cfg.tick_seconds}
    return replace(
        base,
        cfg=base.cfg.model_copy(update=window),
        followings=((name, following),),
        scorers=(PluginRef(kind="wallet_scorer", definition_id=d, version=v),),
        strategy=PluginRef(kind="strategy", **cfg.strategy.model_dump()),
        risk=cfg.settings_for(name).risk(),
    )


@dataclass(frozen=True)
class Backtest:
    entries: Mapping[str, Sequence[Entry]]
    start: datetime
    end: datetime
    last_fetch: datetime | None
    seconds: float


async def run_backtest(
    base: Job, cfg: PaperConfig, start: datetime, end: datetime, delay_s: int
) -> Backtest | None:
    began = monotonic()
    history, last_fetch = await load_history(base.wallets.store_path, known_by=end)
    stop = end if last_fetch is None else min(end, last_fetch)
    out: dict[str, list[Entry]] = {}
    for f in cfg.followings:
        job = paper_job(base, cfg, f.name, start, stop)
        run = await replay_following(
            job, f.name, delay_s, history=history, last_fetch=last_fetch, clock=SystemClock()
        )
        if run is None:
            return None
        out[f.name] = [
            Entry(r.token_id, r.wallet, r.condition_id, position_return(r, "resolution", cfg.fee))
            for r in ledger(run.result, run.markets)
        ]
        print(f"backtest {f.name}: {len(out[f.name])} entry fills", file=sys.stderr)
    return Backtest(out, start, stop, last_fetch, monotonic() - began)


# --- output ----------------------------------------------------------------------------


def fee_note(cfg: PaperConfig) -> str:
    m = fee_model(cfg)
    venue = "Polymarket US" if cfg.fee == "us" else "Polymarket International"
    unit = "the cent" if m.places == 2 else f"{m.places} decimal places"
    return (
        f"Fees: the {venue} taker fee (theta {m.theta} x shares x p x (1 - p), rounded to "
        f"{unit}) on every fill, so P&L and returns are after fees."
    )


def exits_note(cfg: PaperConfig) -> str:
    rules = [cfg.settings_for(f.name).exit_rules() for f in cfg.followings]
    if all(r.take_profit_cents is None and r.stop_loss_cents is None for r in rules):
        return "held to the result"
    return "held to the result unless a take-profit or stop-loss in the paper config sold it"


def _usd(d: Decimal) -> str:
    sign = "-" if d < 0 else ""
    return f"{sign}${abs(d):,.2f}"


def _ci(m: Mean, digits: int = 1) -> str:
    return "-" if m.ci is None else f"[{pct(m.ci[0], digits)}, {pct(m.ci[1], digits)}]"


def _mean_n(m: Mean) -> str:
    return "-" if m.value is None else f"{pct(m.value)} ({m.n})"


def _utc(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{text!r} needs a UTC offset")
    return at.astimezone(UTC)


def _span(start: datetime, end: datetime) -> str:
    return f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC"


def _days(at: datetime) -> float:
    """Matplotlib's date number: days since its default epoch, 1970-01-01 UTC."""
    return (at - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds() / 86400


def _plot(
    curves: Mapping[str, Sequence[tuple[datetime, Decimal]]], title: str, out_dir: Path, note: str
) -> None:
    from matplotlib.dates import DateFormatter

    from research._chart import COLORS, new_figure, save, subtitle, zero_line

    fig, (ax,) = new_figure(title)
    for k, (name, curve) in enumerate(curves.items()):
        ax.step(
            [_days(at) for at, _ in curve],
            [float(v) for _, v in curve],
            where="post",
            color=COLORS[k % len(COLORS)],
            label=f"{name}: {_usd(curve[-1][1])}",
        )
    zero_line(ax)
    ax.legend(loc="upper left")
    ax.xaxis.set_major_formatter(DateFormatter("%b %d %H:%M", tz=UTC))
    ax.set_xlabel("UTC time (a step at each close; settlements come in batches)")
    ax.set_ylabel("Cumulative realized P&L after fees (USD)")
    subtitle(ax, note)
    save(fig, out_dir, NAME)


def portfolio_table(summaries: Sequence[Summary], window: str, notes: str) -> Table:
    rows = [
        [
            s.name,
            _usd(s.bankroll),
            _usd(s.equity),
            _usd(s.realized),
            _usd(s.realized_one_side),
            pct(s.return_on_bankroll, 2),
            str(s.closed),
            f"{s.won} / {s.lost}",
            "-" if s.win_rate is None else f"{s.win_rate:.0%}",
            pct(s.mean.value),
            _ci(s.mean),
            _usd(s.fees),
            f"{s.open} ({s.unmarked} at cost)",
            _usd(s.unrealized),
        ]
        for s in summaries
    ]
    header = [
        "following",
        "bankroll",
        "equity",
        "realized",
        "realized excl. both-sides games",
        "on bankroll",
        "closed",
        "won / lost",
        "win rate",
        "mean return per position",
        "95% CI",
        "fees paid",
        "open",
        "open P&L at bid",
    ]
    note = (
        f"Window {window}. Equity is the bankroll plus realized P&L (open positions at cost). "
        "A closed position's return is its P&L over cost plus entry fees; the interval is a "
        "95% bootstrap clustered by market. `open`: positions held at the cut-off, valued at "
        "their fresh best bid less entry fees, or at cost without one."
    )
    return Table(
        "Paper portfolios", header, rows, note=note + (f" Marks: {notes}" if notes else "")
    )


def both_sides_tables(summaries: Sequence[Summary]) -> list[Table]:
    totals = Table(
        "Both sides of one game",
        ["following", "games", "same market", "positions", "realized", "P&L"],
        [
            [
                s.name,
                str(s.both.games),
                str(s.both.same_market),
                str(s.both.positions),
                _usd(s.both.realized),
                _usd(s.both.pnl),
            ]
            for s in summaries
        ],
        note="Games (event slug) where one following held two outcomes at the same time, e.g. "
        "after two followed wallets bought opposite teams. The paper run holds both; Polymarket "
        "US nets the two sides of one market into one position (`same market`; soccer's team "
        "and draw markets are separate instruments), so the paper run has more money at risk "
        "than a US account would. P&L: realized plus open positions at bid.",
    )
    games = [
        [
            g[0].portfolio,
            g[0].game,
            str(len(g)),
            str(sum(1 for t in g if not t.closed)),
            _usd(sum((t.pnl for t in g), _ZERO)),
        ]
        for s in summaries
        for g in s.both.groups
    ]
    if not games:
        return [totals]
    return [
        totals,
        Table("Both-sides games", ["following", "game", "positions", "open", "P&L"], games),
    ]


def comparison_table(
    comparisons: Sequence[Comparison], bt: Backtest, cfg: PaperConfig, delay_s: int
) -> Table:
    ends_at_fetch = bt.last_fetch is not None and bt.end == bt.last_fetch
    theta = "" if cfg.fee_theta is None else " (the backtest uses the standard theta)"
    return Table(
        f"Paper vs backtest ({delay_s} s delay), held to the result",
        [
            "following",
            "paper entries",
            "backtest entries",
            "in both",
            "paper mean (n)",
            "paper 95% CI",
            "backtest mean (n)",
            "backtest 95% CI",
            "paired: paper (n)",
            "paired: backtest (n)",
            "paired: paper - backtest",
            "95% CI",
        ],
        [
            [
                c.name,
                str(c.paper),
                str(c.backtest),
                str(c.shared),
                _mean_n(c.paper_mean),
                _ci(c.paper_mean),
                _mean_n(c.backtest_mean),
                _ci(c.backtest_mean),
                _mean_n(c.paired_paper),
                _mean_n(c.paired_backtest),
                pct(c.paired_diff.value, 2),
                _ci(c.paired_diff, 2),
            ]
            for c in comparisons
        ],
        note=f"Window {_span(bt.start, bt.end)}"
        + (" (the backtest ends at the wallets store's last fetch)" if ends_at_fetch else "")
        + "; paper entries are counted over the same window. Each paper following is replayed "
        "with the paper's strategy, bankroll, risk limits and tick; its wallets are re-scored "
        "at each UTC midnight from the wallets history, where the paper run used the smart sets "
        "the wallets job stored. Entries match on token and wallet; `paired` averages the "
        "entries in both whose market has resolved, the same entries on each side. Means are "
        f"after the paper's fee model{theta}, over entries whose market has resolved (paper: "
        "closed by settlement), with 95% bootstrap intervals clustered by market. The paper "
        f"run fills at its live book when it sees the order ({RUN_DELAY}), the backtest at "
        f"the recorded book {delay_s} s after the wallet's fill; the backtest's sizing follows "
        f"equity before fees. Data gaps: {'; '.join(RUN_GAPS)}.",
    )


def main(argv: Sequence[str] | None = None) -> None:
    parser = base_parser(__doc__ or "")
    parser.add_argument(
        "--paper-config", type=Path, help="paper config (default: <config-dir>/paper.toml)"
    )
    parser.add_argument("--paper-store", type=Path, help="paper store (default: the config's)")
    parser.add_argument("--end", type=_utc, help="cut-off (default: the newest paper event)")
    parser.add_argument("--delay", type=int, default=DELAY_S, help="backtest delay, seconds")
    parser.add_argument("--no-backtest", action="store_true", help="skip the backtest comparison")
    args = parser.parse_args(argv)
    config_dir: Path = args.config_dir.expanduser().resolve()
    paper_path: Path = (args.paper_config or config_dir / "paper.toml").expanduser().resolve()
    with contextlib.chdir(config_dir.parent):  # relative config paths resolve there
        cfg = load_config(paper_path)
        base = None
        if not args.no_backtest:
            base = load_job(config_dir / "backtest-local.toml")
            base = replace(base, wallets=load_wallets_config(cfg.wallets_config))
    store_path: Path = (args.paper_store or cfg.store_path).expanduser()
    began = monotonic()
    paper = asyncio.run(read_paper(cfg, store_path, args.end))
    print(f"paper store read in {monotonic() - began:.1f} s", file=sys.stderr)
    names = list(paper.bankrolls)
    summaries = [summarise(n, paper.bankrolls[n], paper.trades, paper.cutoff) for n in names]
    for problem in _check(paper, summaries):
        print(f"warning: {problem}", file=sys.stderr)

    window = _span(paper.start, paper.cutoff)
    venue = "US" if cfg.fee == "us" else "International"
    title = headline(summaries, paper.cutoff - paper.start, venue)
    tables = [portfolio_table(summaries, window, " ".join(paper.notes))]
    tables += both_sides_tables(summaries)
    if base is not None and not base.cfg.recording_store_path.is_file():
        print(f"backtest skipped: no {base.cfg.recording_store_path}", file=sys.stderr)
    elif base is not None:
        bt = asyncio.run(run_backtest(base, cfg, paper.start, paper.cutoff, args.delay))
        if bt is not None:
            print(f"backtest ran in {bt.seconds:.0f} s", file=sys.stderr)
            comparisons = [
                compare(
                    n,
                    paper_entries(paper.trades, n, paper.start, bt.end),
                    bt.entries.get(n, ()),
                )
                for n in names
            ]
            tables.append(comparison_table(comparisons, bt, cfg, args.delay))
    write_tables(
        args.out_dir,
        NAME,
        title,
        f"{len(names)} smart-wallet followings traded on paper, each with its own portfolio: "
        "signals from the followed wallets' live orders, entries sized by the "
        f"`{cfg.strategy.definition_id}@{cfg.strategy.version}` strategy and filled at the "
        f"live order book, {exits_note(cfg)}, under the risk gate. The followings share "
        "wallets and games (one wallet's order can open a position in several of them), so "
        f"their results are not independent. {fee_note(cfg)} Data gaps: {'; '.join(RUN_GAPS)}.",
        tables,
    )
    curves = {n: realized_steps(paper.trades, n, paper.start, paper.cutoff) for n in names}
    note = f"Paper run {window}; closed positions only, open positions excluded; {venue} fees"
    _plot(curves, title, args.out_dir, note)


if __name__ == "__main__":
    main()
