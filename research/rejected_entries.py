"""Finding 3: were the entries the backtest could not fill hidden winners?

Most backtest entries find no recorded book (``no_book``), so the ledger holds only the
filled ones. If the unfilled entries were better bets, the backtest would be biased against
the signals. This replays one following at one delay exactly as ``polymake-backtest`` does
(``replay_following``: same window, smart sets, ticks and flow; read-only stores, simulated
venue) and scores every entry intent at the smart wallet's own price, held to the result,
gross. With ``--end`` the wallets store is read as it stood at that time, so a run ending at
the fetch that ended the committed ledger's window reproduces its entries.
Plan: docs/plans/phase3-signals.md (B2).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from polymake._cli import SystemClock
from polymake.backtest.report import cluster_bootstrap, ledger
from polymake.backtest_cli import load_job, replay_following
from polymake.events.base import EventBase
from polymake.events.market import MarketIndex
from polymake.events.order import OrderFilled, OrderIntent, OrderRejected
from polymake.events.signal import SmartFlowSignal
from research._common import Table, base_parser, load_history, pct, write_tables
from research._stats import clustered_se

NAME = "rejected_entries"
FOLLOWING = "follow1-pnl1-all"
DELAY_S = 170
MIN_PLOT = 10
"""Groups with fewer resolved entries stay in the table but not in the figure."""
STATUS_ORDER = ("filled", "no_book", "no_liquidity", "retention", "other")
STATUS_LABELS = {
    "filled": "Filled",
    "no_book": "No recorded book",
    "no_liquidity": "No liquidity at limit",
    "retention": "Book past retention",
    "other": "Other",
}


@dataclass(frozen=True)
class Entry:
    status: str
    condition_id: str
    wallet_price: Decimal
    payout: Decimal | None
    """1, 0 or 0.5 per share at the result; ``None`` while unresolved."""
    our_price: Decimal | None

    @property
    def return_at_wallet(self) -> Decimal | None:
        return None if self.payout is None else self.payout / self.wallet_price - 1


def entries(events: Sequence[EventBase], markets: MarketIndex) -> list[Entry]:
    """Every entry intent of a run with its fill status and result."""
    signals = {e.event_id: e for e in events if isinstance(e, SmartFlowSignal)}
    intents = {
        e.event_id: e for e in events if isinstance(e, OrderIntent) and e.payload.purpose == "entry"
    }
    status: dict[object, str] = {}
    ours: dict[object, Decimal] = {}
    for e in events:
        if isinstance(e, OrderRejected) and e.payload.intent_id in intents:
            status[e.payload.intent_id] = e.payload.reason
        elif isinstance(e, OrderFilled) and e.payload.intent_id in intents:
            status[e.payload.intent_id] = "filled"
            levels = e.payload.levels
            size = sum((lv.size for lv in levels), Decimal(0))
            notional = sum((lv.size * lv.price for lv in levels), Decimal(0))
            ours[e.payload.intent_id] = notional / size
    out: list[Entry] = []
    for iid, intent in intents.items():
        if intent.causation_id is None or intent.causation_id not in signals:
            continue
        s = signals[intent.causation_id].payload
        result = markets.outcome(s.condition_id)
        if result is None:
            payout = None
        elif result == "half":
            payout = Decimal("0.5")
        else:
            payout = Decimal(1) if result == f"won:{s.token_id}" else Decimal(0)
        st = status.get(iid, "other")
        out.append(
            Entry(
                st if st in STATUS_ORDER else "other",
                s.condition_id,
                s.trade_vwap,
                payout,
                ours.get(iid),
            )
        )
    return out


@dataclass(frozen=True)
class Group:
    status: str
    n: int
    resolved: int
    wallet_price: float
    win_rate: float
    """Share of resolved entries paid 1 (a half payout is not a win)."""
    win_se: float | None
    """Clustered by market; ``None`` below two entries."""
    mean: float
    ci: tuple[float, float]
    our_mean: float | None
    slippage: float | None


def summarise(rows: Sequence[Entry]) -> list[Group]:
    groups: list[Group] = []
    for st in STATUS_ORDER:
        all_rows = [r for r in rows if r.status == st]
        done = [r for r in all_rows if r.payout is not None]
        if not done:
            continue
        rets = [r.return_at_wallet or Decimal(0) for r in done]
        by_market: dict[str, list[Decimal]] = {}
        for r, x in zip(done, rets, strict=True):
            by_market.setdefault(r.condition_id, []).append(x)
        lo, hi = cluster_bootstrap(list(by_market.values()))
        ours: list[tuple[Decimal, Decimal]] = []
        for r in done:
            if r.payout is not None and r.our_price is not None:
                ours.append((r.payout / r.our_price - 1, r.our_price - r.wallet_price))
        our_mean = slip = None
        if ours:
            our_mean = float(sum((x for x, _ in ours), Decimal(0)) / len(ours))
            slip = float(sum((d for _, d in ours), Decimal(0)) / len(ours))
        wins = [1.0 if r.payout == 1 else 0.0 for r in done]
        groups.append(
            Group(
                st,
                len(all_rows),
                len(done),
                float(sum((r.wallet_price for r in done), Decimal(0)) / len(done)),
                sum(wins) / len(wins),
                clustered_se(wins, [r.condition_id for r in done]) if len(done) >= 2 else None,
                float(sum(rets, Decimal(0)) / len(rets)),
                (float(lo), float(hi)),
                our_mean,
                slip,
            )
        )
    return groups


def _utc(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{text!r} needs a UTC offset")
    return at


def _plot(groups: Sequence[Group], out_dir: Path, following: str, delay_s: int) -> None:
    from research._chart import COLORS, SECONDARY, TEXT, new_figure, save, subtitle, zero_line

    fig, (ax,) = new_figure("Entries we could not fill were not hidden winners")
    hidden = any(g.resolved < MIN_PLOT for g in groups)
    groups = [g for g in groups if g.resolved >= MIN_PLOT]
    x = list(range(len(groups)))
    y = [g.mean * 100 for g in groups]
    err = [[(g.mean - g.ci[0]) * 100 for g in groups], [(g.ci[1] - g.mean) * 100 for g in groups]]
    ax.bar(x, y, width=0.45, color=COLORS[0])
    ax.errorbar(x, y, yerr=err, fmt="none", ecolor=SECONDARY, capsize=4, lw=1.2)
    for xi, g in zip(x, groups, strict=True):
        ax.annotate(
            f"{g.mean * 100:+.1f}%",
            (xi + 0.26, g.mean * 100),
            va="center",
            color=TEXT,
            fontweight="bold",
        )
    zero_line(ax)
    ax.set_xticks(x, [f"{STATUS_LABELS[g.status]}\n{g.resolved} resolved entries" for g in groups])
    ax.set_xlim(-0.6, len(groups) - 0.4)
    ax.set_xlabel("What happened to our entry order in the backtest")
    ax.set_ylabel("Return to the result at the wallet's price, gross (%)")
    subtitle(
        ax,
        f"{following}, {delay_s} s delay; bars: 95% bootstrap interval clustered by market"
        + (f"; groups under {MIN_PLOT} resolved entries in the table only" if hidden else ""),
    )
    save(fig, out_dir, NAME)


def _ledger_fills(path: Path | None, following: str, delay_s: int) -> int | None:
    if path is None or not path.is_file():
        return None
    with path.open(newline="", encoding="utf-8") as fh:
        rows = csv.DictReader(fh)
        return sum(1 for r in rows if r["following"] == following and r["delay_s"] == str(delay_s))


async def _run(args: argparse.Namespace) -> tuple[list[Entry], int, int | None, str] | None:
    job = load_job(args.config_dir / "backtest-local.toml")
    window = {k: v for k, v in (("start", args.start), ("end", args.end)) if v is not None}
    job = replace(job, cfg=job.cfg.model_copy(update=window))
    rec_path = job.cfg.recording_store_path
    if not rec_path.is_file():
        print(
            f"skipped: recording store {rec_path} not found (drive not mounted?)", file=sys.stderr
        )
        return None
    history, last_fetch = await load_history(job.wallets.store_path, until=args.end)
    run = await replay_following(
        job,
        args.following,
        args.delay,
        history=history,
        last_fetch=last_fetch,
        clock=SystemClock(),
    )
    if run is None:
        raise SystemExit("empty window")
    fills = len(ledger(run.result, run.markets))
    span = f"{run.start:%Y-%m-%d %H:%M} to {run.end:%Y-%m-%d %H:%M} UTC"
    in_ledger = _ledger_fills(job.cfg.csv, args.following, args.delay)
    return entries(run.result.events, run.markets), fills, in_ledger, span


def main(argv: Sequence[str] | None = None) -> None:
    parser = base_parser(__doc__ or "")
    parser.add_argument("--following", default=FOLLOWING)
    parser.add_argument("--delay", type=int, default=DELAY_S, help="signal delay, seconds")
    parser.add_argument("--start", type=_utc, help="window start (ISO, with offset)")
    parser.add_argument(
        "--end",
        type=_utc,
        help="window end, exclusive (ISO, with offset); the wallets store is read as of then",
    )
    args = parser.parse_args(argv)
    got = asyncio.run(_run(args))
    if got is None:
        return
    rows, fills, in_ledger, window = got
    groups = summarise(rows)
    if not groups:
        raise SystemExit("no resolved entries in the window")
    table = Table(
        f"{args.following}, {args.delay} s delay: every entry intent, by fill status",
        [
            "status",
            "entries",
            "resolved",
            "wallet's avg price",
            "won",
            "± 2 SE",
            "return at wallet's price",
            "95% CI",
            "return at our fill",
            "our price - wallet's",
        ],
        [
            [
                STATUS_LABELS[g.status],
                str(g.n),
                str(g.resolved),
                f"{g.wallet_price:.3f}",
                f"{g.win_rate:.1%}",
                "-" if g.win_se is None else f"{2 * g.win_se:.1%}",
                pct(g.mean),
                f"[{pct(g.ci[0])}, {pct(g.ci[1])}]",
                pct(g.our_mean),
                "-" if g.slippage is None else f"{g.slippage * 100:+.1f}¢",
            ]
            for g in groups
        ],
        note=f"Window {window}; {fills} entry fills in this replay"
        + ("" if in_ledger is None else f", {in_ledger} in the backtest ledger")
        + ". Returns are gross, per entry, held to the "
        "result; the interval is a 95% bootstrap clustered by market. `won` counts only full "
        "payouts; its standard error is clustered by market.",
    )
    write_tables(
        args.out_dir,
        NAME,
        "Entries we could not fill were not hidden winners",
        "Each entry the backtest tried, scored at the smart wallet's own price so filled and "
        "unfilled entries are compared on equal terms. If the unfilled ones had won more, the "
        "backtest (which can only score filled entries) would understate the signals.",
        [table],
    )
    _plot(groups, args.out_dir, args.following, args.delay)


if __name__ == "__main__":
    main()
