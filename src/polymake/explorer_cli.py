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
import threading
import time as _time
import weakref
from collections.abc import Callable, Collection, Coroutine, Iterable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlparse
from uuid import UUID

from polymake._cli import ConfigError, SystemClock, configure_stderr_logging
from polymake.backtest.config import FollowingConfig
from polymake.contracts.clock import Clock
from polymake.contracts.plugins import PluginRef
from polymake.contracts.store import StoredEvent
from polymake.discovery.config import DiscoveryConfig
from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK
from polymake.events.feed import FeedStatus
from polymake.events.market import MarketDiscovered, MarketInfo, MarketLifecycleChanged
from polymake.events.order import OrderFilled, OrderIntent, OrderRejected
from polymake.events.position import PositionSettled
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal, WalletTradeSeen
from polymake.events.wallet import (
    SmartWalletSet,
    WalletPositionsFetched,
    WalletTradesFetched,
)
from polymake.explorer import public
from polymake.explorer.fold import Ledger, fold_wallets
from polymake.explorer.fresh import SET_MAX_AGE, STORE_MAX_AGE, Refresher, Source, stale
from polymake.explorer.paper import Marks, PaperBook
from polymake.explorer.prices import (
    HttpReply,
    Price,
    PriceCache,
    PriceHttp,
    price_json,
    resolve,
)
from polymake.explorer.signals import Followed, SignalLog
from polymake.explorer.strategies import (
    StrategySpec,
    copied_by,
    followed,
    strategy_detail,
    strategy_rows,
    strategy_wallets,
    wallet_strategies,
)
from polymake.explorer.views import (
    Catalog,
    Explorer,
    Picked,
    Quote,
    pick,
    rank_in,
    set_json,
    stored_sets,
)
from polymake.marketdata.price_http import PublicPriceHttp
from polymake.paper import (
    NOT_STATE,
    following_of,
    markets_by_token,
)
from polymake.paper_book import paper_book, stored_book_marks
from polymake.paper_config import PaperConfig
from polymake.paper_config import load_config as load_paper_config
from polymake.signals.engine import Disposition, Following, SignalEngine
from polymake.signals.rules import describe as describe_rule
from polymake.signals.rules import skip_reasons
from polymake.store.sqlite import SqliteEventStore
from polymake.strategy.engine import DEFAULT_PORTFOLIO
from polymake.wallets.config import WalletsConfig
from polymake.wallets.parse import league_of
from polymake.wallets.scorers import describe as describe_scorer
from polymake.wallets_cli import load_config as load_wallets_config

__all__ = ["App", "BadRequest", "SignalReplay", "main", "strategy_spec"]

_log = logging.getLogger(__name__)
_DAY = timedelta(days=1)
_PAGE = Path(__file__).parent / "explorer" / "static" / "index.html"
Json = dict[str, object]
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
    # the Signals tab's replay inputs (with the smart sets and market discoveries)
    WalletTradeSeen,
    MarketLifecycleChanged,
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
    seq: int = 0
    """The newest stored event folded; a refresh reads only those after it."""
    last_id: UUID | None = None
    """That event's id: a store holding another one there was replaced."""
    feed: tuple[FeedStatus, ...] = ()
    markets: Mapping[str, MarketInfo] = field(default_factory=dict[str, MarketInfo])
    """Each token's market."""
    newest_at: datetime | None = None
    """When the store's newest event was written."""
    version: int = 0
    """Goes up when what the page shows changes (not with the marks' ages alone)."""
    view: tuple[object, ...] = ()
    signals: SignalReplay | None = None
    signals_missing: str | None = None
    replay_s: float | None = None
    added: tuple[EventBase, ...] = ()
    """The events an incremental read folded, for ``refresh_paper`` to give ``signals``."""


_NO_PAPER = _Paper(None, "no paper config (--paper-config)", None, False)


@dataclass(frozen=True)
class _Seen:
    """What the wallets and recording stores held when last read."""

    wallets_seq: int = 0
    wallets_at: datetime | None = None
    markets: tuple[EventBase, ...] = ()
    """The recording's market events, in replay order."""
    tokens: Mapping[str, MarketInfo] = field(default_factory=dict[str, MarketInfo])
    """Each token's market, from ``markets``."""
    recording_seq: int = 0
    """The newest market event read; a check reads only those after it."""
    recording_id: UUID | None = None
    recording_at: datetime | None = None
    """When the recording's newest event was written."""
    recording_book_at: datetime | None = None
    """The recording's newest band book event (the recorder writes those most often)."""


@dataclass(frozen=True)
class _Loaded:
    ledger: Ledger
    explorer: Explorer
    recording: bool
    loaded_at: datetime
    paper: _Paper
    sets: Mapping[str, Sequence[SmartWalletSet]]
    """Stored smart sets per scorer label, newest first."""
    seen: _Seen = _Seen()
    refreshed_at: datetime | None = None
    """The last successful paper refresh (or load)."""
    checked_at: datetime | None = None
    """The last successful check of the wallets and recording stores (or load)."""


def _midnight(d: date) -> datetime:
    return datetime.combine(d, time(), tzinfo=UTC)


_NEWEST_WITHIN = timedelta(hours=6)
"""How far back the newest event of the paper and recording stores is looked for."""
_WALLETS_WITHIN = timedelta(days=7)
_MARKET_TYPES: list[type[EventBase]] = [MarketDiscovered, MarketLifecycleChanged]


async def _newest_at(store: SqliteEventStore, now: datetime, within: timedelta) -> datetime | None:
    """When the store's newest event was written, if its ``ts`` is within ``within``."""
    last = await store.last_seq()
    found = [se.recorded_at async for se in store.replay(start=now - within, after_seq=last - 1)]
    return max(found, default=None)


async def _stored_after(
    store: SqliteEventStore, types: Sequence[type[EventBase]], seq: int, event_id: UUID | None
) -> list[StoredEvent] | None:
    """The stored events of ``types`` after ``seq`` (the last one read, ``event_id``), in write
    order; ``None`` if the store no longer holds that event there (it was replaced)."""
    found = [se async for se in store.replay(types=types, after_seq=max(seq - 1, 0))]
    found.sort(key=lambda se: se.seq)
    if seq == 0:
        return found
    if not found or found[0].seq != seq or found[0].event.event_id != event_id:
        return None
    return found[1:]


_Wallets = tuple[Ledger, datetime | None]
_WALLETS_PAGE = 5
"""Events read at a time: one fetch can be 9 MB."""


async def _read_wallets(
    cfg: WalletsConfig, clock: Clock, loaded: int | None, checked: int | None
) -> tuple[_Wallets | None, int]:
    """The wallets store folded, and its last seq.

    ``None`` if that is still ``loaded``, or if it moved since the last check (``checked``):
    the daily job is writing, and a rebuild holds the old and the new data at once.
    ``loaded=None`` always reads.
    """
    now = clock.now()
    store = await SqliteEventStore.open_read_only(cfg.store_path, clock=clock)
    try:
        seq = await store.last_seq()
        if loaded is not None and (seq == loaded or seq != checked):
            return None, seq
        types = [WalletPositionsFetched, WalletTradesFetched, SmartWalletSet]
        read = store.replay(types=types, batch_size=_WALLETS_PAGE)
        ledger = await fold_wallets(se.event async for se in read)
        at = await _newest_at(store, now, _WALLETS_WITHIN)
    finally:
        await store.close()
    return (ledger, at), seq


async def _read_recording(cfg: WalletsConfig, clock: Clock, seen: _Seen) -> tuple[_Seen, bool]:
    """``seen`` plus the market events stored after it; ``False`` if the store is not reachable."""
    path = cfg.recording_store_path
    if path is None or not path.is_file():
        _log.warning("recording store %s not reachable: no recorded markets or results", path)
        return replace(seen, recording_at=None, recording_book_at=None), False
    now = clock.now()
    rec = await SqliteEventStore.open_read_only(path, clock=clock)
    try:
        found = await _stored_after(rec, _MARKET_TYPES, seen.recording_seq, seen.recording_id)
        if found is None:
            _log.warning("recording store %s was replaced: reading it whole", path)
            seen = replace(seen, markets=(), tokens={}, recording_seq=0, recording_id=None)
            found = await _stored_after(rec, _MARKET_TYPES, 0, None) or []
        at = await _newest_at(rec, now, _NEWEST_WITHIN)
        book_at = await rec.newest_book_at()
    finally:
        await rec.close()
    if not found:
        return replace(seen, recording_at=at, recording_book_at=book_at), True
    # a stable sort by ts keeps replay's (ts, seq) order across reads
    markets = sorted((*seen.markets, *(se.event for se in found)), key=lambda e: e.ts)
    last = found[-1]
    return replace(
        seen,
        markets=tuple(markets),
        tokens=markets_by_token(markets),
        recording_seq=last.seq,
        recording_id=last.event.event_id,
        recording_at=at,
        recording_book_at=book_at,
    ), True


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


async def _read_whole_paper(
    cfg: PaperConfig, store: SqliteEventStore
) -> tuple[PaperBook, _FirstReplay, list[EventBase], StoredEvent | None]:
    """The book and the signal replay, the events ``_Paper`` itself keeps, and the last event.

    One event at a time: the stored orders take gigabytes as events, and grow daily."""
    book, replay = paper_book(cfg, ()), _FirstReplay(cfg)
    kept: list[EventBase] = []
    last: StoredEvent | None = None
    async for se in store.replay_written(skip=NOT_STATE):
        e = se.event
        if not isinstance(e, _PAPER_TYPES):
            continue
        last = se
        book.extend((e,))
        await replay.apply(e)
        if isinstance(e, FeedStatus | SmartWalletSet | MarketDiscovered):
            kept.append(e)
    return book, replay, kept, last


async def _read_paper(cfg: PaperConfig, clock: Clock, prev: _Paper | None = None) -> _Paper:
    """The paper store's views. With ``prev``'s book, only the events stored after it are
    folded, into a copy (requests may still be reading ``prev``)."""
    # before any read, as ``polymake-paper status``: every event before it is then read
    now = clock.now()
    base = prev if prev is not None and prev.book is not None else _NO_PAPER
    store = await SqliteEventStore.open_read_only(cfg.store_path, clock=clock)
    try:
        # write order, not ts order, as the paper run restores
        found = None
        if base.book is not None:
            found = await _stored_after(store, _PAPER_TYPES, base.seq, base.last_id)
            if found is None:
                _log.warning("paper store %s was replaced: reading it whole", cfg.store_path)
                base = _NO_PAPER
        added: tuple[EventBase, ...] = ()
        if base.book is None or found is None:
            book, replay, events, last = await _read_whole_paper(cfg, store)
            signals, signals_missing, replay_s = replay.result()
        else:
            events = [se.event for se in found]
            last = found[-1] if found else None
            book = base.book[0].copy()
            book.extend(events)
            # the shared replay takes ``added`` in ``refresh_paper``, under its lock
            signals, signals_missing, replay_s = base.signals, base.signals_missing, base.replay_s
            added = tuple(events)
        feed = (*base.feed, *(e for e in events if isinstance(e, FeedStatus)))
        markets = {**base.markets, **markets_by_token(events)}
        marks = await stored_book_marks(store, book.open_tokens(), markets, feed, now)
        newest_at = await _newest_at(store, now, _NEWEST_WITHIN)
    finally:
        await store.close()
    kill = cfg.kill_path.exists()
    seq = base.seq if last is None else last.seq
    view = (seq, kill, sorted(marks.bids.items()), sorted(marks.marked_at), marks.notes)
    version = 0 if prev is None else prev.version
    return _Paper(
        (book, marks),
        None,
        str(cfg.store_path),
        kill,
        (*base.sets, *(e for e in events if isinstance(e, SmartWalletSet))),
        seq=seq,
        last_id=base.last_id if last is None else last.event.event_id,
        feed=feed,
        markets=markets,
        newest_at=newest_at,
        version=version if prev is not None and prev.view == view else version + 1,
        view=view,
        signals=signals,
        signals_missing=signals_missing,
        replay_s=replay_s,
        added=added,
    )


def _advance_signals(prev: _Paper, paper: _Paper) -> _Paper:
    """``paper`` with an incremental read's events applied to the replay it shares with
    ``prev``; hold the app's signals lock (the replay is not thread-safe)."""
    if paper.signals is None or paper.signals is not prev.signals or not paper.added:
        return replace(paper, added=())
    try:
        asyncio.run(paper.signals.apply(paper.added))
    except Exception as e:
        _log.exception("signal replay failed")
        missing = f"signal replay failed: {e}"
        return replace(paper, signals=None, signals_missing=missing, added=())
    return replace(paper, added=())


def _not_followed(d: DiscoveryConfig) -> str:
    types = " or ".join(sorted(d.market_types))
    leagues = ", ".join(lg.code for lg in d.leagues)
    return (
        "not a market the paper run follows (it only discovers "
        f"{types} markets in its leagues: {leagues})"
    )


class SignalReplay:
    """Stored paper events through a fresh ``SignalEngine`` into the Signals tab's log.

    ``apply`` takes events in write order and may be called again with only newer ones.
    """

    def __init__(
        self, followings: Sequence[Following], discovery: DiscoveryConfig | None = None
    ) -> None:
        discovery = discovery or DiscoveryConfig()
        self.log = SignalLog(
            [Followed(f.name or "", f.max_rank, skip_reasons(f.rule)) for f in followings],
            default_portfolio=DEFAULT_PORTFOLIO,
            not_followed=_not_followed(discovery),
            leagues=[lg.code for lg in discovery.leagues],
            league_of=league_of,
        )
        self._engine = SignalEngine(followings, observer=self._observe)

    def _observe(self, d: Disposition) -> None:
        name = d.following.name or ""
        self.log.observe(name, d.order_id, d.disposition, d.signal_id, d.rank)

    async def apply(self, events: Iterable[EventBase]) -> None:
        accepts = self._engine.accepts
        for e in events:
            if isinstance(e, accepts):
                await self._engine.handle(e)
            self.log.apply((e,))


class _FirstReplay:
    """The stored orders replayed through the config's followings; on failure, why not."""

    def __init__(self, cfg: PaperConfig) -> None:
        self._replay: SignalReplay | None = None
        self._missing: str | None = None
        self._took = 0.0
        try:
            self._replay = SignalReplay([following_of(f) for f in cfg.followings], cfg.discovery)
        except Exception as e:
            self._failed(e)

    def _failed(self, e: Exception) -> None:
        _log.exception("signal replay failed")
        self._replay, self._missing = None, f"signal replay failed: {e}"

    async def apply(self, event: EventBase) -> None:
        if self._replay is None:
            return
        began = _time.perf_counter()
        try:
            await self._replay.apply((event,))
        except Exception as e:
            self._failed(e)
        self._took += _time.perf_counter() - began

    def result(self) -> tuple[SignalReplay | None, str | None, float | None]:
        if self._replay is None:
            return None, self._missing, None
        n = self._replay.log.orders
        _log.info("replayed %d stored orders for the Signals tab in %.1f s", n, self._took)
        return self._replay, None, self._took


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


# --- live prices (pick X9 a) ------------------------------------------------------------------

_VIEW_TTL = timedelta(minutes=15)
"""A market or token stays watched this long after the last page that showed it."""
_VIEW_WAIT_S = 3.0
"""How long a page waits for the first prices of markets it newly shows."""
_HOT_MAX = 500


class _PriceBridge:
    """``PriceHttp`` over the marketdata adapter (``explorer/`` imports no network library)."""

    def __init__(self, http: PublicPriceHttp) -> None:
        self._http = http

    async def get(self, url: str, params: Sequence[tuple[str, str]]) -> HttpReply:
        reply = await self._http.get(url, params)
        return HttpReply(reply.status, reply.text)

    async def post(self, url: str, body: object) -> HttpReply:
        reply = await self._http.post(url, body)
        return HttpReply(reply.status, reply.text)


class LivePrices:
    """A ``PriceCache`` run on its own event-loop thread. Request threads hand it the markets
    and tokens on screen through ``view``; their reads are plain dict lookups."""

    def __init__(
        self,
        http: PriceHttp,
        clock: Clock,
        close: Callable[[], Coroutine[Any, Any, None]] | None = None,
        budget: public.PriceBudget | None = None,
    ) -> None:
        self.cache = PriceCache(http, clock=clock, singly=budget is None)
        now = clock.now()
        self._budget = (
            None
            if budget is None
            else (
                budget,
                public.Bucket(budget.markets_per_min, now),
                public.Bucket(budget.tokens_per_min, now),
            )
        )
        """Public mode: new markets and tokens fetched per minute and per request, and how
        many are watched at once; over budget they keep their cached (or no) price."""
        self._close = close
        self._clock = clock
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="prices", daemon=True)
        self._lock = threading.Lock()
        self._markets: dict[str, datetime] = {}
        self._tokens: dict[str, datetime] = {}

    def start(self) -> None:
        self._thread.start()
        self._submit(self.cache.run(before_cycle=self._sync))

    def _submit(self, work: Coroutine[Any, Any, None]) -> Future[None]:
        return asyncio.run_coroutine_threadsafe(work, self._loop)

    def view(self, markets: Collection[str], tokens: Collection[str], *, wait: float) -> None:
        """Watch ``markets`` and quote ``tokens`` (with those shown in the last
        ``_VIEW_TTL``); fetch the new ones now and wait up to ``wait`` s for them."""
        now = self._clock.now()
        with self._lock:
            new_markets = set(markets) - self._markets.keys()
            new_tokens = set(tokens) - self._tokens.keys()
            if self._budget is None:
                self._markets.update(dict.fromkeys(markets, now))
                self._tokens.update(dict.fromkeys(tokens, now))
            else:
                new = (new_markets, new_tokens)
                new_markets, new_tokens = self._admit(self._budget, (markets, tokens), new, now)
        done = self._submit(self._apply(new_markets, new_tokens))
        if wait > 0 and (new_markets or new_tokens):
            try:
                done.result(timeout=wait)
            except TimeoutError:
                pass  # the page shows what is there; the fetch finishes in the background
            except Exception:
                _log.exception("live price fetch failed")

    def _admit(
        self,
        budgets: tuple[public.PriceBudget, public.Bucket, public.Bucket],
        shown: tuple[Collection[str], Collection[str]],
        new: tuple[set[str], set[str]],
        now: datetime,
    ) -> tuple[set[str], set[str]]:
        """The new markets and tokens the budget allows; those and the already watched ones
        shown again move to the back of the least-recently-shown order. Hold ``_lock``."""
        budget, market_bucket, token_bucket = budgets
        markets, tokens = shown
        new_markets, new_tokens = new
        fresh_m = sorted(new_markets)[: budget.markets_per_request]
        fresh_m = fresh_m[: market_bucket.take(len(fresh_m), now)]
        fresh_t = sorted(new_tokens)
        fresh_t = fresh_t[: token_bucket.take(len(fresh_t), now)]
        for seen, keys, fresh, cap in (
            (self._markets, markets, fresh_m, budget.max_markets),
            (self._tokens, tokens, fresh_t, budget.max_tokens),
        ):
            for key in [*(k for k in keys if k in seen), *fresh]:
                seen.pop(key, None)
                seen[key] = now
            while len(seen) > cap:
                del seen[next(iter(seen))]
        return set(fresh_m), set(fresh_t)

    def _sync(self) -> None:
        """On the loop: drop what no page showed in ``_VIEW_TTL``, then hand the cache the
        current watch and hot sets (never a snapshot taken by an earlier request)."""
        now = self._clock.now()
        with self._lock:
            for seen in (self._markets, self._tokens):
                for key in [k for k, at in seen.items() if now - at > _VIEW_TTL]:
                    del seen[key]
            watched, hot = set(self._markets), set(self._tokens)
        self.cache.watch(watched)
        self.cache.set_hot(hot)

    async def _apply(self, new_markets: set[str], new_tokens: set[str]) -> None:
        self._sync()
        if new_markets:
            await self.cache.refresh_gamma(only=new_markets)
        if new_tokens:
            await self.cache.refresh_clob(only=new_tokens)

    def stop(self) -> None:
        if not self._thread.is_alive():
            return
        try:
            self._submit(self._shutdown()).result(timeout=5)
        except Exception:
            _log.exception("stopping live prices failed")
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        if not self._thread.is_alive():
            self._loop.close()

    async def _shutdown(self) -> None:
        """Cancel the refresher and any pending fetch, then close the HTTP client."""
        me = asyncio.current_task()
        tasks = [t for t in asyncio.all_tasks() if t is not me]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._close is not None:
            await self._close()


def build_live(enabled: bool, clock: Clock, *, public_mode: bool = False) -> LivePrices | None:
    """The live price cache over the public price endpoints (not started), or ``None``; in
    public mode on a ``PriceBudget``."""
    if not enabled:
        return None
    http = PublicPriceHttp()
    budget = public.PriceBudget() if public_mode else None
    return LivePrices(_PriceBridge(http), clock, http.aclose, budget)


# --- recorder marks ------------------------------------------------------------------------

_RECORDER_MAX = 20
"""Most tokens a page reads recorder books for."""


_RECORDER_TTL = timedelta(seconds=30)
"""How long a page's recorder marks are reused."""


async def _read_recorder(
    path: Path,
    tokens: Sequence[str],
    markets: Mapping[str, MarketInfo],
    now: datetime,
    clock: Clock,
) -> Marks:
    """The recorder's marks of ``tokens``, its feed statuses read for the last 2 h only."""
    store = await SqliteEventStore.open_read_only(path, clock=clock)
    try:
        read = store.replay(start=now - BAND_LOOKBACK, end=now, types=[FeedStatus])
        feed = [se.event async for se in read if isinstance(se.event, FeedStatus)]
        return await stored_book_marks(store, tokens, markets, feed, now)
    finally:
        await store.close()


class App:
    """The loaded data and the JSON routes."""

    def __init__(
        self,
        cfg: WalletsConfig,
        clock: Clock,
        paper: PaperConfig | None = None,
        *,
        refresh_seconds: float = 0,
        live: LivePrices | None = None,
        public: bool = False,
    ) -> None:
        self._cfg = cfg
        self.public = public
        """Short wallet ids, no reload, the current sets only, capped queries (``handle``)."""
        self._known: tuple[weakref.ref[_Loaded], frozenset[str]] | None = None
        """The wallets a short id can stand for, per loaded state (held weakly, so a replaced
        state is freed at once)."""
        self._checked_seq: int | None = None
        """The wallets store's last seq at the last check."""
        self._refresh_seconds = refresh_seconds
        """How often ``main``'s refresher runs ``refresh_paper``; 0: never."""
        self._live = live
        self._recorder_lock = threading.Lock()
        self._recorder_marks: dict[frozenset[str], Marks] = {}
        """Recorder marks per token set, reused for ``_RECORDER_TTL``."""
        self._paper_cfg = paper
        self._strategies = (
            () if paper is None else tuple(strategy_spec(f) for f in paper.followings)
        )
        self._clock = clock
        self._data: _Loaded | None = None
        self._lock = threading.Lock()
        """Held by whatever builds a new state (load, refreshes); requests never take it."""
        self._signals_lock = threading.Lock()
        """Held across a signal replay's ``apply`` and the swap, and by Signals requests."""
        self._failed: dict[str, datetime] = {}
        """When each refresh job last failed, until it next succeeds."""

    @property
    def scorers(self) -> list[str]:
        return [f"{r.definition_id}@{r.version}" for r in self._cfg.scorers]

    def load(self) -> None:
        with self._lock:
            began = self._clock.now()
            wallets, (seen, recording) = asyncio.run(self._read_stores(_Seen(), None))
            if wallets is None:
                raise RuntimeError("the wallets store was not read")
            ledger, at = wallets
            seen = replace(seen, wallets_seq=self._checked_seq or 0, wallets_at=at)
            explorer = self._explorer(seen, ledger)
            paper = _load_paper(self._paper_cfg, self._clock)
            now = self._clock.now()
            sets_by = stored_sets(ledger.sets)
            loaded = _Loaded(ledger, explorer, recording, now, paper, sets_by, seen, now, now)
            self._data = loaded  # one assignment: a request sees the old or the new state
        _log.info(
            "loaded %d wallets, %d recorded market events, %d paper portfolios in %.1f s",
            len(explorer.wallets),
            len(seen.markets),
            0 if paper.book is None else len(paper.book[0].names),
            (self._clock.now() - began).total_seconds(),
        )

    def _explorer(self, seen: _Seen, ledger: Ledger) -> Explorer:
        gamma = None if self._live is None else self._live.cache.market
        catalog = Catalog(seen.markets, ledger.trades, ledger.positions, gamma)
        return Explorer(catalog, ledger.trades, ledger.positions, ledger.capped)

    async def _read_stores(
        self, seen: _Seen, wallets_seq: int | None
    ) -> tuple[_Wallets | None, tuple[_Seen, bool]]:
        checked = self._checked_seq
        wallets, self._checked_seq = await _read_wallets(
            self._cfg, self._clock, wallets_seq, checked
        )
        return wallets, await _read_recording(self._cfg, self._clock, seen)

    def _failure(self, what: str) -> None:
        last = self.data.refreshed_at
        _log.exception("%s failed; keeping the data of %s", what, last and last.isoformat())
        self._failed[what] = self._clock.now()

    def refresh_paper(self) -> bool:
        """Fold the paper events stored since the last read and recompute the marks.

        A failure keeps the previous state; ``False`` then.
        """
        if self._paper_cfg is None:
            return True
        with self._lock:
            data = self.data
            try:
                if data.paper.book is None:
                    paper = _load_paper(self._paper_cfg, self._clock)
                else:
                    paper = asyncio.run(_read_paper(self._paper_cfg, self._clock, data.paper))
            except Exception:
                self._failure("paper refresh")
                return False
            with self._signals_lock:
                paper = _advance_signals(data.paper, paper)
                self._data = replace(data, paper=paper, refreshed_at=self._clock.now())
            self._failed.pop("paper refresh", None)
        return True

    def refresh_stores(self) -> bool:
        """Reload the wallets store if it changed and then stayed the same for one check, and
        read the recording's new market events.

        A failure keeps the previous state; ``False`` then.
        """
        with self._lock:
            data = self.data
            try:
                found = asyncio.run(self._read_stores(data.seen, data.seen.wallets_seq))
                wallets, (seen, recording) = found
                now = self._clock.now()
                ledger, sets_by = data.ledger, data.sets
                if wallets is not None:
                    ledger, at = wallets
                    sets_by = stored_sets(ledger.sets)
                    seen = replace(seen, wallets_seq=self._checked_seq or 0, wallets_at=at)
                same = (seen.recording_seq, seen.recording_id)
                if wallets is None and same == (data.seen.recording_seq, data.seen.recording_id):
                    loaded = replace(data, seen=seen, recording=recording, checked_at=now)
                else:
                    ex = self._explorer(seen, ledger)
                    loaded = replace(
                        data,
                        ledger=ledger,
                        explorer=ex,
                        recording=recording,
                        loaded_at=now,
                        sets=sets_by,
                        seen=seen,
                        checked_at=now,
                    )
            except Exception:
                self._failure("store check")
                return False
            self._data = loaded
            self._failed.pop("store check", None)
        return True

    def _health(self) -> object:
        data = self.data
        now = self._clock.now()
        newest_set = max((s.payload.as_of for ss in data.sets.values() for s in ss), default=None)
        paper = data.paper
        # the paper run writes books more often than events: in quiet hours only books
        marks = () if paper.book is None else paper.book[1].newest.values()
        paper_at = max((t for t in (paper.newest_at, *marks) if t is not None), default=None)
        sources: list[Source] = []
        if self._paper_cfg is not None:
            hint = "Quiet markets can do this; if it lasts, check `polymake-paper run`."
            label = "paper store's newest event or open-position book"
            sources.append(Source(label, paper_at, STORE_MAX_AGE, hint))
        seen = data.seen
        rec_at = max((t for t in (seen.recording_at, seen.recording_book_at) if t), default=None)
        if self._cfg.recording_store_path is not None:
            hint = "Quiet markets can do this; if it lasts, check the recorder."
            label = "recording's newest event or book update"
            sources.append(Source(label, rec_at, STORE_MAX_AGE, hint))
        hint = "Did the daily polymake-wallets score run?"
        sources.append(Source("newest smart set (as of)", newest_set, SET_MAX_AGE, hint))

        def iso(t: datetime | None) -> str | None:
            return None if t is None else t.isoformat()

        return {
            "now": now.isoformat(),
            "loaded_at": data.loaded_at.isoformat(),
            "refreshed_at": iso(data.refreshed_at),
            "checked_at": iso(data.checked_at),
            "refresh_seconds": self._refresh_seconds,
            "stores_seconds": _STORES_EVERY if self._refresh_seconds > 0 else 0,
            "failed": [{"what": w, "at": t.isoformat()} for w, t in self._failed.items()],
            "paper": {"seq": paper.seq, "version": paper.version},
            "wallets_seq": data.seen.wallets_seq,
            "recording_seq": data.seen.recording_seq,
            "newest": {
                "paper": iso(paper_at),
                "paper_events": iso(paper.newest_at),
                "recording": iso(rec_at),
                "recording_events": iso(seen.recording_at),
                "wallets": iso(data.seen.wallets_at),
                "smart_set_as_of": iso(newest_set),
            },
            "stale": stale(now, sources),
        }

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
        if self.public and end - start > public.MAX_RANGE:
            raise BadRequest(f"at most {public.MAX_RANGE.days} days between start and end")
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
                "store": None if self.public else paper.store,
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

    def _signals(self, name: str, q: Mapping[str, str]) -> object:
        unnamed: list[str] = []
        with self._signals_lock:  # a refresh may be applying new events to the replay
            body = self._signals_view(name, q, unnamed.extend)
        self._name_rows(cast(list[Json], body["rows"]), unnamed)  # may wait: not under the lock
        return body

    def _signals_view(
        self, name: str, q: Mapping[str, str], show: Callable[[list[str]], None]
    ) -> Json:
        paper = self.data.paper
        if paper.book is None:
            raise BadRequest(paper.missing or "no paper store")
        if paper.signals is None:
            raise BadRequest(paper.signals_missing or "no signal replay")
        view = paper.signals.log.view(
            name,
            result=paper.book[0].entry_result,
            outcome=q.get("outcome", ""),
            wallet=q.get("wallet", ""),
            start=_instant(q.get("from"), end=False),
            end=_instant(q.get("to"), end=True),
            limit=_int(q.get("limit"), 500),
            everyone=q.get("orders") == "all",
            all_markets=q.get("markets") == "all",
            names=self._names,
            show=show,
        )
        if view is None:
            raise BadRequest(f"unknown strategy {name!r}")
        return {**view, "loaded_at": self.data.loaded_at.isoformat(), "replay_s": paper.replay_s}

    def _names(self, condition_id: str, token_id: str) -> tuple[str | None, str | None]:
        """A market's title and outcome name: the explorer catalog's stored ones, else Gamma's
        from the live price cache (never a slug guess)."""
        card = self.data.explorer.catalog.card(condition_id)
        title = outcome = None
        if card is not None and (card.recorded or "title" in card.fixed):
            title = card.title
        if card is not None and (card.recorded or token_id in card.fixed):
            outcome = None if (name := card.outcome_name(token_id)) == "?" else name
        m = None if self._live is None else self._live.cache.market(condition_id)
        if m is not None:
            title = title or m.question
            if outcome is None and m.outcomes is not None and token_id in m.token_ids:
                i = m.token_ids.index(token_id)
                outcome = m.outcomes[i] if i < len(m.outcomes) else None
        return title or None, outcome or None

    def _name_rows(self, rows: list[Json], condition_ids: list[str]) -> None:
        """Fetch Gamma names for the rows' markets the paper store and the recording do not
        name, then rename those rows where a stored or Gamma name is now known."""
        cards = self.data.explorer.catalog
        want = [c for c in condition_ids if (card := cards.card(c)) is None or not card.recorded]
        if self._live is None or not want:
            return
        self._show(want[:_HOT_MAX], ())
        fetched = set(want[:_HOT_MAX])
        for row in rows:
            if row["condition_id"] not in fetched:
                continue
            title, outcome = self._names(cast(str, row["condition_id"]), cast(str, row["token_id"]))
            if title is not None:
                row["title"] = title
            if outcome is not None:
                row["market_outcome"] = outcome

    # --- wallets and markets in strategy context (step W2) ------------------------------

    def _spec(self, name: str) -> StrategySpec:
        spec = next((s for s in self._strategies if s.name == name), None)
        if spec is None:
            raise BadRequest(f"unknown strategy {name!r}")
        return spec

    def _book(self) -> PaperBook | None:
        book = self.data.paper.book
        return None if book is None else book[0]

    def _held(self) -> frozenset[str]:
        book = self._book()
        return frozenset(() if book is None else book.open_tokens())

    def _show(self, markets: Collection[str], tokens: Collection[str]) -> None:
        """Hand the page's markets and tokens to the live price cache, if there is one."""
        if self._live is not None:
            # public mode never holds a request for a fetch
            wait = 0 if self.public else _VIEW_WAIT_S
            self._live.view(markets, sorted(tokens)[:_HOT_MAX], wait=wait)

    def _recorder(self, tokens: Collection[str], now: datetime) -> Marks | None:
        path = self._cfg.recording_store_path
        if path is None or not self.data.recording:
            return None
        markets = self.data.seen.tokens
        want = [t for t in sorted(tokens) if t in markets][:_RECORDER_MAX]
        if not want:
            return None
        key = frozenset(want)
        with self._recorder_lock:
            self._recorder_marks = {
                k: v for k, v in self._recorder_marks.items() if now - v.as_of <= _RECORDER_TTL
            }
            if (cached := self._recorder_marks.get(key)) is not None:
                return cached
        try:
            marks = asyncio.run(_read_recorder(path, want, markets, now, self._clock))
        except Exception:
            _log.exception("recorder books not readable")
            return None
        with self._recorder_lock:
            self._recorder_marks[key] = marks
        return marks

    def _quote(self, tokens: Collection[str]) -> Quote:
        """Prices for these tokens: paper marks, fresh recorder books, then the live cache."""
        now = self._clock.now()
        paper = self.data.paper.book
        marks = None if paper is None else paper[1]
        held = self._held()
        recorder = self._recorder([t for t in tokens if t not in held], now)
        cache = None if self._live is None else self._live.cache

        def quote(token_id: str) -> Price:
            return resolve(
                token_id, now=now, paper=marks, recorder=recorder, held=held, cache=cache
            )

        return quote

    def _strategy_wallets(self, name: str, q: Mapping[str, str]) -> object:
        spec = self._spec(name)
        paper = self.data.paper
        if paper.book is None:
            raise BadRequest(paper.missing or "no paper store")
        start, end = self._window(q)
        rows = strategy_wallets(self.data.explorer, paper.book[0], paper.sets, spec, start, end)
        return {
            "name": spec.name,
            "title": spec.title,
            "max_rank": spec.max_rank,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "wallets": rows,
        }

    def _context(self, name: str, wallet: str | None = None) -> Json:
        """The strategy a wallet or market page was opened from; ``BadRequest`` if unknown or,
        for a wallet, if the strategy neither follows nor signalled it."""
        spec = self._spec(name)
        book = self._book()
        sets = self.data.paper.sets
        out: Json = {"name": spec.name, "title": spec.title}
        if wallet is not None:
            mine = next(r for r in wallet_strategies(wallet, sets, [spec]))
            signalled = book is not None and wallet in book.signal_counts(spec.name)
            if not mine["included"] and not signalled:
                raise BadRequest(f"wallet {wallet} is not followed by strategy {name!r}")
            out |= {"rank": mine["rank"], "included": mine["included"]}
        return out

    def _wallet(self, q: Mapping[str, str]) -> object:
        ex = self.data.explorer
        wallet = q.get("wallet", "").lower()
        if wallet not in ex.wallets:
            raise BadRequest(f"unknown wallet {wallet}")
        context = self._context(q["strategy"], wallet) if q.get("strategy") else None
        start, end = self._window(q)
        bets = ex.bets(wallet, start, end)
        pending = {b.token_id for b in bets if self._pending(b.condition_id)}
        self._show({b.condition_id for b in bets}, pending)
        detail = ex.wallet_detail(wallet, start, end, self._quote(pending))
        picked = self._label(q)
        ranks: dict[str, object] = {}
        for label in self.scorers:
            s = self.smart(label, q.get("set", "") if label == picked else "")
            ranks[label] = {
                "rank": rank_in(s, wallet),
                "as_of": None if s is None else s.payload.as_of.isoformat(),
            }
        book = self._book()
        copies = {} if book is None else copied_by(book, wallet)
        for bet in cast(list[Json], detail["bets"]):
            bet["copied_by"] = copies.get(cast(str, bet["token_id"]), [])
        return {
            **detail,
            "ranks": ranks,
            "strategies": wallet_strategies(wallet, self.data.paper.sets, self._strategies),
            "context": context,
        }

    def _pending(self, condition_id: str) -> bool:
        card = self.data.explorer.catalog.card(condition_id)
        return card is not None and card.winner is None

    def _market(self, q: Mapping[str, str]) -> object:
        data = self.data
        cid = q.get("cid", "")
        card = data.explorer.catalog.card(cid)
        if card is None:
            raise BadRequest("unknown market")
        start, end = self._window(q)
        context = self._context(q["strategy"]) if q.get("strategy") else None
        picked = (
            followed(self._spec(q["strategy"]), data.paper.sets)
            if context is not None
            else self._picked(q)
        )
        tokens = [t for t, _ in card.outcomes]
        self._show([cid], tokens if card.winner is None else [])
        card = data.explorer.catalog.card(cid) or card  # Gamma may add the other outcomes
        if card.winner is None and len(card.outcomes) > len(tokens):
            tokens = [t for t, _ in card.outcomes]
            self._show([cid], tokens)
        quote = self._quote(tokens if card.winner is None else [])
        detail = data.explorer.market_detail(cid, picked, start, end, quote)
        if detail is None:
            raise BadRequest("unknown market")
        paper = data.paper.book
        held: list[Json] = [] if paper is None else paper[0].on_market(cid, paper[1])
        titles = {s.name: s.title for s in self._strategies}
        for entry in held:
            entry["title"] = titles.get(cast(str, entry["portfolio"]))
            for pos in cast(list[Json], entry["positions"]):
                pos["price"] = price_json(quote(cast(str, pos["token_id"])))
        return {**detail, "paper": held, "context": context}

    def handle(self, path: str, q: Mapping[str, str]) -> object:
        """The JSON body for a GET on ``path``; ``KeyError`` for an unknown route."""
        if not self.public:
            return self._route(path, q)
        before = self.data
        try:
            body = self._route(path, public.query(q, self._resolve))
        except (BadRequest, public.Ambiguous) as e:
            hidden = self._hidden(before, self.data)
            raise BadRequest(cast(str, public.scrub(str(e), hidden))) from None
        # a refresh may swap the state mid-request: hide what either state could have shown
        return public.scrub(body, self._hidden(before, self.data), rows=public.ROWS)

    def _resolve(self, wallet: str) -> str:
        data = self.data
        known = self._known
        if known is None or known[0]() is not data:
            sets = (*(s for ss in data.sets.values() for s in ss), *data.paper.sets)
            wallets = data.explorer.wallets | {w.wallet for s in sets for w in s.payload.wallets}
            known = self._known = (weakref.ref(data), wallets)
        return public.resolve(wallet, known[1])

    def _hidden(self, *states: _Loaded) -> dict[str, str]:
        """Local texts public mode never shows: why the paper data is missing (it can name
        files or quote an exception), then the configured paths."""
        hidden: dict[str, str] = {}
        for data in states:
            if data.paper.missing:
                hidden[data.paper.missing] = "no paper data in this snapshot"
            if data.paper.signals_missing:
                hidden[data.paper.signals_missing] = "no signal replay in this snapshot"
        paths = [self._cfg.store_path, self._cfg.recording_store_path]
        if self._paper_cfg is not None:
            cfg = self._paper_cfg
            paths += [cfg.store_path, cfg.kill_path, cfg.wallets_config]
        hidden |= {str(p): "(hidden)" for p in paths if p is not None}
        return hidden

    def _route(self, path: str, q: Mapping[str, str]) -> object:
        if path == "/api/health":
            return self._health()
        name, sub, tail = path.removeprefix("/api/strategy/").rpartition("/")
        if path.startswith("/api/strategy/") and sub and tail == "signals":
            return self._signals(unquote(name), q)
        if path == "/api/strategies":
            return self._strategy(None)
        if path.startswith("/api/strategy/") and path.endswith("/wallets"):
            name = path.removeprefix("/api/strategy/").removesuffix("/wallets")
            return self._strategy_wallets(unquote(name), q)
        if path.startswith("/api/strategy/"):
            return self._strategy(unquote(path.removeprefix("/api/strategy/")))
        if path == "/api/paper":
            return self._paper(q.get("portfolio", ""))
        if path.startswith("/api/paper/"):
            return self._paper(unquote(path.removeprefix("/api/paper/")))
        ex = self.data.explorer
        if path == "/api/meta":
            span = ex.trade_span
            keep = 1 if self.public else None  # public mode uses the current sets only
            return {
                "scorers": self.scorers,
                "sets": {
                    label: [set_json(s) for s in self.data.sets.get(label, ())[:keep]]
                    for label in self.scorers
                },
                "public": self.public,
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
            return self._wallet(q)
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
            return self._market(q)
        raise KeyError(path)


def _date(text: str | None, default: date) -> date:
    if not text:
        return default
    try:
        return date.fromisoformat(text)
    except ValueError as e:
        raise BadRequest(f"bad date {text!r}") from e


def _instant(text: str | None, *, end: bool) -> datetime | None:
    """A date (its midnight UTC, the next one for an ``end``) or an ISO time (UTC if naive)."""
    if not text:
        return None
    try:
        if len(text) == 10:
            return _midnight(date.fromisoformat(text)) + (_DAY if end else timedelta(0))
        at = datetime.fromisoformat(text)
    except ValueError as e:
        raise BadRequest(f"bad time {text!r}") from e
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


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


_PUBLIC_TIMEOUT_S = 15.0
_PUBLIC_CONCURRENT = 8
_PUBLIC_CACHE = "public, max-age=30"


class _Handler(BaseHTTPRequestHandler):
    @property
    def _server(self) -> _Server:
        if not isinstance(self.server, _Server):
            raise TypeError("handler served by an unexpected server")
        return self.server

    @property
    def _app(self) -> App:
        return self._server.app

    def setup(self) -> None:
        super().setup()
        if self._server.app.public:  # a slow client cannot hold a thread for long
            self.connection.settimeout(_PUBLIC_TIMEOUT_S)

    def version_string(self) -> str:
        return "explorer" if self._app.public else super().version_string()

    def _send(self, status: int, body: bytes, content_type: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        for name, value in self._server.public_headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: object, cache: str = "no-store") -> None:
        self._send(status, json.dumps(payload).encode(), "application/json", cache)

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            page = self._server.page or _PAGE.read_bytes()
            self._send(200, page, "text/html; charset=utf-8")
            return
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        gate = self._server.gate
        if gate is None:
            self._get(url.path, q)
            return
        with gate.slot() as ok:
            if ok:
                self._get(url.path, q)
            else:
                self._json(503, {"error": "busy, try again shortly"})

    def _get(self, path: str, q: Mapping[str, str]) -> None:
        try:
            body = self._app.handle(path, q)
        except KeyError:
            self._json(404, {"error": f"no route {path}"})
        except BadRequest as e:
            self._json(400, {"error": str(e)})
        except Exception:
            _log.exception("GET %s failed", self.path)
            self._json(500, {"error": "internal error, see the server log"})
        else:
            self._json(200, body, _PUBLIC_CACHE if self._app.public else "no-store")

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/reload" or self._app.public:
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
        # public mode serves the page read once, so its CSP hash matches what is sent
        self.page = _PAGE.read_bytes() if app.public else None
        self.public_headers = public.headers(self.page.decode()) if self.page else {}
        self.gate = public.Gate(_PUBLIC_CONCURRENT) if app.public else None

    def handle_error(self, request: Any, client_address: Any) -> None:
        """One line, not a traceback, for a client (or the proxy) that left mid-request."""
        error = sys.exc_info()[1]
        if isinstance(error, ConnectionError | TimeoutError):
            _log.info("client disconnected before its reply was sent (%s)", type(error).__name__)
        else:
            _log.error("request failed", exc_info=error)


_STORES_EVERY = 600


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
    parser.add_argument(
        "--refresh-seconds",
        type=float,
        default=60,
        metavar="S",
        help="fold new paper events and recompute marks every S seconds, and check the wallets "
        f"and recording stores every {_STORES_EVERY // 60} min; 0 turns both off (data as loaded)",
    )
    parser.add_argument(
        "--no-live-prices",
        dest="live_prices",
        action="store_false",
        help="no Polymarket price requests: prices come from the paper and recorder books only",
    )
    parser.add_argument(
        "--public",
        action="store_true",
        help="safe to put behind a public proxy: short wallet ids, no reload, the current "
        "stored sets only, capped queries, no local paths",
    )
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
    clock = SystemClock()
    live = build_live(args.live_prices, clock, public_mode=args.public)
    try:
        if live is not None:
            live.start()
        app = App(
            cfg, clock, paper, refresh_seconds=args.refresh_seconds, live=live, public=args.public
        )
        app.load()
        jobs = [(args.refresh_seconds, app.refresh_paper), (_STORES_EVERY, app.refresh_stores)]
        refresher = Refresher(jobs if args.refresh_seconds > 0 else [])
        with _Server(args.port, app) as server:
            _log.info("explorer at http://%s:%d (Ctrl-C to stop)", HOST, args.port)
            if args.public:
                _log.info(
                    "public mode: short wallet ids, reload off, current stored sets only, "
                    "capped queries, no local paths in responses"
                )
            refresher.start()
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                _log.info("stopped")
            finally:
                refresher.stop()
        return 0
    except Exception:
        _log.exception("polymake-explorer failed")
        return 1
    finally:
        if live is not None:
            live.stop()
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
