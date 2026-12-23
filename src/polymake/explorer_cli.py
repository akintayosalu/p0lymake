"""``polymake-explorer``: a local, read-only web UI over smart wallets and the markets they bet.

Loads the wallets store and, if it is reachable, the recording store once (both read-only),
then serves ``explorer/static/index.html`` and a small JSON API on 127.0.0.1 only. Smart
sets are scored in memory per (scorer, as-of day) on first use and cached. Top-level module:
it wires wallets scoring to the explorer views. Plan: docs/plans/explorer.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from polymake._cli import ConfigError, SystemClock, configure_stderr_logging
from polymake.backtest.replay import SimClock
from polymake.contracts.clock import Clock
from polymake.events.base import EventBase
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.wallet import (
    ClosesResolved,
    SmartWalletSet,
    WalletPositionsFetched,
    WalletTradesFetched,
)
from polymake.explorer.views import Catalog, Explorer, Picked, pick
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.config import WalletsConfig
from polymake.wallets.history import History, fold
from polymake.wallets.score import score_all
from polymake.wallets_cli import load_config as load_wallets_config

__all__ = ["App", "BadRequest", "main"]

_log = logging.getLogger(__name__)
_DAY = timedelta(days=1)
_PAGE = Path(__file__).parent / "explorer" / "static" / "index.html"
HOST = "127.0.0.1"


class BadRequest(ValueError):
    pass


@dataclass(frozen=True)
class _Loaded:
    history: History
    explorer: Explorer
    recording: bool
    loaded_at: datetime


def _midnight(d: date) -> datetime:
    return datetime.combine(d, time(), tzinfo=UTC)


async def _read(cfg: WalletsConfig, clock: Clock) -> tuple[History, Sequence[EventBase], bool]:
    store = await SqliteEventStore.open_read_only(cfg.store_path, clock=clock)
    try:
        types = [WalletPositionsFetched, WalletTradesFetched, ClosesResolved]
        history = fold([se.event async for se in store.replay(types=types)])
    finally:
        await store.close()
    path = cfg.recording_store_path
    if path is None or not path.is_file():
        _log.warning("recording store %s not reachable: no recorded markets or results", path)
        return history, [], False
    rec = await SqliteEventStore.open_read_only(path, clock=clock)
    try:
        types = [MarketDiscovered, MarketLifecycleChanged]
        markets = [se.event async for se in rec.replay(types=types)]
    finally:
        await rec.close()
    return history, markets, True


class App:
    """The loaded data, the smart-set cache and the JSON routes."""

    def __init__(self, cfg: WalletsConfig, clock: Clock) -> None:
        self._cfg = cfg
        self._clock = clock
        self._lock = threading.Lock()
        self._sets: dict[tuple[str, date], SmartWalletSet | None] = {}
        self._data: _Loaded | None = None

    @property
    def scorers(self) -> list[str]:
        return [f"{r.definition_id}@{r.version}" for r in self._cfg.scorers]

    def load(self) -> None:
        began = self._clock.now()
        history, markets, recording = asyncio.run(_read(self._cfg, self._clock))
        catalog = Catalog(markets, history.trades, history.positions)
        explorer = Explorer(catalog, history.trades, history.positions)
        with self._lock:
            self._data = _Loaded(history, explorer, recording, self._clock.now())
            self._sets.clear()
        _log.info(
            "loaded %d wallets, %d recorded market events in %.1f s",
            len(explorer.wallets),
            len(markets),
            (self._clock.now() - began).total_seconds(),
        )

    @property
    def data(self) -> _Loaded:
        if self._data is None:
            raise RuntimeError("App.load() has not run")
        return self._data

    def smart(self, label: str, as_of: date) -> SmartWalletSet | None:
        """The scorer's set cut at ``as_of`` midnight UTC (cached); ``None`` if unknown."""
        refs = {f"{r.definition_id}@{r.version}": r for r in self._cfg.scorers}
        ref = refs.get(label)
        if ref is None:
            return None
        key = (label, as_of)
        with self._lock:
            if key not in self._sets:
                at = _midnight(as_of)
                cfg = self._cfg.model_copy(update={"scorers": (ref,)})
                (s,) = score_all(self.data.history, cfg, as_of=at, clock=SimClock(at))
                self._sets[key] = s
            return self._sets[key]

    # --- routes -----------------------------------------------------------------------

    def _window(self, q: Mapping[str, str]) -> tuple[datetime, datetime]:
        today = self._clock.now().date()
        start = _date(q.get("start"), today - timedelta(days=7))
        end = _date(q.get("end"), today)
        if end < start:
            raise BadRequest("end is before start")
        return _midnight(start), _midnight(end) + _DAY

    def _picked(self, q: Mapping[str, str]) -> list[Picked]:
        label = q.get("scorer") or self.scorers[0]
        if label not in self.scorers:
            raise BadRequest(f"unknown scorer {label}")
        today = self._clock.now().date()
        as_of = min(_date(q.get("as_of"), today), today)
        rank_from = _int(q.get("rank_from"), 1)
        rank_to = _int(q.get("rank_to"), 50)
        everyone = self.data.explorer.wallets if q.get("scope") == "all" else ()
        return pick(self.smart(label, as_of), rank_from, rank_to, everyone=everyone)

    def handle(self, path: str, q: Mapping[str, str]) -> object:
        """The JSON body for a GET on ``path``; ``KeyError`` for an unknown route."""
        ex = self.data.explorer
        if path == "/api/meta":
            span = ex.trade_span()
            return {
                "scorers": self.scorers,
                "today": self._clock.now().date().isoformat(),
                "trades_from": None if span is None else span[0].date().isoformat(),
                "trades_to": None if span is None else span[1].date().isoformat(),
                "recording": self.data.recording,
                "loaded_at": self.data.loaded_at.isoformat(),
                "leagues": ex.catalog.leagues(),
            }
        if path == "/api/wallets":
            start, end = self._window(q)
            return ex.wallet_rows(self._picked(q), start, end)
        if path == "/api/wallet":
            wallet = q.get("wallet", "").lower()
            if wallet not in ex.wallets:
                raise BadRequest(f"unknown wallet {wallet}")
            start, end = self._window(q)
            today = self._clock.now().date()
            as_of = min(_date(q.get("as_of"), today), today)
            ranks: dict[str, int | None] = {}
            for label in self.scorers:
                s = self.smart(label, as_of)
                ws = [] if s is None else [w.wallet for w in s.payload.wallets]
                ranks[label] = ws.index(wallet) + 1 if wallet in ws else None
            return {**ex.wallet_detail(wallet, start, end), "ranks": ranks}
        if path == "/api/markets":
            start, end = self._window(q)
            return ex.market_rows(
                self._picked(q),
                start,
                end,
                query=q.get("q", ""),
                league=q.get("league", ""),
                recorded_only=q.get("recorded_only") == "1",
            )
        if path == "/api/market":
            start, end = self._window(q)
            detail = ex.market_detail(q.get("cid", ""), self._picked(q), start, end)
            if detail is None:
                raise BadRequest("unknown market")
            return detail
        raise KeyError(path)


def _date(text: str | None, default: date) -> date:
    if not text:
        return default
    try:
        return date.fromisoformat(text)
    except ValueError as e:
        raise BadRequest(f"bad date {text!r}") from e


def _int(text: str | None, default: int) -> int:
    if not text:
        return default
    try:
        value = int(text)
    except ValueError as e:
        raise BadRequest(f"bad number {text!r}") from e
    if value < 1:
        raise BadRequest(f"{value} must be >= 1")
    return value


class _Handler(BaseHTTPRequestHandler):
    @property
    def _app(self) -> App:
        if not isinstance(self.server, _Server):
            raise TypeError("handler served by an unexpected server")
        return self.server.app

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: object) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json")

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            self._send(200, _PAGE.read_bytes(), "text/html; charset=utf-8")
            return
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            self._json(200, self._app.handle(url.path, q))
        except KeyError:
            self._json(404, {"error": f"no route {url.path}"})
        except BadRequest as e:
            self._json(400, {"error": str(e)})
        except Exception:
            _log.exception("GET %s failed", self.path)
            self._json(500, {"error": "internal error, see the server log"})

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/reload":
            self._json(404, {"error": "no route"})
            return
        try:
            self._app.load()
            self._json(200, {"ok": True})
        except Exception:
            _log.exception("reload failed")
            self._json(500, {"error": "reload failed, see the server log"})

    def log_message(self, format: str, *args: object) -> None:
        _log.debug(format, *args)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, app: App) -> None:
        super().__init__((HOST, port), _Handler)
        self.app = app


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymake-explorer",
        description="Local read-only UI over smart wallets and markets (127.0.0.1 only).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        metavar="PATH",
        required=True,
        help="the wallets config (store_path, recording_store_path, scorers)",
    )
    parser.add_argument("--port", type=int, default=8765)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        cfg = load_wallets_config(args.config)
    except ConfigError as e:
        print(f"polymake-explorer: {e}", file=sys.stderr)
        return 2
    teardown = configure_stderr_logging()
    try:
        app = App(cfg, SystemClock())
        app.load()
        with _Server(args.port, app) as server:
            _log.info("explorer at http://%s:%d (Ctrl-C to stop)", HOST, args.port)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                _log.info("stopped")
        return 0
    except Exception:
        _log.exception("polymake-explorer failed")
        return 1
    finally:
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
