"""Finding 2: how late do we see a smart wallet's trade?

Reads every ``wallet.trade_seen`` event of the shadow signal watcher (``polymake-signals``)
and measures ``seen_at`` minus the order's latest fill. The watcher looks back 15 minutes
when it starts and catches up after any outage, so those backlog orders are late by
construction. The store records no watcher start or feed status, so restarts are inferred
from activity: a stretch of activity starts at the first event and after any gap of
``--gap`` minutes without events. The steady-state sample keeps only orders traded after
the stretch that saw them began. A quiet market can also open a gap; that only drops a few
orders traded just before it, never adds any.
Plan: docs/plans/phase3-signals.md.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from polymake.events.signal import WalletTradeSeen
from research._common import Table, base_parser, open_store, signals_store, write_tables
from research._stats import quantile

NAME = "signal_delay"
QUANTILES = (0.5, 0.9, 0.99)


@dataclass(frozen=True)
class Seen:
    traded_at: datetime
    seen_at: datetime

    @property
    def delay_s(self) -> float:
        return (self.seen_at - self.traded_at).total_seconds()


def activity_starts(seen: Sequence[Seen], gap: timedelta) -> list[datetime]:
    """The first ``seen_at`` and every ``seen_at`` that follows a silence longer than ``gap``
    (the watcher's likely (re)starts)."""
    times = sorted(s.seen_at for s in seen)
    return [t for i, t in enumerate(times) if i == 0 or t - times[i - 1] > gap]


def steady_state(seen: Sequence[Seen], gap: timedelta) -> list[Seen]:
    """Orders traded after the start of the activity stretch that saw them (no backlog)."""
    starts = activity_starts(seen, gap)
    kept: list[Seen] = []
    for s in seen:
        began = max(t for t in starts if t <= s.seen_at)
        if s.traded_at >= began:
            kept.append(s)
    return kept


async def _read(path: Path) -> list[Seen]:
    store = await open_store(path)
    try:
        return [
            Seen(se.event.payload.at, se.event.payload.seen_at)
            async for se in store.replay(types=[WalletTradeSeen])
            if isinstance(se.event, WalletTradeSeen)
        ]
    finally:
        await store.close()


def _row(label: str, sample: Sequence[Seen]) -> list[str]:
    d = sorted(s.delay_s for s in sample)
    return [label, f"{len(d):,}", *(f"{quantile(d, q):.0f}" for q in QUANTILES), f"{d[-1]:.0f}"]


def _plot(steady: Sequence[Seen], out_dir: Path) -> None:
    from research._chart import COLORS, TEXT, new_figure, save, subtitle

    d = sorted(s.delay_s for s in steady)
    p50, p90 = quantile(d, 0.5), quantile(d, 0.9)
    fig, (ax,) = new_figure(
        f"We see a smart wallet's trade about {p50 / 60:.1f} minutes after it happens"
    )
    ax.hist(d, bins=range(0, int(d[-1]) + 10, 10), color=COLORS[0], edgecolor="white", lw=0.4)
    top = ax.get_ylim()[1]
    for q, v in (("median", p50), ("90th percentile", p90)):
        ax.axvline(v, color=TEXT, lw=1.2, ls="--")
        ax.annotate(f"{q} {v:.0f} s", (v + 6, top * 0.95), color=TEXT, va="top")
    cut = 400
    beyond = sum(1 for x in d if x > cut)
    ax.set_xlim(0, cut)
    ax.set_xlabel("Delay from the wallet's trade to our watcher seeing it (seconds, 10 s bins)")
    ax.set_ylabel("Orders seen")
    subtitle(
        ax,
        f"{len(d):,} smart-wallet orders seen by the shadow watcher, backlog after "
        f"restarts excluded ({beyond} beyond {cut} s not shown)",
    )
    save(fig, out_dir, NAME)


def main(argv: Sequence[str] | None = None) -> None:
    parser = base_parser(__doc__ or "")
    parser.add_argument("--signals-store", type=Path, help="the polymake-signals store")
    parser.add_argument("--gap", type=float, default=10, help="restart gap, minutes")
    args = parser.parse_args(argv)
    seen = asyncio.run(_read(signals_store(args)))
    if not seen:
        raise SystemExit("no wallet.trade_seen events in the signals store")
    gap = timedelta(minutes=args.gap)
    steady = steady_state(seen, gap)
    starts = activity_starts(seen, gap)
    first, last = min(s.seen_at for s in seen), max(s.seen_at for s in seen)
    table = Table(
        "Delay from the trade to seeing it (seconds)",
        ["sample", "orders", "p50", "p90", "p99", "max"],
        [_row("all orders", seen), _row("steady state (backlog excluded)", steady)],
        note=f"Window {first:%Y-%m-%d %H:%M} to {last:%Y-%m-%d %H:%M} UTC, {len(starts)} "
        f"stretches of activity (a new one after {args.gap:g} min without events, taken as a "
        "watcher restart; the store records no start events). The steady state drops orders "
        "traded before their stretch began: the 15-minute startup look-back and the catch-up "
        "after an outage.",
    )
    write_tables(
        args.out_dir,
        NAME,
        "How late we see a smart wallet's trade",
        "The shadow signal watcher polls the public Data API for the smart wallets' trades; "
        "the delay is when it saw an order minus the order's latest fill.",
        [table],
    )
    _plot(steady, args.out_dir)


if __name__ == "__main__":
    main()
