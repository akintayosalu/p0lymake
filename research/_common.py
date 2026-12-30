"""Shared loading and output for the research scripts (see research/README.md).

Every store is opened read-only and nothing is written to it. Paths come from the
operator's untracked ``config/*-local.toml`` files through the commands' own loaders, so
run from the checkout that holds them (as with the other commands); each path also has a
flag. Wallet addresses never reach an output in full: ``short_wallet`` is the only form.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from polymake._cli import SystemClock
from polymake.backtest_cli import load_job
from polymake.events.base import EventBase
from polymake.events.wallet import (
    ClosesResolved,
    WalletPosition,
    WalletPositionsFetched,
    WalletTradesFetched,
)
from polymake.signals_cli import load_config as load_signals_config
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.history import History, fold
from polymake.wallets_cli import load_config as load_wallets_config

__all__ = [
    "DEFAULT_CACHE_DIR",
    "FIGURES_DIR",
    "Table",
    "base_parser",
    "bet_date",
    "is_moneyline",
    "ledger_csv",
    "load_history",
    "open_store",
    "pct",
    "recording_store",
    "selection_note",
    "short_wallet",
    "signals_store",
    "slug_kind",
    "wallets_store",
    "write_tables",
]

REPO_ROOT = Path(__file__).resolve().parents[1]
FIGURES_DIR = REPO_ROOT / "docs" / "figures"
DEFAULT_CACHE_DIR = Path("~/polymake-data/research-cache").expanduser()

_SLUG_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_GAME = re.compile(r"^[a-z0-9]+-[a-z0-9]+-[a-z0-9]+-\d{4}-\d{2}-\d{2}")
_MONEYLINE = re.compile(
    r"^[a-z0-9]+-(?P<a>[a-z0-9]+)-(?P<b>[a-z0-9]+)-\d{4}-\d{2}-\d{2}(?:-(?P<side>[a-z0-9]+))?$"
)


def base_parser(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=Path("config"),
        help="folder with the *-local.toml configs (default: ./config)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=FIGURES_DIR,
        help=f"where the PNG and the Markdown table go (default: {FIGURES_DIR})",
    )
    return parser


def _given(args: argparse.Namespace, name: str) -> Path | None:
    value: object = getattr(args, name, None)
    return value.expanduser() if isinstance(value, Path) else None


def wallets_store(args: argparse.Namespace) -> Path:
    """``--wallets-store``, else ``store_path`` of ``wallets-local.toml``."""
    given = _given(args, "wallets_store")
    if given is not None:
        return given
    config_dir: Path = args.config_dir
    return load_wallets_config(config_dir / "wallets-local.toml").store_path


def recording_store(args: argparse.Namespace) -> Path:
    """``--recording-store``, else ``recording_store_path`` of ``backtest-local.toml``."""
    given = _given(args, "recording_store")
    if given is not None:
        return given
    config_dir: Path = args.config_dir
    return load_job(config_dir / "backtest-local.toml").cfg.recording_store_path


def ledger_csv(args: argparse.Namespace) -> Path:
    """``--ledger``, else ``csv`` of ``backtest-local.toml``."""
    given = _given(args, "ledger")
    if given is not None:
        return given
    config_dir: Path = args.config_dir
    path = load_job(config_dir / "backtest-local.toml").cfg.csv
    if path is None:
        raise SystemExit("backtest-local.toml has no csv; pass --ledger")
    return path


def signals_store(args: argparse.Namespace) -> Path:
    """``--signals-store``, else ``store_path`` of ``signals-local.toml``."""
    given = _given(args, "signals_store")
    if given is not None:
        return given
    config_dir: Path = args.config_dir
    return load_signals_config(config_dir / "signals-local.toml").store_path


async def open_store(path: Path) -> SqliteEventStore:
    return await SqliteEventStore.open_read_only(path, clock=SystemClock())


async def load_history(
    path: Path, until: datetime | None = None, *, known_by: datetime | None = None
) -> tuple[History, datetime | None]:
    """The folded wallets history and the time of the last trades fetch; with ``until``,
    only what the store held at that time (events stored at or before it). ``known_by`` keeps
    later fetches, but only of wallets first fetched by then: a wallet found later may have
    been found for what it did since."""
    store = await open_store(path)
    end = None if until is None else until + timedelta(microseconds=1)
    try:
        types = [WalletPositionsFetched, WalletTradesFetched, ClosesResolved]
        events: list[EventBase] = [se.event async for se in store.replay(types=types, end=end)]
    finally:
        await store.close()
    if known_by is not None:
        known: set[str] = set()
        kept: list[EventBase] = []
        for e in events:  # by ts, so a wallet known by then is met before its later fetches
            if isinstance(e, WalletPositionsFetched | WalletTradesFetched):
                if e.ts <= known_by:
                    known.add(e.payload.wallet)
                elif e.payload.wallet not in known:
                    continue
            kept.append(e)
        events = kept
    fetches = [e.ts for e in events if isinstance(e, WalletTradesFetched)]
    return fold(events), max(fetches, default=None)


def bet_date(p: WalletPosition) -> datetime:
    """When the bet was placed: ``first_entry_at``, else the game date in the slug, else
    ``end_date``. Never ``last_event_at``: that is the redeem time of a redeemed winner but
    the last trade of an unredeemed loser, so it would move winners later."""
    if p.first_entry_at is not None:
        return p.first_entry_at
    m = _SLUG_DATE.search(p.event_slug) or _SLUG_DATE.search(p.slug)
    if m is not None:
        return datetime.fromisoformat(m.group(0)).replace(tzinfo=UTC)
    if p.end_date is not None:
        return datetime.combine(p.end_date, time(), UTC)
    return p.last_event_at


def is_moneyline(slug: str) -> bool:
    """A team-to-win market: ``<league>-<a>-<b>-<date>``, or with a ``-<a>``/``-<b>`` suffix
    (soccer). Draws, spreads, totals and props have other shapes."""
    return slug_kind(slug) == "moneyline"


def slug_kind(slug: str) -> str:
    """``moneyline``, ``other type`` (a game slug with another suffix) or ``unrecognised``
    (no ``<league>-<a>-<b>-<date>`` game prefix; an old or unknown slug format)."""
    m = _MONEYLINE.match(slug)
    if m is not None:
        side = m.group("side")
        if side is None or side in (m.group("a"), m.group("b")):
            return "moneyline"
        return "other type"
    return "other type" if _GAME.match(slug) else "unrecognised"


def selection_note(args: argparse.Namespace) -> str:
    """How the stored wallets were chosen, and why that biases comparisons across periods."""
    seed = "the Polymarket sports leaderboard"
    config_dir: Path = args.config_dir
    path = config_dir / "wallets-local.toml"
    if path.is_file():
        cfg = load_wallets_config(path)
        seed = (
            f"the top {cfg.seed_top_n} of the Polymarket sports leaderboard by "
            f"{' and by '.join(cfg.seed_periods)} PnL"
        )
    return (
        f"Selection: the wallets come from {seed}, so they were chosen on profits made in "
        "the same periods compared here, and on still trading recently. Selecting on the "
        "outcome can create or hide correlations (Berkson's bias): read these results as "
        "about leaderboard wallets, not all bettors."
    )


def short_wallet(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}"


def pct(x: float | None, digits: int = 1) -> str:
    return "-" if x is None else f"{x * 100:+.{digits}f}%"


@dataclass(frozen=True)
class Table:
    heading: str
    header: Sequence[str]
    rows: Sequence[Sequence[str]]
    note: str = ""


def write_tables(out_dir: Path, name: str, title: str, intro: str, tables: Sequence[Table]) -> Path:
    """Write ``<out_dir>/<name>.md``: a title, an intro paragraph, then each table."""
    lines = [f"# {title}", "", intro.strip(), "", f"![{title}]({name}.png)", ""]
    for t in tables:
        lines += [f"## {t.heading}", ""]
        if t.note:
            lines += [t.note.strip(), ""]
        lines.append("| " + " | ".join(t.header) + " |")
        lines.append(
            "|" + "|".join("---" if i == 0 else "---:" for i in range(len(t.header))) + "|"
        )
        lines += ["| " + " | ".join(row) + " |" for row in t.rows]
        lines.append("")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
