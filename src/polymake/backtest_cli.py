"""The ``polymake-backtest`` command: a one-shot composition root (plans phase3-signals B3,
phase4-paper B1).

Each smart wallet's orders are seen ``delay`` seconds late and replayed through the paper
flow (signal engine, strategy, risk gate, gated OMS over the simulated venue, watchers driven
by synthetic ticks), once per delay and following, each following with its own portfolio;
the report and the funnel are printed and the ledger optionally written to a CSV file. The
default window end is the earlier of the recording's last event and the last wallets fetch:
wallet trades after that fetch are not in the store. Without a ``[risk]`` table the limits
never bind (a portfolio that loses its whole bankroll still stops: limits scale with
equity), so ``fixed@1`` results match the Phase 3 flow. The kill switch is always off and the
OMS charges no fees (the report applies its own fee models).

Both stores are opened read-only and nothing is written to either. Smart sets are scored
in memory at each UTC midnight, on the wallets history cut there (PD11). Fills see only
recorded band books from before their own time, with the recorder alive, and no book older
than 29 days is read (``NoQuote("retention")``; the recorder keeps 30 days). This top-level
module is the only backtest code that imports ``store/``, ``wallets/`` and other components
(hard rule 4). It reads no environment and the config has no credential fields. Exit codes:
0 ok, 1 on failure, 2 for a config error (then no store is opened).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic
from uuid import UUID

from polymake._cli import ConfigError, SystemClock, configure_stderr_logging, load_model
from polymake.backtest.config import BacktestConfig, BacktestRisk, Ref
from polymake.backtest.replay import SimClock, orders_seen, run, ticks
from polymake.backtest.report import (
    ExitStatus,
    RunCounts,
    RunResult,
    format_report,
    funnel,
    ledger,
    summarise,
    unsent_exits,
    write_ledger_csv,
)
from polymake.contracts.clock import Clock
from polymake.contracts.plugins import PluginRef
from polymake.contracts.venue import NoQuote, Quote
from polymake.events.base import EventBase
from polymake.events.book import BAND_LOOKBACK
from polymake.events.feed import FeedStatus
from polymake.events.market import MarketDiscovered, MarketIndex, MarketLifecycleChanged
from polymake.events.signal import WalletTradeSeen
from polymake.events.wallet import (
    ClosesResolved,
    SmartWalletSet,
    WalletPositionsFetched,
    WalletTrade,
    WalletTradesFetched,
)
from polymake.execution.oms import Oms
from polymake.execution.venues.simulated import SimulatedVenue, quote_from
from polymake.risk.config import PortfolioRisk, RiskLimits
from polymake.risk.gate import RiskGate
from polymake.signals.engine import Following, SignalEngine
from polymake.signals.rules import REGISTRY as RULES
from polymake.store.sqlite import SqliteEventStore
from polymake.strategy import REGISTRY as STRATEGIES
from polymake.strategy.engine import StrategyEngine
from polymake.wallets.config import WalletsConfig
from polymake.wallets.history import History, fold
from polymake.wallets.score import score_all
from polymake.wallets.scorers import REGISTRY as SCORERS
from polymake.wallets_cli import MAX_BOOK_AGE, bands_before, latest_event_before
from polymake.wallets_cli import load_config as load_wallets_config
from polymake.watchers.engine import WatcherEngine

__all__ = [
    "LIMITS_OFF",
    "Job",
    "RecordedQuoteSource",
    "SingleRun",
    "load_job",
    "main",
    "portfolio_risk",
    "replay_following",
    "smart_sets",
]

_log = logging.getLogger(__name__)

_DAY = timedelta(days=1)
_LAST_EVENT_PROBES = (timedelta(hours=1), _DAY, None)
"""Look-backs from ``now`` tried in turn for the store's last event (``None``: everything)."""
_UNBOUND = Decimal(10**6)
LIMITS_OFF = RiskLimits(
    per_market=_UNBOUND, per_sport=_UNBOUND, total=_UNBOUND, max_open=10**9, daily_loss=Decimal(1)
)
"""Without a ``[risk]`` table (``daily_loss`` 0 would block every entry)."""


@dataclass(frozen=True)
class Job:
    cfg: BacktestConfig
    wallets: WalletsConfig
    followings: tuple[tuple[str, Following], ...]
    """``(name, following)`` in config order."""
    scorers: tuple[PluginRef, ...]
    strategy: PluginRef
    risk: PortfolioRisk
    """Every following's portfolio: its bankroll feeds both the strategy and the gate."""


def load_job(path: Path) -> Job:
    """Load the config, check every ref against its registry and load the wallets config.

    Opens no store; every problem raises ``ConfigError``.
    """
    cfg = load_model(path, BacktestConfig)
    for f in cfg.followings:
        if (f.rule.definition_id, f.rule.version) not in RULES:
            raise ConfigError(f"{path}: {f.name}: unknown signal rule {_label(f.rule)}")
        if (f.set.definition_id, f.set.version) not in SCORERS:
            raise ConfigError(f"{path}: {f.name}: unknown wallet scorer {_label(f.set)}")
    if (cfg.strategy.definition_id, cfg.strategy.version) not in STRATEGIES:
        raise ConfigError(f"{path}: unknown strategy {_label(cfg.strategy)}")
    wallets = load_wallets_config(cfg.wallets_config)
    if wallets.store_path.resolve() == cfg.recording_store_path.resolve():
        raise ConfigError(f"{path}: recording_store_path is the wallets store")
    followings = tuple(
        (
            f.name,
            Following(
                rule=PluginRef(kind="signal_rule", **f.rule.model_dump()),
                set_key=(f.set.definition_id, f.set.version),
                max_rank=f.max_rank,
                name=f.name,
            ),
        )
        for f in cfg.followings
    )
    keys = dict.fromkeys(f.set_key for _, f in followings)
    scorers = tuple(PluginRef(kind="wallet_scorer", definition_id=d, version=v) for d, v in keys)
    strategy = PluginRef(kind="strategy", **cfg.strategy.model_dump())
    return Job(cfg, wallets, followings, scorers, strategy, portfolio_risk(cfg.risk))


def portfolio_risk(table: BacktestRisk | None) -> PortfolioRisk:
    if table is None:
        return PortfolioRisk(limits=LIMITS_OFF)
    limits = table.model_dump(exclude={"bankroll"}, exclude_none=True)
    return PortfolioRisk(bankroll=table.bankroll, limits=RiskLimits.model_validate(limits))


def _label(ref: Ref) -> str:
    return f"{ref.definition_id}@{ref.version}"


def smart_sets(
    history: History,
    wallets: WalletsConfig,
    scorers: Sequence[PluginRef],
    *,
    start: datetime,
    end: datetime,
) -> list[SmartWalletSet]:
    """One set per scorer at each UTC midnight from the day before ``start`` until ``end``,
    each with ``ts == as_of``; nothing is stored."""
    cfg = wallets.model_copy(update={"scorers": tuple(scorers)})
    as_of = datetime.combine((start - _DAY).date(), time(), tzinfo=UTC)
    sets: list[SmartWalletSet] = []
    while as_of < end:
        sets += score_all(history, cfg, as_of=as_of, clock=SimClock(as_of))
        as_of += _DAY
    return sets


class RecordedQuoteSource:
    """``QuoteSource`` over the read-only recording store, cached per ``(token, at)``.

    ``feed`` is every recorded ``FeedStatus`` in ``ts`` order; ``markets`` gives each
    token's binary sibling.
    """

    def __init__(
        self,
        rec: SqliteEventStore,
        markets: MarketIndex,
        feed: Sequence[FeedStatus],
        *,
        now: datetime,
    ) -> None:
        self._rec = rec
        self._markets = markets
        self._feed = list(feed)
        self._feed_ts = [f.ts for f in self._feed]
        self._oldest = now - MAX_BOOK_AGE
        self._quotes: dict[tuple[str, datetime], Quote | NoQuote] = {}
        self._latest: dict[datetime, datetime | None] = {}

    async def quote(self, token_id: str, at: datetime) -> Quote | NoQuote:
        key = (token_id, at)
        if key not in self._quotes:
            self._quotes[key] = await self._read(token_id, at)
        return self._quotes[key]

    async def _read(self, token_id: str, at: datetime) -> Quote | NoQuote:
        if at < self._oldest:
            return NoQuote("retention")
        if at not in self._latest:
            self._latest[at] = await latest_event_before(self._rec, at)
        ctx = self._markets.token(token_id)
        token_ids = (token_id,) if ctx is None else ctx.token_ids
        own, sibling, alive = await bands_before(
            self._rec, token_id, token_ids, at, latest_event=self._latest[at]
        )
        lo = bisect_left(self._feed_ts, at - BAND_LOOKBACK)
        hi = bisect_left(self._feed_ts, at)
        return quote_from(
            own, sibling, at=at, feed_events=self._feed[lo:hi], recorder_alive_at=alive
        )


async def _read_history(path: Path, clock: Clock) -> tuple[History, datetime | None]:
    """The folded history and the newest ``WalletTradesFetched`` ``ts`` (the last fetch)."""
    _log.info("wallets store %s (read-only)", path)
    store = await SqliteEventStore.open_read_only(path, clock=clock)
    try:
        types = [WalletPositionsFetched, WalletTradesFetched, ClosesResolved]
        events = [se.event async for se in store.replay(types=types)]
    finally:
        await store.close()
    fetches = [e.ts for e in events if isinstance(e, WalletTradesFetched)]
    return fold(events), max(fetches, default=None)


async def _first_event_at(rec: SqliteEventStore) -> datetime | None:
    async for se in rec.replay(batch_size=1):
        return se.event.ts
    return None


async def _last_event_at(rec: SqliteEventStore, now: datetime) -> datetime | None:
    """Reads only the recent tail when the recorder is running (the store has no reverse read)."""
    for back in _LAST_EVENT_PROBES:
        last: datetime | None = None
        async for se in rec.replay(start=None if back is None else now - back):
            last = se.event.ts
        if last is not None:
            return last
    return None


def _default_end(rec_last: datetime | None, last_fetch: datetime | None) -> datetime | None:
    """The earlier of the two: wallet trades stop at the last fetch."""
    bounds = [b for b in (rec_last, last_fetch) if b is not None]
    return min(bounds, default=None)


def _off() -> bool:
    return False


def _exit_status(quote: Quote | NoQuote) -> ExitStatus:
    """What the venue would have answered a sell at any price (``missing``: it would have
    filled, so the watcher held the position for another reason, e.g. a resolution)."""
    if isinstance(quote, NoQuote):
        return quote.reason
    return "missing" if quote.bids else "no_liquidity"


async def _one_run(
    name: str,
    following: Following,
    delay_s: int,
    inputs: Sequence[EventBase],
    orders: Sequence[WalletTradeSeen],
    *,
    job: Job,
    quotes: RecordedQuoteSource,
    start: datetime,
) -> RunResult:
    engine = SignalEngine([following])
    strategy = StrategyEngine(
        job.strategy, bankrolls={name: job.risk.bankroll}, schedule_exits=False
    )
    gate = RiskGate({name: job.risk}, default=job.risk, kill_switch=_off)
    clock = SimClock(start)
    oms = Oms(SimulatedVenue(quotes, clock), gated=True)
    watchers = WatcherEngine(quotes, kill_switch=_off)
    handlers = [engine, strategy, gate, oms, watchers]
    events = await run([*inputs, *orders], handlers, clock=clock)
    unsent: dict[UUID, ExitStatus] = {
        u.entry_intent_id: _exit_status(await quotes.quote(u.token_id, u.at))
        for u in unsent_exits(events)
    }
    counts = RunCounts(
        orders_seen=len(orders),
        engine=engine.counts[following],
        strategy=strategy.counts,
        risk=gate.counts,
        watchers=watchers.counts,
    )
    _log.info(
        "%s %ds: %d orders, %s, risk %s, watchers %s",
        name,
        delay_s,
        len(orders),
        dict(engine.counts[following]),
        dict(gate.counts),
        dict(watchers.counts),
    )
    return RunResult(
        following=name, delay_s=delay_s, events=events, counts=counts, unsent_exits=unsent
    )


@dataclass(frozen=True)
class _Prepared:
    """Everything one replay needs, read once from both stores."""

    start: datetime
    end: datetime
    rec_last: datetime | None
    trades: Mapping[str, Sequence[WalletTrade]]
    markets: MarketIndex
    quotes: RecordedQuoteSource
    inputs: Sequence[EventBase]


async def _prepare(
    job: Job,
    rec: SqliteEventStore,
    history: History,
    last_fetch: datetime | None,
    now: datetime,
) -> _Prepared | None:
    """The window, smart sets, trades, quotes and inputs; ``None`` for an empty window."""
    market_types = [MarketDiscovered, MarketLifecycleChanged]
    market_events = [se.event async for se in rec.replay(types=market_types)]
    feed = [
        se.event async for se in rec.replay(types=[FeedStatus]) if isinstance(se.event, FeedStatus)
    ]
    rec_last = await _last_event_at(rec, now)
    start = job.cfg.start or await _first_event_at(rec)
    end = job.cfg.end or _default_end(rec_last, last_fetch)
    _log.info(
        "window [%s, %s); recording's last event %s, last wallets fetch %s",
        start,
        end,
        rec_last,
        last_fetch,
    )
    if start is None or end is None or start >= end:
        _log.error("empty window: start %s, end %s", start, end)
        return None
    if last_fetch is not None and end > last_fetch:
        _log.warning(
            "end %s is after the last wallets fetch: orders after %s are missing",
            end,
            last_fetch,
        )
    sets = smart_sets(history, job.wallets, job.scorers, start=start, end=end)
    smart = sorted({w.wallet for s in sets for w in s.payload.wallets})
    trades: Mapping[str, Sequence[WalletTrade]] = {
        w: history.trades[w] for w in smart if w in history.trades
    }
    _log.info("%d sets, %d smart wallets, %d with trades", len(sets), len(smart), len(trades))
    markets = MarketIndex()
    for e in market_events:
        markets.apply(e)
    quotes = RecordedQuoteSource(rec, markets, feed, now=now)
    every = timedelta(seconds=job.cfg.tick_seconds)
    clock_ticks = ticks(market_events, start=start, end=end, every=every)
    inputs: list[EventBase] = [*sets, *market_events, *clock_ticks]
    return _Prepared(start, end, rec_last, trades, markets, quotes, inputs)


@dataclass(frozen=True)
class SingleRun:
    result: RunResult
    markets: MarketIndex
    """The final market state (outcomes included)."""
    start: datetime
    end: datetime


async def replay_following(
    job: Job,
    name: str,
    delay_s: int,
    *,
    history: History,
    last_fetch: datetime | None,
    clock: Clock,
) -> SingleRun | None:
    """One configured following at one delay, exactly as the command runs it (same window,
    smart sets, ticks and flow); the recording store is opened read-only. ``None`` for an
    empty window."""
    following = dict(job.followings)[name]
    rec = await SqliteEventStore.open_read_only(job.cfg.recording_store_path, clock=clock)
    try:
        prep = await _prepare(job, rec, history, last_fetch, clock.now())
        if prep is None:
            return None
        delay = timedelta(seconds=delay_s)
        orders = orders_seen(prep.trades, delay=delay, start=prep.start, end=prep.end)
        result = await _one_run(
            name,
            following,
            delay_s,
            prep.inputs,
            orders,
            job=job,
            quotes=prep.quotes,
            start=prep.start,
        )
    finally:
        await rec.close()
    return SingleRun(result, prep.markets, prep.start, prep.end)


async def _backtest(job: Job, *, clock: Clock) -> int:
    began = monotonic()
    now = clock.now()
    history, last_fetch = await _read_history(job.wallets.store_path, clock)
    rec_path = job.cfg.recording_store_path
    _log.info("recording store %s (read-only)", rec_path)
    rec = await SqliteEventStore.open_read_only(rec_path, clock=clock)
    try:
        prep = await _prepare(job, rec, history, last_fetch, now)
        if prep is None:
            return 1
        results: list[RunResult] = []
        for delay_s in job.cfg.delays:
            delay = timedelta(seconds=delay_s)
            orders = orders_seen(prep.trades, delay=delay, start=prep.start, end=prep.end)
            for name, following in job.followings:
                results.append(
                    await _one_run(
                        name,
                        following,
                        delay_s,
                        prep.inputs,
                        orders,
                        job=job,
                        quotes=prep.quotes,
                        start=prep.start,
                    )
                )
    finally:
        await rec.close()
    rows = [row for r in results for row in ledger(r, prep.markets)]
    if prep.rec_last is not None:
        pending = sum(1 for r in rows if r.exit_at is not None and r.exit_at > prep.rec_last)
        _log.info("%d pending exits, game not played yet in the recording", pending)
    print(format_report(summarise(rows), [funnel(r) for r in results]), end="")
    if job.cfg.csv is not None:
        write_ledger_csv(rows, job.cfg.csv)
        _log.info("ledger: %d rows to %s", len(rows), job.cfg.csv)
    _log.info("done in %.1f s", monotonic() - began)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymake-backtest", description="Phase 3 smart-money backtest (read-only)."
    )
    parser.add_argument("--config", type=Path, metavar="PATH", required=True)
    return parser


def main(argv: Sequence[str] | None = None, *, clock: Clock | None = None) -> int:
    """The ``polymake-backtest`` command; ``clock`` gives ``now`` for book retention and
    the default end of the window."""
    args = _parser().parse_args(argv)
    try:
        job = load_job(args.config)
    except ConfigError as e:
        print(f"polymake-backtest: {e}", file=sys.stderr)
        return 2
    teardown = configure_stderr_logging()
    try:
        return asyncio.run(_backtest(job, clock=SystemClock() if clock is None else clock))
    except Exception:
        _log.exception("polymake-backtest failed")
        return 1
    finally:
        teardown()


if __name__ == "__main__":
    raise SystemExit(main())
