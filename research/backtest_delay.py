"""Finding 1: does copying smart wallets pay after US fees, and does the signal delay matter?

Reads the ledger CSV that ``polymake-backtest`` writes (one row per entry fill) and, for one
following, gives the mean return per position under each fee model for the kickoff exit and
for holding to the result, by delay, with the backtest's own 95% market-clustered bootstrap
of the US mean. Rows an exit cannot price are left out of that exit and counted, as in the
backtest report: the kickoff exit needs a recorded bid book 2 minutes before kickoff (most
misses are ``no_book``), holding needs a known result. Plan: docs/plans/phase4-paper.md (B1).
"""

from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from polymake.backtest.report import FEE_MODELS, cluster_bootstrap
from research._common import Table, base_parser, ledger_csv, pct, write_tables

NAME = "backtest_delay"
FOLLOWING = "follow1-pnl1-all"
EXITS = ("kickoff", "resolution")
EXIT_LABELS = {"kickoff": "Sell 2 min before kickoff", "resolution": "Hold to the result"}


@dataclass(frozen=True)
class Cell:
    delay_s: int
    exit: str
    n_positions: int
    n_markets: int
    mean: Mapping[str, float]
    """Mean return per position by fee model."""
    ci_us: tuple[float, float]
    excluded: Mapping[str, int]
    """Entry fills this exit cannot price, by reason."""


def summarise(records: Iterable[Mapping[str, str]], following: str) -> list[Cell]:
    """One cell per delay and exit for ``following``; returns come from the ledger columns."""
    groups: dict[tuple[int, str], list[Mapping[str, str]]] = {}
    excluded: dict[tuple[int, str], Counter[str]] = {}
    for r in records:
        if r["following"] != following:
            continue
        for exit in EXITS:
            key = (int(r["delay_s"]), exit)
            if r[f"{exit}_us"]:
                groups.setdefault(key, []).append(r)
            else:
                why = f"exit {r['exit_status']}" if exit == "kickoff" else "unresolved"
                excluded.setdefault(key, Counter())[why] += 1
    cells: list[Cell] = []
    for (delay_s, exit), rows in sorted(groups.items()):
        by_market: dict[str, list[Decimal]] = {}
        for r in rows:
            by_market.setdefault(r["condition_id"], []).append(Decimal(r[f"{exit}_us"]))
        lo, hi = cluster_bootstrap(list(by_market.values()))
        mean = {
            m: float(sum(Decimal(r[f"{exit}_{m}"]) for r in rows) / len(rows)) for m in FEE_MODELS
        }
        cells.append(
            Cell(
                delay_s,
                exit,
                len(rows),
                len(by_market),
                mean,
                (float(lo), float(hi)),
                dict(sorted(excluded.get((delay_s, exit), Counter()).items())),
            )
        )
    return cells


def headline(cells: Sequence[Cell]) -> str:
    """The finding, worded by whether each exit's intervals exclude zero."""
    kick = [c for c in cells if c.exit == "kickoff"]
    hold = [c for c in cells if c.exit == "resolution"]
    worst = max(c.ci_us[1] for c in kick)
    loss = -sum(c.mean["us"] for c in kick) / len(kick)
    first = (
        f"Selling before kickoff loses about {loss * 100:.1f}% after US fees at every delay"
        if worst < 0
        else "Selling before kickoff is not reliably profitable after US fees"
    )
    if all(c.ci_us[0] < 0 < c.ci_us[1] for c in hold):
        return f"{first}; holding to the result is negative but not significant"
    return f"{first}; holding to the result: see the table"


def _span(cells: Sequence[Cell], exit: str) -> str:
    ns = sorted(c.n_positions for c in cells if c.exit == exit)
    return str(ns[0]) if ns[0] == ns[-1] else f"{ns[0]}-{ns[-1]}"


def _left_out(cells: Sequence[Cell], exit: str) -> str:
    ns = sorted(sum(c.excluded.values()) for c in cells if c.exit == exit)
    return str(ns[0]) if ns[0] == ns[-1] else f"{ns[0]}-{ns[-1]}"


def _plot(cells: Sequence[Cell], out_dir: Path, following: str) -> None:
    from research._chart import COLORS, new_figure, save, subtitle, zero_line

    fig, (ax,) = new_figure(headline(cells))
    delays = sorted({c.delay_s for c in cells})
    xs = {d: i for i, d in enumerate(delays)}
    last = {c.exit: c.mean["us"] for c in cells if c.delay_s == delays[-1]}
    top = max(last, key=lambda e: last[e])
    for k, exit in enumerate(EXITS):
        series = [c for c in cells if c.exit == exit]
        offset = (k - 0.5) * 0.12
        x = [xs[c.delay_s] + offset for c in series]
        y = [c.mean["us"] * 100 for c in series]
        err = [
            [(c.mean["us"] - c.ci_us[0]) * 100 for c in series],
            [(c.ci_us[1] - c.mean["us"]) * 100 for c in series],
        ]
        ax.errorbar(x, y, yerr=err, color=COLORS[k], marker="o", markersize=5, capsize=3, lw=2)
        ax.annotate(
            f"{EXIT_LABELS[exit]}\n{y[-1]:+.1f}%",
            (len(delays) - 1 + 0.25, y[-1]),
            va="bottom" if exit == top else "top",
            color=COLORS[k],
            fontweight="bold",
        )
    zero_line(ax)
    ax.set_xticks(range(len(delays)), [f"{d} s" + (" (oracle)" if d == 0 else "") for d in delays])
    ax.set_xlim(-0.4, len(delays) + 0.4)
    ax.set_xlabel("Delay between the wallet's trade and our order (seconds)")
    ax.set_ylabel("Mean return per position after US fees (%)")
    subtitle(
        ax,
        f"Backtest of {following}. Positions per delay: kickoff exit {_span(cells, 'kickoff')} "
        f"({_left_out(cells, 'kickoff')} with no exit book left out), hold "
        f"{_span(cells, 'resolution')}. Bars: 95% bootstrap interval clustered by market",
    )
    save(fig, out_dir, NAME)


def main(argv: Sequence[str] | None = None) -> None:
    parser = base_parser(__doc__ or "")
    parser.add_argument("--ledger", type=Path, help="backtest ledger CSV")
    parser.add_argument("--following", default=FOLLOWING)
    args = parser.parse_args(argv)
    with ledger_csv(args).open(newline="", encoding="utf-8") as fh:
        cells = summarise(csv.DictReader(fh), args.following)
    if not cells:
        raise SystemExit(f"no ledger rows for {args.following}")
    rows = [
        [
            f"{c.delay_s} s",
            EXIT_LABELS[c.exit],
            str(c.n_positions),
            str(c.n_markets),
            *(pct(c.mean[m]) for m in FEE_MODELS),
            f"[{pct(c.ci_us[0])}, {pct(c.ci_us[1])}]",
            ", ".join(f"{k} {v}" for k, v in c.excluded.items()) or "-",
        ]
        for c in sorted(cells, key=lambda c: (EXITS.index(c.exit), c.delay_s))
    ]
    table = Table(
        f"{args.following}: mean return per position",
        ["delay", "exit", "positions", "markets", *FEE_MODELS, "95% CI (us)", "left out"],
        rows,
        note="Fee models: gross (none), intl (theta 0.05), us (theta 0.0695), us_rebate "
        "(theta 0.02085), each `theta * size * p * (1 - p)` per fill. Delay 0 is an oracle. "
        "`left out`: entry fills the exit cannot price (the kickoff exit needs a recorded bid "
        "book 2 minutes before kickoff; holding needs a known result), so the two exits "
        "average different sets of positions.",
    )
    write_tables(
        args.out_dir,
        NAME,
        headline(cells),
        "Smart wallets' pre-kickoff moneyline buys replayed through the paper flow over "
        "recorded order books, entering $100 per signal at each delay. Candidates come from "
        "today's leaderboard, so these results are optimistic.",
        [table],
    )
    _plot(cells, args.out_dir, args.following)


if __name__ == "__main__":
    main()
