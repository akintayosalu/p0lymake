"""Read-only strategy views for the explorer's Strategies tab: one per paper following.

Pure. Names and texts are each rule's and scorer's ``describe`` (built from their pinned
constants; ``polymake.explorer_cli`` looks them up), never free text, so they cannot drift
from the definitions. The numbers are the portfolio summary ``PaperBook`` gives the Paper tab.
Plan: docs/plans/strategies-explorer.md.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from polymake.contracts.plugins import Description, PluginRef
from polymake.events.wallet import SmartWalletSet
from polymake.explorer.paper import Copy, Marks, PaperBook
from polymake.explorer.views import Explorer, Picked, pick, rank_in

__all__ = [
    "DayPoint",
    "StrategySpec",
    "copied_by",
    "daily_series",
    "followed",
    "strategy_detail",
    "strategy_rows",
    "strategy_wallets",
    "wallet_strategies",
]

Json = dict[str, object]
_SUMMARY = (
    "bankroll",
    "equity",
    "realized",
    "unrealized",
    "if_sold_now",
    "unmarked",
    "fees",
    "open",
    "max_open",
    "closed",
    "won",
    "lost",
)


@dataclass(frozen=True)
class StrategySpec:
    """A paper following with its rule's and scorer's descriptions."""

    name: str
    rule_ref: PluginRef
    set_ref: PluginRef
    max_rank: int | None
    rule: Description
    wallet_set: Description

    @property
    def set_key(self) -> tuple[str, str]:
        return (self.set_ref.definition_id, self.set_ref.version)

    @property
    def cut(self) -> str:
        return "all" if self.max_rank is None else f"top {self.max_rank}"

    @property
    def title(self) -> str:
        return f"{self.rule.short} · {self.wallet_set.short} · {self.cut}"

    @property
    def follows(self) -> str:
        return (
            "Every wallet in the newest set"
            if self.max_rank is None
            else f"The top {self.max_rank} wallets of the newest set"
        )

    @property
    def points(self) -> dict[str, tuple[str, ...]]:
        return {
            "Copies": self.rule.points,
            "Smart wallets": self.wallet_set.points,
            "Follows": (self.follows,),
        }

    @property
    def text(self) -> str:
        follows = (
            "Follows every wallet in the newest set."
            if self.max_rank is None
            else f"Follows the top {self.max_rank} wallets of the newest set."
        )
        return f"{self.rule.text} {self.wallet_set.text} {follows}"


def _newest(sets: Iterable[SmartWalletSet]) -> dict[tuple[str, str], SmartWalletSet]:
    """The newest set (by ``as_of``; the later written on a tie) of each scorer."""
    newest: dict[tuple[str, str], SmartWalletSet] = {}
    for s in sets:
        key = (s.payload.definition_id, s.payload.version)
        held = newest.get(key)
        if held is None or s.payload.as_of >= held.payload.as_of:
            newest[key] = s
    return newest


def _row(
    book: PaperBook,
    marks: Marks,
    newest: dict[tuple[str, str], SmartWalletSet],
    spec: StrategySpec,
) -> Json:
    s = newest.get(spec.set_key)
    size = 0 if s is None else len(s.payload.wallets)
    if spec.max_rank is not None:
        size = min(size, spec.max_rank)
    summary = book.summary(spec.name, marks) or {}
    won, lost = summary.get("won"), summary.get("lost")
    win_rate = None
    if isinstance(won, int) and isinstance(lost, int) and won + lost:
        win_rate = won / (won + lost)
    return {
        "name": spec.name,
        "title": spec.title,
        "text": spec.text,
        "points": spec.points,
        "rule": f"{spec.rule_ref.definition_id}@{spec.rule_ref.version}",
        "wallet_set": "@".join(spec.set_key),
        "max_rank": spec.max_rank,
        "set_size": size,
        "set_as_of": None if s is None else s.payload.as_of.isoformat(),
        "set_note": "no set yet" if s is None else None,
        **{k: summary.get(k) for k in _SUMMARY},
        "win_rate": win_rate,
    }


def strategy_rows(
    book: PaperBook,
    marks: Marks,
    sets: Iterable[SmartWalletSet],
    strategies: Sequence[StrategySpec],
) -> list[Json]:
    """One row per strategy, in the given (config) order."""
    newest = _newest(sets)
    return [_row(book, marks, newest, spec) for spec in strategies]


@dataclass(frozen=True)
class DayPoint:
    day: date
    pnl: Decimal
    """Realized P&L closed that UTC day."""
    cumulative: Decimal
    closes: int


def daily_series(series: Sequence[tuple[datetime, Decimal]]) -> list[DayPoint]:
    """One point per UTC day with closes: that day's realized P&L and the running total."""
    out: list[DayPoint] = []
    before = Decimal(0)
    for at, realized in series:
        day = at.date()
        if out and out[-1].day == day:
            last = out[-1]
            out[-1] = DayPoint(day, realized - before, realized, last.closes + 1)
        else:
            before = out[-1].cumulative if out else Decimal(0)
            out.append(DayPoint(day, realized - before, realized, 1))
    return out


def strategy_detail(
    book: PaperBook,
    marks: Marks,
    sets: Iterable[SmartWalletSet],
    spec: StrategySpec,
) -> Json | None:
    """The strategy's row plus its realized series, open positions and closed trades."""
    detail = book.detail(spec.name, marks)
    if detail is None:
        return None
    return {
        **_row(book, marks, _newest(sets), spec),
        "series": [
            {"at": at.isoformat(), "realized": float(round(realized, 2))}
            for at, realized in book.realized_series(spec.name)
        ],
        "daily": [
            {
                "day": d.day.isoformat(),
                "pnl": float(round(d.pnl, 2)),
                "cumulative": float(round(d.cumulative, 2)),
                "closes": d.closes,
            }
            for d in daily_series(book.realized_series(spec.name))
        ],
        "positions": detail["positions"],
        "trades": detail["trades"],
    }


# --- wallets in strategy context (step W1) ------------------------------------------------


def followed(spec: StrategySpec, sets: Iterable[SmartWalletSet]) -> list[Picked]:
    """The wallets the strategy follows: its scorer's newest stored set, cut at ``max_rank``."""
    s = _newest(sets).get(spec.set_key)
    cut = spec.max_rank if spec.max_rank is not None else 1_000_000
    return pick(s, 1, cut)


def strategy_wallets(
    explorer: Explorer,
    book: PaperBook,
    sets: Iterable[SmartWalletSet],
    spec: StrategySpec,
    start: datetime,
    end: datetime,
) -> list[Json]:
    """One row per followed wallet: its window tally, what the paper run saw of it, and what
    this strategy signalled and copied."""
    picked = followed(spec, sets)
    signals = book.signal_counts(spec.name)
    copies: dict[str, list[Copy]] = {}
    for c in book.copies():
        if c.portfolio == spec.name:
            copies.setdefault(c.wallet, []).append(c)
    unit = spec.wallet_set.unit or "raw"
    rows: list[Json] = []
    for p, row in zip(picked, explorer.wallet_rows(picked, start, end), strict=True):
        seen = book.seen(p.wallet)
        mine = copies.get(p.wallet, [])
        rows.append(
            {
                **row,
                "score": None if p.score is None else float(p.score),
                "score_unit": unit,
                "orders_seen": 0 if seen is None else seen.orders,
                "last_seen": None if seen is None else seen.last.isoformat(),
                "signals": signals.get(p.wallet, 0),
                "copied": len(mine),
                "copied_pnl": float(round(sum((c.realized for c in mine), Decimal(0)), 2)),
            }
        )
    return rows


def wallet_strategies(
    wallet: str, sets: Iterable[SmartWalletSet], strategies: Sequence[StrategySpec]
) -> list[Json]:
    """The wallet's rank in each strategy's newest set, and whether the strategy follows it."""
    newest = _newest(sets)
    out: list[Json] = []
    for spec in strategies:
        rank = rank_in(newest.get(spec.set_key), wallet)
        included = rank is not None and (spec.max_rank is None or rank <= spec.max_rank)
        out.append({"name": spec.name, "title": spec.title, "rank": rank, "included": included})
    return out


def copied_by(book: PaperBook, wallet: str) -> dict[str, list[Json]]:
    """token id -> the strategies whose paper run filled a copy of this wallet's buy."""
    out: dict[str, list[Json]] = {}
    for c in book.copies():
        if c.wallet == wallet:
            out.setdefault(c.token_id, []).append(
                {"strategy": c.portfolio, "result": c.result, "pnl": float(round(c.realized, 2))}
            )
    return out
