"""The explorer's memory and route timings, for re-measuring each deploy of the memory plan.

Loads ``App`` as ``polymake-explorer`` does, with live prices off (no network), and prints
one JSON line per checkpoint: ``loaded``, then with ``--routes`` one ``route`` line per golden
request shape (about the first wallet listed; the golden pages of wallets B to E are not
repeated), then with ``--refresh`` one ``refreshed`` line. ``maxrss_mb`` is the lifetime peak;
``refresh_peak_mb`` is the refresh's own (Linux only). Standalone: it imports only
``polymake`` and the stdlib, so a copy runs anywhere with the app's venv
(``.venv/bin/python -I explorer_rss.py ...``). It drives the public ``App`` API; the only
private touch is ``_mark_wallets_stale``. Plan: docs/plans/explorer-memory.md (G2).
"""

from __future__ import annotations

import argparse
import gc
import json
import logging
import os
import resource
import subprocess
import sys
import time
import weakref
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from polymake._cli import ConfigError, SystemClock
from polymake.contracts.clock import Clock
from polymake.explorer_cli import App, BadRequest
from polymake.paper_config import load_config as load_paper_config
from polymake.wallets_cli import load_config as load_wallets_config

MB = 1024 * 1024
UNKNOWN_WALLET = "0x" + "f" * 40
NO_TRADES = {"start": "2000-01-01", "end": "2000-01-07"}
Route = tuple[str, str, dict[str, str]]


_PROC = Path("/proc/self")


def _proc_mb(field: str) -> float:
    """A ``/proc/self/status`` size (Linux), in MB."""
    lines = (_PROC / "status").read_text().splitlines()
    return round(int(next(x for x in lines if x.startswith(f"{field}:")).split()[1]) / 1024, 1)


def rss_mb() -> float:
    if (_PROC / "status").is_file():
        return _proc_mb("VmRSS")
    ps = ["ps", "-o", "rss=", "-p", str(os.getpid())]
    return round(int(subprocess.run(ps, capture_output=True, text=True).stdout) / 1024, 1)


def maxrss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS, KiB on Linux
    return round(peak / (MB if sys.platform == "darwin" else 1024), 1)


def reset_peak() -> bool:
    """Reset the kernel's peak RSS (``VmHWM``) to the current RSS; ``False`` where it can't."""
    try:
        (_PROC / "clear_refs").write_text("5")
    except OSError:
        return False
    return True


def _memory() -> dict[str, float]:
    gc.collect()
    return {"rss_mb": rss_mb(), "maxrss_mb": maxrss_mb()}


def _emit(checkpoint: str, **fields: object) -> None:
    print(json.dumps({"checkpoint": checkpoint, **fields}), flush=True)


def status(app: App, path: str, q: dict[str, str]) -> int:
    try:
        app.handle(path, q)
    except BadRequest:
        return 400
    except KeyError:
        return 404
    except Exception:
        logging.exception("%s %s failed", path, q)
        return 500
    return 200


def _body(app: App, path: str, q: dict[str, str] | None = None) -> Any:
    try:
        return app.handle(path, q or {})
    except Exception:
        return None


def _first(rows: Any, key: str) -> str | None:
    found = cast(list[dict[str, Any]], rows or [])
    return str(found[0][key]) if found else None


def routes(app: App) -> list[Route]:
    """The golden routes, about the first wallet, market, strategy and portfolio listed."""
    meta: dict[str, Any] = _body(app, "/api/meta") or {}
    scorer: str = (meta.get("scorers") or [""])[0]
    sets: list[dict[str, Any]] = meta.get("sets", {}).get(scorer) or [{"id": "none"}]
    older: str = sets[min(1, len(sets) - 1)]["id"]
    wallet = _first(_body(app, "/api/wallets"), "wallet") or UNKNOWN_WALLET
    # markets are picked from the newest week of trades (the default week may have none)
    to: str | None = meta.get("trades_to")
    week = {"start": str(date.fromisoformat(to) - timedelta(days=7)), "end": to} if to else {}
    markets: list[Any] = _body(app, "/api/markets", week) or []
    recorded = _first(_body(app, "/api/markets", {**week, "recorded_only": "1"}), "condition_id")
    unrecorded = next((m["condition_id"] for m in markets if not m["recorded"]), None)
    word = (str(markets[0]["title"]).lower().split() or [""])[0] if markets else ""
    strategy = _first((_body(app, "/api/strategies") or {}).get("strategies"), "name") or "none"
    portfolio = _first((_body(app, "/api/paper") or {}).get("portfolios"), "name") or "none"
    s, cid = f"/api/strategy/{quote(strategy, safe='')}", recorded or "none"
    return [
        ("health", "/api/health", {}),
        ("meta", "/api/meta", {}),
        ("wallets", "/api/wallets", {}),
        ("wallets_all", "/api/wallets", {"scope": "all"}),
        ("wallets_older_set", "/api/wallets", {"set": older}),
        ("wallets_rank2", "/api/wallets", {"rank_from": "2", "rank_to": "2"}),
        ("wallets_none", "/api/wallets", NO_TRADES),
        ("wallet", "/api/wallet", {"wallet": wallet}),
        ("wallet_strategy", "/api/wallet", {"wallet": wallet, "strategy": strategy}),
        ("markets", "/api/markets", {}),
        ("markets_all", "/api/markets", {"scope": "all"}),
        ("markets_league", "/api/markets", {"league": (meta.get("leagues") or [""])[0]}),
        ("markets_q", "/api/markets", {"q": word}),
        ("markets_recorded", "/api/markets", {"recorded_only": "1"}),
        ("market_recorded", "/api/market", {"cid": cid}),
        ("market_unrecorded", "/api/market", {"cid": unrecorded or "none"}),
        ("market_strategy", "/api/market", {"cid": cid, "strategy": strategy}),
        ("strategies", "/api/strategies", {}),
        ("strategy", s, {}),
        ("strategy_wallets", f"{s}/wallets", {}),
        ("signals", f"{s}/signals", {}),
        ("signals_orders_all", f"{s}/signals", {"orders": "all"}),
        ("signals_markets_all", f"{s}/signals", {"markets": "all"}),
        ("signals_wallet", f"{s}/signals", {"wallet": wallet}),
        ("paper", "/api/paper", {}),
        ("paper_portfolio", f"/api/paper/{quote(portfolio, safe='')}", {}),
        ("bad_wallet", "/api/wallet", {"wallet": UNKNOWN_WALLET}),
        ("bad_set", "/api/wallets", {"set": "not-a-stored-set"}),
    ]


def _wallets_seq(app: App) -> int:
    return int(cast(dict[str, Any], app.handle("/api/health", {}))["wallets_seq"])


def _mark_wallets_stale(app: App) -> None:
    """PRIVATE: the loaded wallets seq set to -1, so the next store checks rebuild the data.

    The only use of ``App`` internals here; update it if ``_Loaded.seen`` changes.
    """
    data = app.data
    stale = replace(data, seen=replace(data.seen, wallets_seq=-1))
    app._data = stale  # pyright: ignore[reportPrivateUsage]


def _explorer(app: App) -> Any:
    return getattr(app.data, "explorer", None)


def refresh(app: App) -> int:
    """Store checks until the wallets data is rebuilt (at most 3); how many it took.

    Rebuilt: the loaded seq is back and, while ``App`` has one, the ``explorer`` is new (held
    weakly, so the old one is not kept alive here).
    """
    loaded = _wallets_seq(app)
    try:
        was = weakref.ref(_explorer(app))
    except TypeError:  # no explorer, or not weakly referable: the seq alone
        was = None
    _mark_wallets_stale(app)
    for checks in range(1, 4):
        if not app.refresh_stores():
            raise RuntimeError("the store check failed (see the log)")
        if _wallets_seq(app) == loaded and (was is None or _explorer(app) is not was()):
            return checks
    raise RuntimeError("the wallets data was not rebuilt in 3 store checks")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--wallets-config", type=Path, required=True, metavar="PATH")
    parser.add_argument("--paper-config", type=Path, metavar="PATH")
    parser.add_argument("--public", action="store_true", help="load as --public serves")
    parser.add_argument("--routes", action="store_true", help="time each golden request shape once")
    parser.add_argument("--refresh", action="store_true", help="rebuild the wallets data once")
    return parser


def main(argv: Sequence[str] | None = None, clock: Clock | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        cfg = load_wallets_config(args.wallets_config)
        paper = None if args.paper_config is None else load_paper_config(args.paper_config)
    except ConfigError as e:
        print(f"explorer_rss: {e}", file=sys.stderr)
        return 2
    app = App(cfg, clock or SystemClock(), paper, public=args.public)  # no live prices
    began = time.perf_counter()
    app.load()
    _emit("loaded", public=args.public, load_s=round(time.perf_counter() - began, 2), **_memory())
    if args.routes:
        for name, path, q in routes(app):
            began = time.perf_counter()
            code = status(app, path, q)
            ms = round((time.perf_counter() - began) * 1000, 1)
            _emit("route", name=name, path=path, status=code, ms=ms)
    if args.refresh:
        peak = reset_peak()
        began = time.perf_counter()
        checks = refresh(app)
        took = round(time.perf_counter() - began, 2)
        fields = {"refresh_peak_mb": _proc_mb("VmHWM") if peak else None, **_memory()}
        # public mode: App._known still holds the old state until a request resolves a wallet
        wallet = _first(_body(app, "/api/wallets"), "wallet") or UNKNOWN_WALLET
        status(app, "/api/wallet", {"wallet": wallet})
        unpinned = _memory()["rss_mb"]
        _emit("refreshed", refresh_s=took, checks=checks, **fields, rss_unpinned_mb=unpinned)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    raise SystemExit(main())
