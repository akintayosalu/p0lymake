"""Finding 7: case study of the top wallet by robust profit; where does its edge come from?

The wallet is the one ``sports_pnl@2`` ranks first (robust PnL: total minus its single
best market, over the scorer's look-back) on the history cut at the last wallets fetch, so
its profit is selected by construction: this describes how it made money, not whether it
will. Its settled moneyline positions (latest stored version, fee-inclusive cost, net PnL),
all of them, not only those in the look-back, are grouped by stake. The address is shown
only in short form. Plan: docs/plans/phase2-wallets.md (N1).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from polymake.wallets.history import History, cut
from polymake.wallets.scorers.common import cost, net_pnl
from polymake.wallets.scorers.sports_pnl import LOOKBACK, SportsPnlV2
from research._common import (
    Table,
    base_parser,
    bet_date,
    is_moneyline,
    load_history,
    pct,
    short_wallet,
    wallets_store,
    write_tables,
)

NAME = "top_wallet"
BIG = Decimal(10_000)
STAKES: tuple[tuple[str, Decimal, Decimal | None], ...] = (
    ("<$1k", Decimal(0), Decimal(1_000)),
    ("$1k-10k", Decimal(1_000), Decimal(10_000)),
    ("$10k-100k", Decimal(10_000), Decimal(100_000)),
    ("$100k+", Decimal(100_000), None),
)


@dataclass(frozen=True)
class Position:
    cost: Decimal
    pnl: Decimal
    at: datetime


@dataclass(frozen=True)
class Group:
    name: str
    n: int
    win_rate: float
    per_bet: float
    """Equal-weighted mean return."""
    per_dollar: float
    staked: Decimal
    pnl: Decimal


def group(name: str, ps: Sequence[Position]) -> Group:
    staked = sum((p.cost for p in ps), Decimal(0))
    pnl = sum((p.pnl for p in ps), Decimal(0))
    return Group(
        name,
        len(ps),
        sum(1 for p in ps if p.pnl > 0) / len(ps),
        sum(float(p.pnl / p.cost) for p in ps) / len(ps),
        float(pnl / staked),
        staked,
        pnl,
    )


def by_stake(ps: Sequence[Position]) -> list[Group]:
    out: list[Group] = []
    for name, lo, hi in STAKES:
        g = [p for p in ps if p.cost >= lo and (hi is None or p.cost < hi)]
        if g:
            out.append(group(name, g))
    return [*out, group("all", ps)]


def top_wallet(history: History, as_of: datetime, rank: int) -> tuple[str, Decimal, int, int]:
    """``(wallet, robust PnL, markets, wallets selected)`` of the ``rank``-th wallet by
    ``sports_pnl@2``."""
    scores = SportsPnlV2().score(cut(history, as_of), as_of=as_of)
    if len(scores) < rank:
        raise SystemExit(f"only {len(scores)} wallets selected at {as_of}")
    s = scores[rank - 1]
    return s.wallet, s.score, s.n_markets, len(scores)


def headline(positions: Sequence[Position]) -> str:
    big = [p for p in positions if p.cost >= BIG]
    pnl = sum((p.pnl for p in positions), Decimal(0))
    big_pnl = sum((p.pnl for p in big), Decimal(0))
    if not big or pnl <= 0:
        return "The top wallet's profit by bet size"
    share = big_pnl / pnl
    per_dollar = big_pnl / sum((p.cost for p in big), Decimal(0))
    lead = "Almost all" if share >= Decimal("0.9") else f"{share:.0%}"
    return (
        f"{lead} of the top wallet's profit is in $10k+ bets, at about "
        f"{per_dollar * 100:.1f}% per dollar"
    )


def _money(x: Decimal) -> str:
    return f"${x:,.0f}" if x >= 0 else f"-${-x:,.0f}"


def _plot(groups: Sequence[Group], title: str, label: str, out_dir: Path) -> None:
    from research._chart import COLORS, TEXT, new_figure, save, subtitle, zero_line

    fig, (ax,) = new_figure(title)
    gs = [g for g in groups if g.name != "all"]
    width = 0.36
    for k, (series, values) in enumerate(
        (
            ("Return per $ staked", [g.per_dollar for g in gs]),
            ("Mean return per bet", [g.per_bet for g in gs]),
        )
    ):
        x = [i + (k - 0.5) * width for i in range(len(gs))]
        y = [v * 100 for v in values]
        ax.bar(x, y, width=width * 0.9, color=COLORS[k], label=series)
        for xi, yi in zip(x, y, strict=True):
            ax.annotate(
                f"{yi:+.1f}%",
                (xi, yi),
                xytext=(0, 3 if yi >= 0 else -3),
                textcoords="offset points",
                ha="center",
                va="bottom" if yi >= 0 else "top",
                fontsize=9,
                color=TEXT,
            )
    zero_line(ax)
    ax.set_xticks(range(len(gs)), [f"{g.name}\n{g.n} bets, {_money(g.staked)} staked" for g in gs])
    ax.set_xlabel("Stake per position")
    ax.set_ylabel("Return on settled moneyline positions (%)")
    ax.legend(loc="lower right", fontsize=9)
    total = groups[-1]
    subtitle(
        ax,
        f"{label}: {total.n} settled moneyline positions, {_money(total.pnl)} net PnL on "
        f"{_money(total.staked)} staked",
    )
    save(fig, out_dir, NAME)


def main(argv: Sequence[str] | None = None) -> None:
    parser = base_parser(__doc__ or "")
    parser.add_argument("--wallets-store", type=Path, help="the polymake-wallets store")
    parser.add_argument("--rank", type=int, default=1, help="rank by robust PnL (default 1)")
    args = parser.parse_args(argv)
    history, last_fetch = asyncio.run(load_history(wallets_store(args)))
    as_of = last_fetch or datetime.now(UTC)
    wallet, robust, n_markets, selected = top_wallet(history, as_of, args.rank)
    positions = [
        Position(cost(p), net_pnl(p), bet_date(p))
        for versions in history.positions[wallet].values()
        if is_moneyline((p := versions[-1]).slug) and cost(p) > 0
    ]
    if not positions:
        raise SystemExit("the wallet has no settled moneyline positions")
    groups = by_stake(positions)
    label = short_wallet(wallet)
    title = headline(positions)
    in_window = sum(1 for p in positions if p.at >= as_of - LOOKBACK)
    first = min(p.at for p in positions)
    last = max(p.at for p in positions)
    table = Table(
        f"{label}: moneyline positions by stake",
        ["stake", "positions", "won", "mean return per bet", "return per $", "staked", "net PnL"],
        [
            [
                g.name,
                str(g.n),
                f"{g.win_rate:.0%}",
                pct(g.per_bet),
                pct(g.per_dollar),
                _money(g.staked),
                _money(g.pnl),
            ]
            for g in groups
        ],
        note=f"All stored settled moneyline positions, placed from {first:%Y-%m-%d} to "
        f"{last:%Y-%m-%d}; {in_window} of them in the ranking's {LOOKBACK.days}-day look-back. "
        "`won`: share with positive net PnL.",
    )
    write_tables(
        args.out_dir,
        NAME,
        title,
        f"{label} is ranked {args.rank} of the {selected} wallets `sports_pnl@2` selects "
        f"(robust PnL {_money(robust)} over {n_markets} markets in the {LOOKBACK.days} days "
        f"to {as_of:%Y-%m-%d}). It was chosen for its profit, so that profit is selected by "
        "construction; the table shows where it came from, not that it will continue. The "
        "candidates come from the sports leaderboard.",
        [table],
    )
    _plot(groups, title, label, args.out_dir)


if __name__ == "__main__":
    main()
