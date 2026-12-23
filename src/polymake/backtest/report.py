"""Backtest report: the ledger of entry fills, fee models, grouped returns and the funnel.

Pure apart from ``write_ledger_csv``. Resolution outcomes are read only here, after the
replay, never by a handler. Every smart order lands in exactly one funnel bucket; a
stage whose parts miss its total shows the gap as ``unaccounted`` rather than hiding it.
Money stays ``Decimal``; floats appear only inside the bootstrap's random draws.

A position's ``kickoff`` exit is its first exit order, unless that comes after the
scheduled ``exit_at``: watchers send no order without a book and retry later, so a
scheduled exit that found none is reported with the status the venue would have given
(``RunResult.unsent_exits``) and later retries are ignored, as in the Phase 3 flow.

Plans: docs/plans/phase3-signals.md step B2, docs/plans/phase4-paper.md step B1.
"""

from __future__ import annotations

import csv
import random
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Literal, TextIO
from uuid import UUID

from polymake.events.base import EventBase
from polymake.events.clock import Tick
from polymake.events.market import MarketIndex
from polymake.events.order import FillLevel, OrderFilled, OrderIntent, OrderRejected
from polymake.events.primitives import exact_div
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal

__all__ = [
    "BOOTSTRAP_RESAMPLES",
    "BOOTSTRAP_SEED",
    "EXIT_HAIRCUT",
    "FEE_MODELS",
    "HEADLINE_FEE_MODEL",
    "THIN_MARKETS",
    "FeeModel",
    "Funnel",
    "FunnelStage",
    "LedgerRow",
    "RunCounts",
    "RunResult",
    "SummaryRow",
    "UnsentExit",
    "cluster_bootstrap",
    "format_report",
    "funnel",
    "ledger",
    "position_return",
    "summarise",
    "unsent_exits",
    "write_ledger_csv",
]

FeeModelName = Literal["gross", "intl", "us", "us_rebate"]
ExitKind = Literal["kickoff", "resolution"]
ExitStatus = Literal["filled", "partial", "no_book", "no_liquidity", "retention", "missing"]
"""``missing``: no exit result (the run ended or the market resolved first)."""
Resolution = Literal["won", "lost", "half"]

EXITS: tuple[ExitKind, ...] = ("kickoff", "resolution")
EXIT_HAIRCUT = Decimal("0.05")
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 20261220
THIN_MARKETS = 30
HEADLINE_FEE_MODEL: FeeModelName = "us"
REJECT_REASONS = ("no_book", "no_liquidity", "retention")
_VERDICTS = ("approved", "resized", "blocked")
_WATCHER_KEYS = (
    "exit_at",
    "take_profit",
    "stop_loss",
    "kill",
    "exit_retry",
    "no_quote",
    "quote_stale",
    "settled",
    "unresolved",
)
_PAYOUT: Mapping[Resolution, Decimal] = {
    "won": Decimal(1),
    "lost": Decimal(0),
    "half": Decimal("0.5"),
}


@dataclass(frozen=True)
class FeeModel:
    """Taker fee ``theta * size * p * (1 - p)`` per order, rounded half-even to ``quantum``."""

    theta: Decimal
    quantum: Decimal

    def fee(self, levels: Iterable[FillLevel]) -> Decimal:
        raw = sum((self.theta * lv.size * lv.price * (1 - lv.price) for lv in levels), Decimal(0))
        return raw.quantize(self.quantum, rounding=ROUND_HALF_EVEN)


FEE_MODELS: Mapping[FeeModelName, FeeModel] = {
    "gross": FeeModel(Decimal(0), Decimal("0.01")),
    "intl": FeeModel(Decimal("0.05"), Decimal("0.00001")),
    "us": FeeModel(Decimal("0.0695"), Decimal("0.01")),
    "us_rebate": FeeModel(Decimal("0.02085"), Decimal("0.01")),
}


# --- ledger input -----------------------------------------------------------------


@dataclass(frozen=True)
class RunCounts:
    """What the engine and strategy counted for one run's following."""

    orders_seen: int
    engine: Mapping[str, int]
    """The engine's counter for this following, as it is (its ``signal`` key is checked
    against the signals in the events)."""
    strategy: Mapping[str, int]
    """The strategy's counter, as it is (its ``intent`` key is checked against the entry
    intents in the events)."""
    risk: Mapping[str, int] | None = None
    """The risk gate's counter (its verdicts are checked against the decisions)."""
    watchers: Mapping[str, int] | None = None


@dataclass(frozen=True)
class RunResult:
    """One replay (one following at one delay): the events it returned plus its counts."""

    following: str
    delay_s: int
    events: Sequence[EventBase]
    counts: RunCounts
    unsent_exits: Mapping[UUID, ExitStatus] = field(default_factory=dict[UUID, ExitStatus])
    """Status of each ``unsent_exits`` entry at its scheduled time, by entry intent id."""


# --- ledger -----------------------------------------------------------------------


def _notional(levels: Iterable[FillLevel]) -> Decimal:
    return sum((lv.size * lv.price for lv in levels), Decimal(0))


def _size(levels: Iterable[FillLevel]) -> Decimal:
    return sum((lv.size for lv in levels), Decimal(0))


@dataclass(frozen=True)
class LedgerRow:
    following: str
    delay_s: int
    sport: str
    condition_id: str
    token_id: str
    wallet: str
    rank: int
    entry_at: datetime
    entry_levels: tuple[FillLevel, ...]
    exit_status: ExitStatus
    exit_at: datetime | None
    exit_levels: tuple[FillLevel, ...]
    exit_remainder_price: Decimal | None
    """Value per share of an unfilled exit remainder: ``max(best bid - 0.05, 0)``."""
    exit_in_play: bool
    """The exit happened at or after the final known kickoff (it moved earlier)."""
    outcome: Resolution | None

    @property
    def entry_size(self) -> Decimal:
        return _size(self.entry_levels)

    @property
    def cost(self) -> Decimal:
        return _notional(self.entry_levels)


def _resolution(outcome: str | None, token_id: str) -> Resolution | None:
    if outcome is None:
        return None
    if outcome == "half":
        return "half"
    return "won" if outcome == f"won:{token_id}" else "lost"


@dataclass(frozen=True)
class UnsentExit:
    entry_intent_id: UUID
    token_id: str
    at: datetime


@dataclass(frozen=True)
class _Entry:
    intent: OrderIntent
    fill: OrderFilled
    first_exit: OrderIntent | None
    ticks: Sequence[datetime]
    """Every tick time in the run, ascending."""

    @property
    def scheduled(self) -> datetime | None:
        """The first tick at or after the exit time (and the entry fill): when the watcher
        first could send the exit. Without such a tick, the exit time itself."""
        plan = self.intent.payload.exit_plan
        if plan is None or plan.exit_at is None:
            return None
        due = max(plan.exit_at, self.fill.ts)
        i = bisect_left(self.ticks, due)
        return self.ticks[i] if i < len(self.ticks) else due

    @property
    def unsent(self) -> bool:
        """The scheduled exit never became an order (a later one, if any, is a retry)."""
        due = self.scheduled
        return due is not None and (self.first_exit is None or self.first_exit.ts > due)


def _entries(events: Sequence[EventBase]) -> list[_Entry]:
    """Every entry fill, in event order, with the first exit intent that closes it."""
    intents = {e.event_id: e for e in events if isinstance(e, OrderIntent)}
    ticks = sorted({e.ts for e in events if isinstance(e, Tick)})
    first_exit: dict[UUID, OrderIntent] = {}
    for i in intents.values():
        if i.payload.purpose == "exit" and i.payload.closes is not None:
            first_exit.setdefault(i.payload.closes, i)
    out: list[_Entry] = []
    for fill in events:
        if not isinstance(fill, OrderFilled):
            continue
        intent = intents.get(fill.payload.intent_id)
        if intent is None:
            raise ValueError(f"fill {fill.event_id} has no intent in the run")
        if intent.payload.purpose == "entry":
            out.append(_Entry(intent, fill, first_exit.get(intent.event_id), ticks))
    return out


def unsent_exits(events: Sequence[EventBase]) -> list[UnsentExit]:
    """Scheduled exits that never became an order; the caller looks up each one's status."""
    out: list[UnsentExit] = []
    for e in _entries(events):
        due = e.scheduled
        if e.unsent and due is not None:
            out.append(UnsentExit(e.intent.event_id, e.intent.payload.token_id, due))
    return out


def ledger(run: RunResult, markets: MarketIndex) -> list[LedgerRow]:
    """One row per entry fill, in event order; ``markets`` is the final market state."""
    signals = {e.event_id: e for e in run.events if isinstance(e, SmartFlowSignal)}
    results: dict[UUID, OrderFilled | OrderRejected] = {
        e.payload.intent_id: e for e in run.events if isinstance(e, OrderFilled | OrderRejected)
    }
    rows: list[LedgerRow] = []
    for entry in _entries(run.events):
        intent = entry.intent
        signal = signals.get(intent.causation_id) if intent.causation_id else None
        if signal is None:
            raise ValueError(f"entry intent {intent.event_id} has no signal in the run")
        rows.append(_row(run, markets, signal, entry, results))
    return rows


def _row(
    run: RunResult,
    markets: MarketIndex,
    signal: SmartFlowSignal,
    entry: _Entry,
    results: Mapping[UUID, OrderFilled | OrderRejected],
) -> LedgerRow:
    s = signal.payload
    fill = entry.fill
    status: ExitStatus = "missing"
    exit_at: datetime | None = None
    exit_levels: tuple[FillLevel, ...] = ()
    remainder_price: Decimal | None = None
    if entry.unsent:
        status = run.unsent_exits.get(entry.intent.event_id, "missing")
        exit_at = entry.scheduled
    else:
        exit_intent = entry.first_exit
        result = None if exit_intent is None else results.get(exit_intent.event_id)
        if isinstance(result, OrderRejected):
            status = result.payload.reason
        elif isinstance(result, OrderFilled):
            exit_levels = result.payload.levels
            status = "filled"
            if result.payload.filled_size < fill.payload.filled_size:
                status = "partial"
                best_bid = max(lv.price for lv in exit_levels)
                remainder_price = max(best_bid - EXIT_HAIRCUT, Decimal(0))
        exit_at = None if result is None else result.ts
    ctx = markets.context(s.condition_id)
    kickoff = None if ctx is None else ctx.kickoff_at
    return LedgerRow(
        following=run.following,
        delay_s=run.delay_s,
        sport="unknown" if ctx is None else ctx.sport.value,
        condition_id=s.condition_id,
        token_id=s.token_id,
        wallet=s.wallet,
        rank=s.wallet_rank,
        entry_at=fill.ts,
        entry_levels=fill.payload.levels,
        exit_status=status,
        exit_at=exit_at,
        exit_levels=exit_levels,
        exit_remainder_price=remainder_price,
        exit_in_play=exit_at is not None and kickoff is not None and exit_at >= kickoff,
        outcome=_resolution(markets.outcome(s.condition_id), s.token_id),
    )


def position_return(row: LedgerRow, exit: ExitKind, model: FeeModelName) -> Decimal | None:
    """``(proceeds - fees - cost) / (cost + entry fee)``; ``None`` when the exit is excluded."""
    fees = FEE_MODELS[model]
    entry_fee = fees.fee(row.entry_levels)
    if exit == "kickoff":
        if row.exit_status not in ("filled", "partial"):
            return None
        remainder = row.entry_size - _size(row.exit_levels)
        proceeds = _notional(row.exit_levels) + remainder * (row.exit_remainder_price or 0)
        exit_fee = fees.fee(row.exit_levels)
    else:
        if row.outcome is None:
            return None
        proceeds = row.entry_size * _PAYOUT[row.outcome]
        exit_fee = Decimal(0)
    return exact_div(proceeds - entry_fee - exit_fee - row.cost, row.cost + entry_fee)


def _exclusion(row: LedgerRow, exit: ExitKind) -> str:
    return f"exit_{row.exit_status}" if exit == "kickoff" else "unresolved"


# --- summary ----------------------------------------------------------------------


def cluster_bootstrap(
    clusters: Sequence[Sequence[Decimal]],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[Decimal, Decimal]:
    """95% percentile interval of the mean, resampling whole clusters (markets)."""
    sums = [(sum(c, Decimal(0)), len(c)) for c in clusters if c]
    if not sums:
        raise ValueError("no observations")
    rng = random.Random(seed)
    means: list[Decimal] = []
    for _ in range(resamples):
        picks = rng.choices(sums, k=len(sums))
        total = sum((s for s, _ in picks), Decimal(0))
        means.append(exact_div(total, Decimal(sum(n for _, n in picks))))
    means.sort()
    return means[(resamples - 1) * 25 // 1000], means[(resamples - 1) * 975 // 1000]


@dataclass(frozen=True)
class SummaryRow:
    following: str
    delay_s: int
    sport: str
    exit: ExitKind
    n_positions: int
    n_markets: int
    n_wallets: int
    mean_return: Mapping[FeeModelName, Decimal | None]
    hit_rate: Decimal | None
    """Share of positions with a positive gross return."""
    interval: tuple[Decimal, Decimal] | None
    """95% market-clustered bootstrap of the headline (``us``) mean return."""
    thin: bool
    excluded: Mapping[str, int] = field(default_factory=dict[str, int])


_GroupKey = tuple[str, int, str, ExitKind]


def _summary_row(key: _GroupKey, rows: Sequence[LedgerRow]) -> SummaryRow:
    following, delay_s, sport, exit = key
    kept: list[LedgerRow] = []
    excluded: Counter[str] = Counter()
    for r in rows:
        if position_return(r, exit, "gross") is None:
            excluded[_exclusion(r, exit)] += 1
        else:
            kept.append(r)
    returns: dict[FeeModelName, list[Decimal]] = {
        m: [position_return(r, exit, m) or Decimal(0) for r in kept] for m in FEE_MODELS
    }
    n = len(kept)
    markets = {r.condition_id for r in kept}
    by_market: dict[str, list[Decimal]] = {}
    for r, ret in zip(kept, returns[HEADLINE_FEE_MODEL], strict=True):
        by_market.setdefault(r.condition_id, []).append(ret)
    return SummaryRow(
        following=following,
        delay_s=delay_s,
        sport=sport,
        exit=exit,
        n_positions=n,
        n_markets=len(markets),
        n_wallets=len({r.wallet for r in kept}),
        mean_return={
            m: exact_div(sum(rs, Decimal(0)), Decimal(n)) if n else None
            for m, rs in returns.items()
        },
        hit_rate=exact_div(Decimal(sum(1 for x in returns["gross"] if x > 0)), Decimal(n))
        if n
        else None,
        interval=cluster_bootstrap(list(by_market.values())) if n else None,
        thin=len(markets) < THIN_MARKETS,
        excluded=dict(sorted(excluded.items())),
    )


def summarise(rows: Sequence[LedgerRow]) -> list[SummaryRow]:
    """Group by following x delay x sport (each sport and ``all``) x exit."""
    groups: dict[_GroupKey, list[LedgerRow]] = {}
    for r in rows:
        for sport in ("all", r.sport):
            for exit in EXITS:
                groups.setdefault((r.following, r.delay_s, sport, exit), []).append(r)
    followings = list(dict.fromkeys(r.following for r in rows))
    order = sorted(
        groups,
        key=lambda k: (followings.index(k[0]), k[1], k[2] != "all", k[2], EXITS.index(k[3])),
    )
    return [_summary_row(k, groups[k]) for k in order]


# --- funnel -----------------------------------------------------------------------


@dataclass(frozen=True)
class FunnelStage:
    name: str
    total: int
    parts: tuple[tuple[str, int], ...]

    @property
    def unaccounted(self) -> int:
        return self.total - sum(n for _, n in self.parts)


@dataclass(frozen=True)
class Funnel:
    following: str
    delay_s: int
    stages: tuple[FunnelStage, ...]
    watchers: tuple[tuple[str, int], ...] | None = None


def _checked(counts: Mapping[str, int], key: str, expected: int) -> dict[str, int]:
    """``counts`` without ``key``; raise if a present ``key`` disagrees with the events."""
    rest = {k: v for k, v in counts.items() if k != key}
    if key in counts and counts[key] != expected:
        raise ValueError(f"counter {key}={counts[key]} but the events hold {expected}")
    return rest


def funnel(run: RunResult) -> Funnel:
    """orders seen -> engine dispositions + signals -> strategy skips + intents -> results,
    then the risk verdicts on those intents (when the run had a risk gate)."""
    n_signals = sum(1 for e in run.events if isinstance(e, SmartFlowSignal))
    entries = {
        e.event_id
        for e in run.events
        if isinstance(e, OrderIntent) and e.payload.purpose == "entry"
    }
    filled = sum(
        1 for e in run.events if isinstance(e, OrderFilled) and e.payload.intent_id in entries
    )
    rejected = Counter(
        e.payload.reason
        for e in run.events
        if isinstance(e, OrderRejected) and e.payload.intent_id in entries
    )
    decisions = [e.payload for e in run.events if isinstance(e, RiskDecision)]
    verdicts = Counter(d.verdict for d in decisions if d.intent_id in entries)
    blocked = Counter(
        "blocked:" + "+".join(d.reasons)
        for d in decisions
        if d.intent_id in entries and d.verdict == "blocked"
    )
    c = run.counts
    engine = _checked(c.engine, "signal", n_signals)
    strategy = _checked(c.strategy, "intent", len(entries))
    if c.risk is not None and sum(c.risk.get(v, 0) for v in _VERDICTS) != len(decisions):
        raise ValueError(f"risk counter {dict(c.risk)} but the events hold {len(decisions)}")
    stages = (
        FunnelStage(
            "orders_seen", c.orders_seen, (*sorted(engine.items()), ("signals", n_signals))
        ),
        FunnelStage("signals", n_signals, (*sorted(strategy.items()), ("intents", len(entries)))),
        FunnelStage(
            "intents",
            len(entries),
            (
                ("filled", filled),
                *((r, rejected[r]) for r in REJECT_REASONS),
                ("blocked", verdicts["blocked"]),
            ),
        ),
    )
    if decisions:
        risk = (("approved", verdicts["approved"]), ("resized", verdicts["resized"]))
        stages += (FunnelStage("risk", len(entries), (*risk, *sorted(blocked.items()))),)
    watchers = None
    if c.watchers is not None:
        extra = sorted(k for k in c.watchers if k not in _WATCHER_KEYS)
        watchers = tuple((k, c.watchers.get(k, 0)) for k in (*_WATCHER_KEYS, *extra))
    return Funnel(run.following, run.delay_s, stages, watchers)


# --- output -----------------------------------------------------------------------

_CSV_FIELDS = (
    "following",
    "delay_s",
    "sport",
    "condition_id",
    "token_id",
    "wallet",
    "rank",
    "entry_at",
    "entry_size",
    "entry_cost",
    "entry_levels",
    "exit_status",
    "exit_at",
    "exit_levels",
    "exit_remainder_price",
    "exit_in_play",
    "outcome",
    *(f"{x}_{m}" for x in EXITS for m in FEE_MODELS),
)


def _levels_text(levels: Iterable[FillLevel]) -> str:
    return ";".join(f"{lv.price}x{lv.size}" for lv in levels)


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _csv_record(r: LedgerRow) -> list[str]:
    values: list[object] = [
        r.following,
        r.delay_s,
        r.sport,
        r.condition_id,
        r.token_id,
        r.wallet,
        r.rank,
        r.entry_at,
        r.entry_size,
        r.cost,
        _levels_text(r.entry_levels),
        r.exit_status,
        r.exit_at,
        _levels_text(r.exit_levels),
        r.exit_remainder_price,
        r.exit_in_play,
        r.outcome,
        *(position_return(r, x, m) for x in EXITS for m in FEE_MODELS),
    ]
    return [_text(v) for v in values]


def write_ledger_csv(rows: Iterable[LedgerRow], out: Path | TextIO) -> None:
    if isinstance(out, Path):
        with out.open("w", newline="", encoding="utf-8") as fh:
            write_ledger_csv(rows, fh)
        return
    writer = csv.writer(out)
    writer.writerow(_CSV_FIELDS)
    writer.writerows(_csv_record(r) for r in rows)


_HEADER = (
    "Candidates come from today's leaderboard, so every result is optimistic. "
    "Delay 0 is an oracle, not a scenario. Interval: 95% market-clustered bootstrap "
    f"of the {HEADLINE_FEE_MODEL} mean."
)
_COLUMNS = (
    "following",
    "delay",
    "sport",
    "exit",
    "n",
    "mkts",
    "wallets",
    *FEE_MODELS,
    "hit",
    "ci95",
    "thin",
    "excluded",
)


def _pct(d: Decimal | None) -> str:
    return "-" if d is None else f"{d * 100:.1f}%"


def _table_cells(s: SummaryRow) -> list[str]:
    interval = "-" if s.interval is None else f"[{_pct(s.interval[0])}, {_pct(s.interval[1])}]"
    return [
        s.following,
        f"{s.delay_s}s",
        s.sport,
        s.exit,
        str(s.n_positions),
        str(s.n_markets),
        str(s.n_wallets),
        *(_pct(s.mean_return[m]) for m in FEE_MODELS),
        _pct(s.hit_rate),
        interval,
        "thin" if s.thin else "",
        " ".join(f"{k}={v}" for k, v in s.excluded.items()),
    ]


def _funnel_line(f: Funnel) -> str:
    stages: list[str] = []
    for st in f.stages:
        parts = " + ".join(f"{name} {n}" for name, n in st.parts)
        gap = f" (unaccounted {st.unaccounted})" if st.unaccounted else ""
        stages.append(f"{st.name} {st.total} = {parts}{gap}")
    return f"{f.following} {f.delay_s}s: " + " | ".join(stages)


def format_report(summary: Sequence[SummaryRow], funnels: Sequence[Funnel]) -> str:
    table = [list(_COLUMNS), *(_table_cells(s) for s in summary)]
    widths = [max(len(row[i]) for row in table) for i in range(len(_COLUMNS))]
    lines = [_HEADER, ""]
    lines += [
        "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip() for row in table
    ]
    lines += ["", "Funnel:", *(_funnel_line(f) for f in funnels)]
    watched = [f for f in funnels if f.watchers is not None]
    if watched:
        lines += ["", "Watchers:", *(_watchers_line(f) for f in watched)]
    return "\n".join(lines) + "\n"


def _watchers_line(f: Funnel) -> str:
    counts = ", ".join(f"{name} {n}" for name, n in f.watchers or ())
    return f"{f.following} {f.delay_s}s: {counts}"
