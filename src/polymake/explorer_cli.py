"""``polymake-explorer``: a local, read-only web UI over smart wallets and the markets they bet.

Loads the wallets store and, if it is reachable, the recording store once (both read-only),
then serves ``explorer/static/index.html`` and a small JSON API on 127.0.0.1 only. Smart
sets are the ``wallet.smart_set`` events stored in the wallets store (the newest per scorer
by default, or a picked earlier one); nothing is rescored, so no set is built from today's
wallet pool at a past date. With a paper
config whose store exists, the paper store is read too, read-only and without its lock (safe
while ``polymake-paper run`` writes it). Top-level module: it wires wallets scoring and the
paper config to the explorer views. Plans: docs/plans/explorer.md,
docs/plans/strategies-explorer.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from polymake._cli import ConfigError, SystemClock, configure_stderr_logging
from polymake.backtest.config import FollowingConfig
from polymake.contracts.clock import Clock
from polymake.contracts.plugins import PluginRef
from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK, BandEvent
from polymake.events.feed import FeedStatus
from polymake.events.market import MarketDiscovered, MarketLifecycleChanged
from polymake.events.order import FillLevel, OrderFilled, OrderIntent, OrderRejected
from polymake.events.position import PositionSettled
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal
from polymake.events.wallet import (
    ClosesResolved,
    SmartWalletSet,
    WalletPositionsFetched,
    WalletTradesFetched,
)
from polymake.explorer.paper import Fee, Limits, Marks, PaperBook
from polymake.explorer.strategies import StrategySpec, strategy_detail, strategy_rows
from polymake.explorer.views import (
    Catalog,
    Explorer,
    Picked,
    pick,
    rank_in,
    set_json,
    stored_sets,
)
from polymake.paper import MARK_MAX_AGE, fee_model, markets_by_token, sibling, stored_marks
from polymake.paper_config import PaperConfig
from polymake.paper_config import load_config as load_paper_config
from polymake.signals.rules import describe as describe_rule
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.config import WalletsConfig
from polymake.wallets.history import History, fold
from polymake.wallets.scorers import describe as describe_scorer
from polymake.wallets_cli import load_config as load_wallets_config

__all__ = ["App", "BadRequest", "main", "strategy_spec"]

_log = logging.getLogger(__name__)
_DAY = timedelta(days=1)
_PAGE = Path(__file__).parent / "explorer" / "static" / "index.html"
HOST = "127.0.0.1"


class BadRequest(ValueError):
    pass


_PAPER_TYPES: tuple[type[EventBase], ...] = (
    MarketDiscovered,
    SmartFlowSignal,
    OrderIntent,
    RiskDecision,
    OrderFilled,
    OrderRejected,
    PositionSettled,
    FeedStatus,
    SmartWalletSet,
)


@dataclass(frozen=True)
class _Paper:
    book: tuple[PaperBook, Marks] | None
    missing: str | None
    """Why there is no book (no paper config, no store, unreadable)."""
    store: str | None
    kill: bool
    sets: tuple[SmartWalletSet, ...] = ()
    """The followed smart sets the paper run stored."""


_NO_PAPER = _Paper(None, "no paper config (--paper-config)", None, False)


@dataclass(frozen=True)
class _Loaded:
    history: History
    explorer: Explorer
    recording: bool
    loaded_at: datetime
    paper: _Paper
    sets: Mapping[str, Sequence[SmartWalletSet]]
    """Stored smart sets per scorer label, newest first."""


def _midnight(d: date) -> datetime:
    return datetime.combine(d, time(), tzinfo=UTC)


_Read = tuple[History, list[SmartWalletSet], Sequence[EventBase], bool]


async def _read(cfg: WalletsConfig, clock: Clock) -> _Read:
    store = await SqliteEventStore.open_read_only(cfg.store_path, clock=clock)
    try:
        types = [WalletPositionsFetched, WalletTradesFetched, ClosesResolved, SmartWalletSet]
        events = [se.event async for se in store.replay(types=types)]
    finally:
        await store.close()
    history = fold(events)
    sets = [e for e in events if isinstance(e, SmartWalletSet)]
    path = cfg.recording_store_path
    if path is None or not path.is_file():
        _log.warning("recording store %s not reachable: no recorded markets or results", path)
        return history, sets, [], False
    rec = await SqliteEventStore.open_read_only(path, clock=clock)
    try:
        types = [MarketDiscovered, MarketLifecycleChanged]
        markets = [se.event async for se in rec.replay(types=types)]
    finally:
        await rec.close()
    return history, sets, markets, True


def strategy_spec(f: FollowingConfig) -> StrategySpec:
    rule = PluginRef(kind="signal_rule", **f.rule.model_dump())
    scorer = PluginRef(kind="wallet_scorer", **f.set.model_dump())
    return StrategySpec(
        name=f.name,
        rule_ref=rule,
        set_ref=scorer,
        max_rank=f.max_rank,
        rule=describe_rule(rule),
        wallet_set=describe_scorer(scorer),
    )


def _sell_fee(cfg: PaperConfig) -> Fee:
    model = fee_model(cfg)

    def fee(shares: Decimal, price: Decimal) -> Decimal:
        if shares <= 0:
            return Decimal(0)
        return model.fee((FillLevel(price=price, size=shares),))

    return fee


async def _read_paper(cfg: PaperConfig, clock: Clock) -> _Paper:
    # before any read, as ``polymake-paper status``: every event before it is then read
    now = clock.now()
    store = await SqliteEventStore.open_read_only(cfg.store_path, clock=clock)
    try:
        stored = [se async for se in store.replay(types=_PAPER_TYPES)]
        # write order, not ts order, as the paper run restores
        events = [se.event for se in sorted(stored, key=lambda se: se.seq)]
        limits = {
            f.name: Limits(s.bankroll, s.max_open)
            for f in cfg.followings
            for s in [cfg.settings_for(f.name)]
        }
        default = Limits(cfg.portfolio.bankroll, cfg.portfolio.max_open)
        book = PaperBook(events, limits, default, _sell_fee(cfg))
        markets = markets_by_token(events)
        bands: dict[str, list[BandEvent]] = {}

        async def band(token_id: str | None) -> list[BandEvent]:
            if token_id is None:
                return []
            if token_id not in bands:
                read = store.read_book(token_id, start=now - BAND_LOOKBACK, end=now)
                bands[token_id] = [e async for e in read]
            return bands[token_id]

        books: dict[str, tuple[list[BandEvent], list[BandEvent]]] = {}
        for tok in book.open_tokens():
            info = markets.get(tok)
            books[tok] = (await band(tok), await band(None if info is None else sibling(info, tok)))
    finally:
        await store.close()
    feed = [e for e in events if isinstance(e, FeedStatus)]
    sets = tuple(e for e in events if isinstance(e, SmartWalletSet))
    found = stored_marks(books, at=now, feed_events=feed)
    marks = Marks(
        as_of=now,
        max_age=MARK_MAX_AGE,
        bids=found.bids,
        marked_at=found.marked_at,
        newest={
            tok: max(e.ts for e in (*own, *sib)) for tok, (own, sib) in books.items() if own or sib
        },
        notes=found.notes,
    )
    return _Paper((book, marks), None, str(cfg.store_path), cfg.kill_path.exists(), sets)


def _load_paper(cfg: PaperConfig | None, clock: Clock) -> _Paper:
    """The paper store's views; on any failure the tab says why and the rest still loads."""
    if cfg is None:
        return _NO_PAPER
    path = str(cfg.store_path)
    if not cfg.store_path.is_file():
        _log.warning("no paper store at %s", path)
        return _Paper(None, f"no paper store at {path}", path, False)
    try:
        return asyncio.run(_read_paper(cfg, clock))
    except Exception as e:
        _log.exception("paper store %s not readable", path)
        return _Paper(None, f"paper store not readable: {e}", path, False)


class App:
    """The loaded data and the JSON routes."""

    def __init__(self, cfg: WalletsConfig, clock: Clock, paper: PaperConfig | None = None) -> None:
        self._cfg = cfg
        self._paper_cfg = paper
        self._strategies = (
            () if paper is None else tuple(strategy_spec(f) for f in paper.followings)
        )
        self._clock = clock
        self._data: _Loaded | None = None

    @property
    def scorers(self) -> list[str]:
        return [f"{r.definition_id}@{r.version}" for r in self._cfg.scorers]

    def load(self) -> None:
        began = self._clock.now()
        history, sets, markets, recording = asyncio.run(_read(self._cfg, self._clock))
        catalog = Catalog(markets, history.trades, history.positions)
        explorer = Explorer(catalog, history.trades, history.positions, history.capped)
        paper = _load_paper(self._paper_cfg, self._clock)
        loaded = _Loaded(history, explorer, recording, self._clock.now(), paper, stored_sets(sets))
        self._data = loaded  # one assignment: a request sees the old or the new state
        _log.info(
            "loaded %d wallets, %d recorded market events, %d paper portfolios in %.1f s",
            len(explorer.wallets),
            len(markets),
            0 if paper.book is None else len(paper.book[0].names),
            (self._clock.now() - began).total_seconds(),
        )

    @property
    def data(self) -> _Loaded:
        if self._data is None:
            raise RuntimeError("App.load() has not run")
        return self._data

    def smart(self, label: str, set_id: str = "") -> SmartWalletSet | None:
        """The scorer's stored set ``set_id``, else its newest; ``None`` if it has none.

        ``BadRequest`` for a ``set_id`` that is not one of this scorer's stored sets.
        """
        found = self.data.sets.get(label, ())
        if not set_id:
            return found[0] if found else None
        chosen = next((s for s in found if str(s.event_id) == set_id), None)
        if chosen is None:
            raise BadRequest(f"no stored {label} set {set_id}")
        return chosen

    # --- routes -----------------------------------------------------------------------

    def _window(self, q: Mapping[str, str]) -> tuple[datetime, datetime]:
        today = self._clock.now().date()
        start = _date(q.get("start"), today - timedelta(days=7))
        end = _date(q.get("end"), today)
        if end < start:
            raise BadRequest("end is before start")
        return _midnight(start), _midnight(end) + _DAY

    def _label(self, q: Mapping[str, str]) -> str:
        label = q.get("scorer") or self.scorers[0]
        if label not in self.scorers:
            raise BadRequest(f"unknown scorer {label}")
        return label

    def _picked(self, q: Mapping[str, str]) -> list[Picked]:
        smart = self.smart(self._label(q), q.get("set", ""))
        rank_from = _int(q.get("rank_from"), 1)
        rank_to = _int(q.get("rank_to"), 50)
        everyone = self.data.explorer.wallets if q.get("scope") == "all" else ()
        return pick(smart, rank_from, rank_to, everyone=everyone)

    def _paper(self, name: str) -> object:
        data = self.data
        paper = data.paper
        if not name:
            return {
                "available": paper.book is not None,
                "missing": paper.missing,
                "store": paper.store,
                "kill": paper.kill,
                "loaded_at": data.loaded_at.isoformat(),
                "marks_as_of": None if paper.book is None else paper.book[1].as_of.isoformat(),
                "mark_notes": [] if paper.book is None else list(paper.book[1].notes),
                "portfolios": []
                if paper.book is None
                else [paper.book[0].summary(n, paper.book[1]) for n in paper.book[0].names],
            }
        if paper.book is None:
            raise BadRequest(paper.missing or "no paper store")
        book, marks = paper.book
        detail = book.detail(name, marks)
        if detail is None:
            raise BadRequest(f"unknown portfolio {name}")
        return detail

    def _strategy(self, name: str | None) -> object:
        """Every strategy's row (``name`` None), else one strategy's page."""
        data = self.data
        paper = data.paper
        if name is None:
            marks = None if paper.book is None else paper.book[1]
            return {
                "available": paper.book is not None,
                "missing": paper.missing,
                "kill": paper.kill,
                "loaded_at": data.loaded_at.isoformat(),
                "marks_as_of": None if marks is None else marks.as_of.isoformat(),
                "mark_notes": [] if marks is None else list(marks.notes),
                "strategies": []
                if paper.book is None
                else strategy_rows(*paper.book, paper.sets, self._strategies),
            }
        if paper.book is None:
            raise BadRequest(paper.missing or "no paper store")
        spec = next((s for s in self._strategies if s.name == name), None)
        detail = None if spec is None else strategy_detail(*paper.book, paper.sets, spec)
        if detail is None:
            raise BadRequest(f"unknown strategy {name!r}")
        return detail

    def handle(self, path: str, q: Mapping[str, str]) -> object:
        """The JSON body for a GET on ``path``; ``KeyError`` for an unknown route."""
        if path == "/api/strategies":
            return self._strategy(None)
        if path.startswith("/api/strategy/"):
            return self._strategy(unquote(path.removeprefix("/api/strategy/")))
        if path == "/api/paper":
            return self._paper(q.get("portfolio", ""))
        if path.startswith("/api/paper/"):
            return self._paper(unquote(path.removeprefix("/api/paper/")))
        ex = self.data.explorer
        if path == "/api/meta":
            span = ex.trade_span()
            return {
                "scorers": self.scorers,
                "sets": {
                    label: [set_json(s) for s in self.data.sets.get(label, ())]
                    for label in self.scorers
                },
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
            picked = self._label(q)
            ranks: dict[str, object] = {}
            for label in self.scorers:
                s = self.smart(label, q.get("set", "") if label == picked else "")
                ranks[label] = {
                    "rank": rank_in(s, wallet),
                    "as_of": None if s is None else s.payload.as_of.isoformat(),
                }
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
    parser.add_argument(
        "--paper-config",
        type=Path,
        metavar="PATH",
        help="a polymake-paper config: its store (if it exists) fills Strategies and Paper",
    )
    parser.add_argument("--port", type=int, default=8765)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        cfg = load_wallets_config(args.config)
        paper = None if args.paper_config is None else load_paper_config(args.paper_config)
    except ConfigError as e:
        print(f"polymake-explorer: {e}", file=sys.stderr)
        return 2
    teardown = configure_stderr_logging()
    try:
        app = App(cfg, SystemClock(), paper)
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
