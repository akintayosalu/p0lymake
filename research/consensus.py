"""Finding 5: does a side held by many tracked wallets win more often than its price says?

For every settled outcome token that stored wallets hold, the edge is whether it won (its
``current_price`` settled at 1 rather than 0) minus the holders' average entry price, by the
number of wallets on the side and, for the side most of a market's wallets hold, by that
share. Each wallet's latest stored position counts once. The entry price is the scorers'
fee-inclusive cost per share (``cost / total_size``), so CLOSED rows (fees already in
``avg_price``) and unredeemed rows (fees apart) are on the same footing. Tokens whose price
is not 0 or 1 yet are skipped and counted.

Both sides of a binary market are rows and markets of one game are correlated, so error
bars are ± 2 cluster-robust standard errors of the edge, clustered by game. The share panel
keeps one side per market (the majority side) so a market's effect is not shown twice: the
minority side is its mirror image. The wallets come from the sports leaderboard
(``selection_note``). Plan: docs/plans/phase2-wallets.md.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from polymake.wallets.history import History
from polymake.wallets.parse import game_of
from polymake.wallets.scorers.common import cost
from research._common import (
    Table,
    base_parser,
    is_moneyline,
    load_history,
    selection_note,
    wallets_store,
    write_tables,
)
from research._stats import clustered_se

NAME = "consensus"
TITLE = "Leaderboard wallets agreeing on a side does not beat its price"
MIN_TOKENS = 30
COUNT_BUCKETS = ("1", "2", "3-4", "5-9", "10-19", "20+")
SHARE_BUCKETS = ("50-60%", "60-80%", "80%+")


@dataclass(frozen=True)
class Side:
    holders: int
    other_holders: int
    avg_price: float
    """Mean of the holders' fee-inclusive entry prices."""
    won: int
    moneyline: bool
    game: str
    """Cluster for standard errors: the game, else the market."""
    majority: bool
    """Most of the market's stored wallets hold this side (ties: outcome 0)."""


def sides(history: History) -> tuple[list[Side], int]:
    """Settled sides, and how many held tokens were skipped as not settled at 0 or 1."""
    holders: dict[str, list[Decimal]] = {}
    meta: dict[str, tuple[str, int, str, str]] = {}
    settled: dict[str, int] = {}
    for by_token in history.positions.values():
        for versions in by_token.values():
            p = versions[-1]
            game = game_of(p.event_slug) or p.condition_id
            meta[p.token_id] = (p.condition_id, p.outcome_index, p.slug, game)
            if p.current_price in (0, 1):
                settled[p.token_id] = int(p.current_price)
            if p.avg_price > 0 and p.total_size > 0:
                holders.setdefault(p.token_id, []).append(cost(p) / p.total_size)
    by_condition: dict[str, dict[int, str]] = {}
    for token, (cid, idx, _, _) in meta.items():
        by_condition.setdefault(cid, {})[idx] = token
    out: list[Side] = []
    for token, prices in holders.items():
        if token not in settled:
            continue
        cid, idx, slug, game = meta[token]
        tokens = by_condition[cid]
        other = tokens.get(1 - idx) if len(tokens) == 2 else None
        n_other = len(holders.get(other, ())) if other is not None else 0
        n = len(prices)
        majority = n > n_other or (n == n_other and idx == 0)
        avg = float(sum(prices, Decimal(0)) / n)
        out.append(Side(n, n_other, avg, settled[token], is_moneyline(slug), game, majority))
    return out, sum(1 for t in holders if t not in settled)


def count_bucket(s: Side) -> str | None:
    n = s.holders
    if n <= 2:
        return str(n)
    if n <= 4:
        return "3-4"
    if n <= 9:
        return "5-9"
    return "10-19" if n <= 19 else "20+"


def share_bucket(s: Side) -> str | None:
    """The majority side of markets where at least 3 stored wallets hold either side."""
    total = s.holders + s.other_holders
    if total < 3 or not s.majority:
        return None
    share = s.holders / total
    if share >= 0.8:
        return "80%+"
    return "60-80%" if share >= 0.6 else "50-60%"


@dataclass(frozen=True)
class Bucket:
    name: str
    n: int
    avg_price: float
    win_rate: float
    edge: float
    se: float
    """Of the edge, clustered by game."""


def buckets(
    rows: Sequence[Side], key: Callable[[Side], str | None], order: Sequence[str]
) -> list[Bucket]:
    groups: dict[str, list[Side]] = {}
    for r in rows:
        k = key(r)
        if k is not None:
            groups.setdefault(k, []).append(r)
    out: list[Bucket] = []
    for name in order:
        g = groups.get(name, [])
        if len(g) < MIN_TOKENS:
            continue
        px = sum(r.avg_price for r in g) / len(g)
        won = sum(r.won for r in g) / len(g)
        se = clustered_se([r.won - r.avg_price for r in g], [r.game for r in g])
        out.append(Bucket(name, len(g), px, won, won - px, se))
    return out


SELECTIONS: tuple[tuple[str, Callable[[Side], bool]], ...] = (
    ("All bet types", lambda s: True),
    ("Moneylines", lambda s: s.moneyline),
)


def _plot(
    by_count: dict[str, list[Bucket]], by_share: dict[str, list[Bucket]], out_dir: Path
) -> None:
    from research._chart import COLORS, new_figure, save, subtitle, zero_line

    fig, axes = new_figure(TITLE, ncols=2)
    panels = (
        (
            axes[0],
            by_count,
            COUNT_BUCKETS,
            "Stored wallets holding the side",
            "By number of wallets",
        ),
        (
            axes[1],
            by_share,
            SHARE_BUCKETS,
            "Share of the market's stored wallets on its majority side",
            "By share on the majority side (markets with 3+ wallets, one side each)",
        ),
    )
    for ax, data, order, xlabel, title in panels:
        for k, (sel, _) in enumerate(SELECTIONS):
            bs = data[sel]
            x = [order.index(b.name) + (k - 0.5) * 0.25 for b in bs]
            y = [b.edge * 100 for b in bs]
            e = [2 * b.se * 100 for b in bs]  # ± 2 SE, clustered by game
            ax.errorbar(x, y, yerr=e, fmt="o", color=COLORS[k], capsize=3, lw=1.5, ms=5, label=sel)
        zero_line(ax)
        ax.set_xticks(range(len(order)), list(order))
        ax.set_xlabel(xlabel)
        ax.set_ylabel("Win rate minus avg entry price (points, ± 2 SE)")
        subtitle(ax, title)
    axes[0].legend(loc="lower right", fontsize=9)
    save(fig, out_dir, NAME)


def main(argv: Sequence[str] | None = None) -> None:
    parser = base_parser(__doc__ or "")
    parser.add_argument("--wallets-store", type=Path, help="the polymake-wallets store")
    args = parser.parse_args(argv)
    history, _ = asyncio.run(load_history(wallets_store(args)))
    rows, unsettled = sides(history)
    by_count: dict[str, list[Bucket]] = {}
    by_share: dict[str, list[Bucket]] = {}
    tables: list[Table] = []
    header = ["group", "tokens", "avg price", "won", "edge (won - price)", "± 2 SE (by game)"]
    for sel, keep in SELECTIONS:
        chosen = [r for r in rows if keep(r)]
        by_count[sel] = buckets(chosen, count_bucket, COUNT_BUCKETS)
        by_share[sel] = buckets(chosen, share_bucket, SHARE_BUCKETS)
        for title, data in (
            ("by number of stored wallets holding the side", by_count[sel]),
            ("majority side, by its share of the market's wallets (3+ wallets)", by_share[sel]),
        ):
            tables.append(
                Table(
                    f"{sel}: {title}",
                    header,
                    [
                        [
                            b.name,
                            f"{b.n:,}",
                            f"{b.avg_price:.3f}",
                            f"{b.win_rate:.1%}",
                            f"{b.edge * 100:+.1f} pts",
                            f"{2 * b.se * 100:.1f} pts",
                        ]
                        for b in data
                    ],
                )
            )
    write_tables(
        args.out_dir,
        NAME,
        TITLE,
        f"{len(rows):,} settled outcome tokens held by wallets in the wallets store; "
        f"{unsettled:,} held tokens skipped because their price was not 0 or 1 yet. Groups "
        f"with fewer than {MIN_TOKENS} tokens are left out. Entry prices are fee-inclusive "
        "for every row (`cost / total_size`). Standard errors are clustered by game: both "
        "sides of a market and a game's other markets are correlated. The share tables keep "
        "only each market's majority side.\n\n" + selection_note(args),
        tables,
    )
    _plot(by_count, by_share, args.out_dir)


if __name__ == "__main__":
    main()
