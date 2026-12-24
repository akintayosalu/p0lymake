"""Finding 4: does a wallet's past return predict its next one?

Uses every settled position in the wallets store (leaderboard seeds and their history). A
bet is a position's latest stored version, dated when it was placed (``bet_date``: first
entry, else the game date; never the last event, which is the redeem time of a redeemed
winner and would move winners later), with the scorers' fee-inclusive cost and net PnL. The
wallets were selected on profit in these same periods, so the comparison describes
leaderboard wallets only (see ``selection_note``). For each pair of periods it ranks the
wallets with at least ``MIN_BETS`` bets in both by their dollar-weighted return in the
earlier one and compares with the later one: Spearman's rank correlation and the later
return of each quarter. It also counts wallets profitable in all three periods against the
number expected if each period were an independent coin with that period's share of
profitable wallets. Plan: docs/plans/phase2-wallets.md (N1).
"""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from polymake.wallets.history import History
from polymake.wallets.scorers.common import cost, net_pnl
from research._common import (
    Table,
    base_parser,
    bet_date,
    load_history,
    pct,
    selection_note,
    slug_kind,
    wallets_store,
    write_tables,
)
from research._stats import quarters, rank_correlation, rank_correlation_ci

NAME = "persistence"
MIN_BETS = 10
BIG_BET = Decimal(10_000)
WEAK = 0.2
"""A significant rank correlation below this is reported as little persistence."""


@dataclass(frozen=True)
class Period:
    name: str
    start: datetime
    end: datetime
    """Exclusive."""

    def holds(self, at: datetime) -> bool:
        return self.start <= at < self.end


def _d(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, tzinfo=UTC)


PERIODS = (
    Period("Apr-Jun", _d(2026, 4, 1), _d(2026, 7, 1)),
    Period("Sep-Oct", _d(2026, 9, 1), _d(2026, 11, 1)),
    Period("Nov-Dec", _d(2026, 11, 1), _d(2026, 12, 23)),
)
SPLITS = ((PERIODS[0], PERIODS[1]), (PERIODS[1], PERIODS[2]))


@dataclass(frozen=True)
class Bet:
    at: datetime
    cost: Decimal
    pnl: Decimal
    kind: str
    """``slug_kind`` of the market."""

    @property
    def moneyline(self) -> bool:
        return self.kind == "moneyline"


def bets_by_wallet(history: History) -> dict[str, list[Bet]]:
    out: dict[str, list[Bet]] = {}
    for wallet, by_token in history.positions.items():
        for versions in by_token.values():
            p = versions[-1]
            c = cost(p)
            if c > 0:
                bet = Bet(bet_date(p), c, net_pnl(p), slug_kind(p.slug))
                out.setdefault(wallet, []).append(bet)
    return out


def dollar_return(bets: Sequence[Bet]) -> float:
    return float(sum((b.pnl for b in bets), Decimal(0)) / sum((b.cost for b in bets), Decimal(0)))


@dataclass(frozen=True)
class Pair:
    wallet: str
    earlier: list[Bet]
    later: list[Bet]


def pairs(
    bets: Mapping[str, Sequence[Bet]], a: Period, b: Period, min_bets: int = MIN_BETS
) -> list[Pair]:
    """Wallets with at least ``min_bets`` bets in both periods."""
    out: list[Pair] = []
    for wallet, bs in bets.items():
        earlier = [x for x in bs if a.holds(x.at)]
        later = [x for x in bs if b.holds(x.at)]
        if len(earlier) >= min_bets and len(later) >= min_bets:
            out.append(Pair(wallet, earlier, later))
    return out


@dataclass(frozen=True)
class Quarter:
    name: str
    n: int
    earlier: float
    later: float
    later_per_bet: float
    profitable_later: int


@dataclass(frozen=True)
class SplitResult:
    a: Period
    b: Period
    n: int
    rho: float
    ci: tuple[float, float]
    quarters: list[Quarter]


QUARTER_NAMES = ("top quarter", "2nd quarter", "3rd quarter", "bottom quarter")


def split_result(ps: Sequence[Pair], a: Period, b: Period) -> SplitResult | None:
    if len(ps) < 8:
        return None
    rho = rank_correlation(
        [dollar_return(p.earlier) for p in ps], [dollar_return(p.later) for p in ps]
    )
    groups = quarters(ps, key=lambda p: dollar_return(p.earlier))
    qs: list[Quarter] = []
    for name, g in (*zip(QUARTER_NAMES, groups, strict=True), ("all", list(ps))):
        later = [x for p in g for x in p.later]
        qs.append(
            Quarter(
                name,
                len(g),
                dollar_return([x for p in g for x in p.earlier]),
                dollar_return(later),
                sum(float(x.pnl / x.cost) for x in later) / len(later),
                sum(1 for p in g if dollar_return(p.later) > 0),
            )
        )
    return SplitResult(a, b, len(ps), rho, rank_correlation_ci(rho, len(ps)), qs)


@dataclass(frozen=True)
class Consistency:
    eligible: int
    share_profitable: list[float]
    in_all: int
    expected: float


def consistency(
    bets: Mapping[str, Sequence[Bet]], periods: Sequence[Period], min_bets: int = MIN_BETS
) -> Consistency:
    """Wallets profitable in every period vs the count if periods were independent."""
    per: dict[str, list[list[Bet]]] = {
        w: [[x for x in bs if p.holds(x.at)] for p in periods] for w, bs in bets.items()
    }
    eligible = [w for w, ps in per.items() if all(len(x) >= min_bets for x in ps)]
    if not eligible:
        return Consistency(0, [], 0, 0.0)
    profitable = {w: [sum((x.pnl for x in ps), Decimal(0)) > 0 for ps in per[w]] for w in eligible}
    shares = [sum(profitable[w][i] for w in eligible) / len(eligible) for i in range(len(periods))]
    return Consistency(
        len(eligible),
        shares,
        sum(1 for w in eligible if all(profitable[w])),
        len(eligible) * math.prod(shares),
    )


Selector = Callable[[Bet], bool]
TYPES: tuple[tuple[str, Selector], ...] = (
    ("Moneylines", lambda b: b.moneyline),
    ("All bet types", lambda b: True),
)
SIZES: tuple[tuple[str, Selector], ...] = (
    ("all bets", lambda b: True),
    ("$10k+ bets", lambda b: b.cost >= BIG_BET),
)


def kinds_by_period(bets: Mapping[str, Sequence[Bet]]) -> list[list[str]]:
    """Positions per period by market kind, so formats the classifier drops would show."""
    kinds = ("moneyline", "other type", "unrecognised")
    rows: list[list[str]] = []
    for p in PERIODS:
        counts = Counter(b.kind for bs in bets.values() for b in bs if p.holds(b.at))
        rows.append([p.name, f"{sum(counts.values()):,}", *(f"{counts[k]:,}" for k in kinds)])
    return rows


def headline(results: Mapping[tuple[str, str], list[SplitResult]]) -> str:
    rs = [r for found in results.values() for r in found]
    positive = [r.rho for r in rs if r.ci[0] > 0]
    if not positive:
        return "No persistence detected among leaderboard-selected wallets"
    if max(positive) < WEAK:
        return (
            "Little persistence among leaderboard-selected wallets: rank correlations "
            f"at most {max(r.rho for r in rs):+.2f}"
        )
    return "Some persistence among leaderboard-selected wallets"


def _flag(r: SplitResult) -> str:
    if r.ci[1] < 0:
        return "negative: mean reversion, or an artefact of selecting on profit"
    return "positive" if r.ci[0] > 0 else ""


def _select(bets: Mapping[str, Sequence[Bet]], *keep: Selector) -> dict[str, list[Bet]]:
    return {w: [b for b in bs if all(k(b) for k in keep)] for w, bs in bets.items()}


def _plot(results: Mapping[tuple[str, str], list[SplitResult]], out_dir: Path) -> None:
    from research._chart import COLORS, TEXT, new_figure, save, subtitle, zero_line

    fig, (left, right) = new_figure(headline(results), ncols=2)
    labels = [f"{t},\n{s}" for t, _ in TYPES for s, _ in SIZES]
    keys = [(t, s) for t, _ in TYPES for s, _ in SIZES]
    for k, (a, b) in enumerate(SPLITS):
        ys: list[float] = []
        xs: list[float] = []
        lo: list[float] = []
        hi: list[float] = []
        for i, key in enumerate(keys):
            r = next((r for r in results[key] if r.a == a and r.b == b), None)
            if r is None:
                continue
            ys.append(i + (k - 0.5) * 0.3)
            xs.append(r.rho)
            lo.append(r.rho - r.ci[0])
            hi.append(r.ci[1] - r.rho)
        left.errorbar(
            xs,
            ys,
            xerr=[lo, hi],
            fmt="o",
            color=COLORS[k],
            capsize=3,
            lw=1.5,
            ms=5,
            label=f"{a.name} → {b.name}",
        )
    zero_line(left, horizontal=False)
    left.set_yticks(range(len(labels)), labels)
    left.invert_yaxis()
    left.set_xlim(-1, 1)
    left.set_xlabel("Rank correlation, earlier vs later return (95% CI)")
    left.legend(loc="upper right", fontsize=9)
    subtitle(left, "Rank correlation by bet type and size")

    width = 0.36
    for k, (a, b) in enumerate(SPLITS):
        r = next(r for r in results[(TYPES[0][0], SIZES[0][0])] if r.a == a and r.b == b)
        qs = r.quarters[:4]
        x = [i + (k - 0.5) * width for i in range(4)]
        right.bar(
            x,
            [q.later * 100 for q in qs],
            width=width * 0.9,
            color=COLORS[k],
            label=f"{a.name} → {b.name}",
        )
        for xi, q in zip(x, qs, strict=True):
            right.annotate(
                f"{q.later * 100:+.1f}%",
                (xi, q.later * 100),
                xytext=(0, 3 if q.later >= 0 else -3),
                textcoords="offset points",
                ha="center",
                va="bottom" if q.later >= 0 else "top",
                fontsize=8,
                color=TEXT,
            )
    zero_line(right)
    right.set_xticks(range(4), [n.replace(" quarter", "\nquarter") for n in QUARTER_NAMES])
    right.set_xlabel("Wallets grouped by their earlier-period return")
    right.set_ylabel("Later-period return per $ staked (%)")
    right.legend(loc="lower right", fontsize=9)
    subtitle(right, "Moneylines, all bets: later return by earlier quarter")
    save(fig, out_dir, NAME)


def main(argv: Sequence[str] | None = None) -> None:
    parser = base_parser(__doc__ or "")
    parser.add_argument("--wallets-store", type=Path, help="the polymake-wallets store")
    args = parser.parse_args(argv)
    history, _ = asyncio.run(load_history(wallets_store(args)))
    bets = bets_by_wallet(history)
    results: dict[tuple[str, str], list[SplitResult]] = {}
    tables: list[Table] = []
    corr_rows: list[list[str]] = []
    for tname, tsel in TYPES:
        for sname, ssel in SIZES:
            chosen = _select(bets, tsel, ssel)
            found: list[SplitResult] = []
            for a, b in SPLITS:
                r = split_result(pairs(chosen, a, b), a, b)
                if r is None:
                    corr_rows.append([tname, sname, f"{a.name} → {b.name}", "<8", "-", "-", ""])
                    continue
                found.append(r)
                corr_rows.append(
                    [
                        tname,
                        sname,
                        f"{a.name} → {b.name}",
                        str(r.n),
                        f"{r.rho:+.2f}",
                        f"[{r.ci[0]:+.2f}, {r.ci[1]:+.2f}]",
                        _flag(r),
                    ]
                )
                tables.append(
                    Table(
                        f"{tname}, {sname}, {a.name} → {b.name}: by {a.name} return quarter",
                        [
                            "group",
                            "wallets",
                            f"{a.name} return",
                            f"{b.name} return",
                            f"{b.name} per bet",
                            f"profitable in {b.name}",
                        ],
                        [
                            [
                                q.name,
                                str(q.n),
                                pct(q.earlier),
                                pct(q.later),
                                pct(q.later_per_bet),
                                f"{q.profitable_later}/{q.n}",
                            ]
                            for q in r.quarters
                        ],
                    )
                )
            results[(tname, sname)] = found
    cons_rows: list[list[str]] = []
    for tname, tsel in TYPES:
        c = consistency(_select(bets, tsel), PERIODS)
        cons_rows.append(
            [
                tname,
                str(c.eligible),
                ", ".join(f"{s:.0%}" for s in c.share_profitable),
                str(c.in_all),
                f"{c.expected:.1f}",
            ]
        )
    head = [
        Table(
            "Rank correlation of earlier vs later return",
            ["bet types", "bet sizes", "periods", "wallets", "Spearman rho", "95% CI", "note"],
            corr_rows,
            note=f"Wallets with at least {MIN_BETS} settled bets in both periods; returns are "
            "PnL per dollar staked. The interval uses Fisher's z. An interval that excludes "
            "zero is flagged; a negative one can be mean reversion, but selecting wallets on "
            "profit in these periods can produce it too.",
        ),
        Table(
            "Profitable in all three periods vs chance",
            [
                "bet types",
                "wallets",
                "share profitable per period",
                "profitable in all",
                "expected",
            ],
            cons_rows,
            note=f"Wallets with at least {MIN_BETS} settled bets in each of "
            f"{', '.join(p.name for p in PERIODS)}. Expected: wallets x the product of each "
            "period's share of profitable wallets.",
        ),
        Table(
            "Settled positions per period by market kind",
            ["period", "positions", "moneyline", "other type", "unrecognised slug"],
            kinds_by_period(bets),
            note="`other type`: a game market with another suffix (draw, spread, total, prop). "
            "`unrecognised slug`: no `<league>-<a>-<b>-<date>` prefix, counted only in the all "
            "types rows; a large count would mean an old slug format the moneyline rows miss.",
        ),
    ]
    first, last = PERIODS[0].start, PERIODS[-1].end
    write_tables(
        args.out_dir,
        NAME,
        headline(results),
        f"{len(bets):,} wallets from the wallets store, settled positions placed from "
        f"{first:%Y-%m-%d} to {last:%Y-%m-%d} (exclusive), dated by first entry. Moneylines "
        "are team-to-win markets (draws, spreads, totals and props excluded).\n\n"
        + selection_note(args),
        [*head, *tables],
    )
    _plot(results, args.out_dir)


if __name__ == "__main__":
    main()
