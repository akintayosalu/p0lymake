"""S13: market data service (plan docs/plans/phase1-marketdata.md, S13, MD1-MD4, MD11, MD12).

Interface under test (``polymake.marketdata.service``), assumed from the plan:

- ``MarketDataService(bus, clock, cfg, transport, *, universe=None, sleep=, rng=, run_id=)``
  with ``async start()``, ``async stop()`` and a ``stats: MarketDataStats`` attribute.
- ``start()`` subscribes with ``name="marketdata.universe"``, policy ``BLOCK``, and the two
  discovery event types; ``stop()`` closes that subscription.
- Connection ids are ``s{shard}.c{n}``; shards open in ascending id.
- Rate log (criterion 14): one INFO record on ``polymake.marketdata.service`` per hour of the
  injected ``sleep``/clock, listing ``<type>=<count>``; the CRITICAL line contains the detail.

``VTime`` (tests/marketdata/fakes.py) is clock and sleep; ``auto=False`` so every sleep waits
for ``advance``. ``FakeBus`` (tests/marketdata/fake_bus.py) records publishes.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import re
from collections import Counter
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from polymake.bus.inprocess import InProcessBus
from polymake.contracts import BackpressurePolicy, BusClosedError
from polymake.events import (
    Component,
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
    MarketDiscovered,
    MarketInfo,
    MarketLifecycleChanged,
    ResolutionKind,
)
from polymake.events.book import BandDelta, BandSnapshot
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.service import MarketDataService
from polymake.marketdata.universe import Universe, rehydrate_universe

from ..conftest import FixedClock, t
from ._universe_helpers import discovered, info, lifecycle
from .fake_bus import FakeBus
from .fakes import (
    AwaitSend,
    Close,
    Recv,
    ScriptedConnection,
    ScriptedWsTransport,
    Step,
    VTime,
    Wait,
)
from .ws_helpers import CAVS, HEAT, recv_data

RUN_ID = UUID(int=13)
K = FeedStatusKind
SRC = Path(__file__).resolve().parents[2] / "src" / "polymake" / "marketdata" / "service.py"
OPEN: list[Step] = [AwaitSend(lambda s: s != "PING")]
"""A script that waits for the opening frame, then stays silent."""


def tokens(m: MarketInfo) -> tuple[str, str]:
    a, b = (o.token_id for o in m.outcomes)
    return a, b


def uni(*markets: MarketInfo) -> Universe:
    events: list[Any] = []
    for m in markets:
        events += watching(m)
    return rehydrate_universe(events)


def watching(m: MarketInfo) -> list[Any]:
    return [
        discovered(m),
        lifecycle(m.market_id, from_state=None, to_state="discovered"),
        lifecycle(m.market_id, from_state="discovered", to_state="watching"),
    ]


def ops(conn: ScriptedConnection) -> list[tuple[str, frozenset[str]]]:
    """Sent frames as (operation, token ids); the opening frame is ``"open"``."""
    out: list[tuple[str, frozenset[str]]] = []
    for text in conn.sent:
        if text == "PING":
            continue
        o = cast("dict[str, Any]", json.loads(text))
        op = "open" if o.get("type") == "market" else str(o["operation"])
        out.append((op, frozenset(cast("list[str]", o["assets_ids"]))))
    return out


def wire_tokens(transport: ScriptedWsTransport) -> set[str]:
    """Tokens on the wire: opened or subscribed, minus unsubscribed, over all connections."""
    live: set[str] = set()
    for conn in transport.conns:
        for op, toks in ops(conn):
            live = live - toks if op == "unsubscribe" else live | toks
    return live


@dataclass
class Rig:
    svc: MarketDataService
    bus: FakeBus
    vt: VTime
    transport: ScriptedWsTransport
    cfg: MarketDataConfig
    events: list[Any] = field(default_factory=lambda: list[Any]())

    async def start(self) -> None:
        await asyncio.wait_for(self.svc.start(), 2)
        await self.vt.settle()

    async def feed(self, *events: Any) -> None:
        for e in events:
            self.bus.feed(e)
        await self.vt.settle()

    def statuses(self, *kinds: FeedStatusKind) -> list[FeedStatusPayload]:
        out = [e.payload for e in self.bus.published if isinstance(e, FeedStatus)]
        return [p for p in out if not kinds or p.kind in kinds]

    def subscribed(self) -> set[str]:
        return wire_tokens(self.transport)


@contextlib.asynccontextmanager
async def service(
    scripts: Sequence[Sequence[Step]],
    *markets: MarketInfo,
    cfg: MarketDataConfig | None = None,
    clock: FixedClock | None = None,
) -> AsyncGenerator[Rig]:
    the_cfg = cfg or MarketDataConfig()
    vt = VTime()
    vt.auto = False
    bus = FakeBus()
    transport = ScriptedWsTransport(scripts, vt)
    svc = MarketDataService(
        bus.as_bus(),
        clock or vt,
        the_cfg,
        transport,
        universe=uni(*markets) if markets else None,
        sleep=vt.sleep,
        rng=lambda: 0.5,
        run_id=RUN_ID,
    )
    rig = Rig(svc, bus, vt, transport, the_cfg)
    try:
        yield rig
    finally:
        with contextlib.suppress(BusClosedError):
            await asyncio.wait_for(svc.stop(), 2)


def bad_book(token: str) -> str:
    """A book whose only bid is out of range: a parse error for the token."""
    return json.dumps(
        {
            "market": "0xc-m1",
            "asset_id": token,
            "timestamp": "1795983219481",
            "hash": "b0246412b564a4f377338d6e287352146e5875aa",
            "bids": [{"price": "1.5", "size": "10"}],
            "asks": [{"price": "0.51", "size": "100"}],
            "event_type": "book",
        }
    )


def small_cfg(**kw: Any) -> MarketDataConfig:
    return MarketDataConfig(max_tokens_per_connection=4, max_tokens_per_frame=4, **kw)


def m(n: int, **kw: Any) -> MarketInfo:
    return info(f"m{n}", game_id=str(n), **kw)


# --- 1, 2 ---------------------------------------------------------------------------------


async def test_c1_started_first_once_and_double_start_raises() -> None:
    async with service([OPEN], m(1)) as r:
        await r.start()
        first = r.bus.published[0]
        assert isinstance(first, FeedStatus)
        assert (first.payload.kind, first.payload.run_id) == (K.STARTED, RUN_ID)
        assert len(r.statuses(K.STARTED)) == 1
        (sub,) = r.bus.subs
        assert sub.name == "marketdata.universe"
        assert sub.policy is BackpressurePolicy.BLOCK
        assert set(sub.types) == {MarketDiscovered, MarketLifecycleChanged}
        with pytest.raises(RuntimeError):
            await r.svc.start()


async def test_c2_hydrated_universe_opens_one_connection_with_all_tokens() -> None:
    async with service([OPEN], m(1), m(2)) as r:
        await r.start()
        want = frozenset((*tokens(m(1)), *tokens(m(2))))
        assert len(r.transport.conns) == 1
        assert ops(r.transport.conns[0]) == [("open", want)]
        (connected,) = r.statuses(K.CONNECTED)
        assert set(connected.token_ids) == want


# --- 3, 4 ---------------------------------------------------------------------------------


async def test_c3_new_market_on_bus_subscribes_on_existing_connection() -> None:
    async with service([OPEN], m(1), m(2)) as r:
        await r.start()
        await r.feed(*watching(m(3)))
        assert len(r.transport.conns) == 1
        assert ops(r.transport.conns[0])[1:] == [("subscribe", frozenset(tokens(m(3))))]
        (sub,) = r.statuses(K.SUBSCRIBED)
        assert sub.token_ids == tuple(sorted(tokens(m(3))))


async def test_c4_suspend_resume_and_resolve_for_one_market() -> None:
    m3 = m(3)
    toks = frozenset(tokens(m3))
    async with service([OPEN], m(1), m(2)) as r:
        await r.start()
        await r.feed(*watching(m3))
        await r.feed(
            lifecycle("m3", from_state="watching", to_state="watching", accepting_orders=False)
        )
        await r.feed(
            lifecycle("m3", from_state="watching", to_state="watching", accepting_orders=True)
        )
        await r.feed(
            lifecycle(
                "m3",
                from_state="watching",
                to_state="resolved",
                resolution_kind=ResolutionKind.FIFTY_FIFTY,
                accepting_orders=False,
            )
        )
        sent = ops(r.transport.conns[0])[1:]
        assert sent == [
            ("subscribe", toks),
            ("unsubscribe", toks),
            ("subscribe", toks),
            ("unsubscribe", toks),
        ]
        unsub = r.statuses(K.UNSUBSCRIBED)
        assert [(p.reason, set(p.token_ids)) for p in unsub] == [
            (FeedReason.LIFECYCLE, set(toks))
        ] * 2
        # Later events for the resolved market change nothing.
        await r.feed(
            discovered(m3),
            lifecycle("m3", from_state="watching", to_state="watching", accepting_orders=True),
        )
        assert ops(r.transport.conns[0])[1:] == sent


# --- 5, 6 ---------------------------------------------------------------------------------


async def test_c5_full_connection_opens_a_second_one() -> None:
    async with service([OPEN, OPEN], m(1), m(2), cfg=small_cfg()) as r:
        await r.start()
        await r.feed(*watching(m(3)))
        ids = [p.connection_id for p in r.statuses(K.CONNECTED)]
        assert len(ids) == 2
        assert ids[0] is not None and ids[0].startswith("s0.")
        assert ids[1] is not None and ids[1].startswith("s1.")
        assert ops(r.transport.conns[1])[0] == ("open", frozenset(tokens(m(3))))


async def test_c6_only_moneylines_are_subscribed_over_the_bus() -> None:
    def spread(n: int) -> MarketInfo:
        return info(f"sp{n}", game_id="g", sports_market_type="spreads", liquidity="9000")

    def total(n: int) -> MarketInfo:
        return info(f"to{n}", game_id="g", sports_market_type="totals", liquidity="9000")

    burst = [info("ml", game_id="g"), *(spread(n) for n in range(1, 7)), total(1)]
    async with service([OPEN]) as r:
        await r.start()
        for market in burst:
            for ev in watching(market):
                r.bus.feed(ev)  # no await: the whole burst is queued before the service drains
        await r.vt.settle()
        assert r.subscribed() == set(tokens(burst[0]))
        await r.feed(*watching(spread(7)))
        assert r.subscribed() == set(tokens(burst[0]))  # still the moneyline only
        assert all(op != "unsubscribe" for conn in r.transport.conns for op, _ in ops(conn))


async def test_c6_both_tokens_of_a_moneyline_are_subscribed() -> None:
    async with service([OPEN], m(1, neg_risk=False)) as r:
        await r.start()
        assert r.subscribed() == set(tokens(m(1, neg_risk=False)))


async def test_c14_burst_of_moneylines_is_one_subscribe() -> None:
    async with service([OPEN], m(1)) as r:
        await r.start()
        burst = [m(2), m(3), m(4)]
        for market in burst:
            for ev in watching(market):
                r.bus.feed(ev)  # no await: the whole burst is queued before the service drains
        await r.vt.settle()
        want = frozenset(tok for mk in burst for tok in tokens(mk))
        assert ops(r.transport.conns[0])[1:] == [("subscribe", want)]


async def test_c14_stop_before_start_is_a_noop() -> None:
    async with service([OPEN], m(1)) as r:
        await asyncio.wait_for(r.svc.stop(), 2)
        assert r.bus.published == [] and r.transport.attempts == 0


# --- 7, 8 ---------------------------------------------------------------------------------


async def test_c7_stop_disconnects_every_connection_then_stopped_and_is_idempotent() -> None:
    async with service([OPEN, OPEN], m(1), m(2), m(3), cfg=small_cfg()) as r:
        await r.start()
        await asyncio.wait_for(r.svc.stop(), 2)
        tail = r.statuses()[-3:]
        assert [p.kind for p in tail] == [K.DISCONNECTED, K.DISCONNECTED, K.STOPPED]
        assert [p.reason for p in tail] == [FeedReason.SHUTDOWN] * 3
        assert r.bus.subs[0].closed
        n = len(r.bus.published)
        await r.feed(lifecycle("m1", from_state="watching", to_state="in_play"))
        await asyncio.wait_for(r.svc.stop(), 2)
        assert len(r.bus.published) == n


async def test_c8_bus_closing_ends_the_service_cleanly() -> None:
    async with service([OPEN], m(1)) as r:
        await r.start()
        n = len(r.bus.published)
        await r.bus.close()
        await r.vt.settle()
        await asyncio.wait_for(r.svc.stop(), 2)
        assert len(r.bus.published) == n


# --- 9, 10 --------------------------------------------------------------------------------


async def test_c9_event_ts_never_goes_backwards() -> None:
    clock = FixedClock(t(5))
    async with service([OPEN], m(1), clock=clock) as r:
        await r.start()
        clock.set(t(3))
        await r.feed(
            lifecycle("m1", from_state="watching", to_state="watching", accepting_orders=False)
        )
        unsub = [
            e
            for e in r.bus.published
            if isinstance(e, FeedStatus) and e.payload.kind is K.UNSUBSCRIBED
        ]
        assert [e.ts for e in unsub] == [t(5)]
        assert all(e.ts >= t(5) for e in r.bus.published)


async def test_c10_every_event_has_marketdata_source() -> None:
    frames = recv_data("session_nba_ml.jsonl")[:30]
    heat = info("heat", tokens=(HEAT, CAVS))
    async with service([[*OPEN, *(Recv(f) for f in frames)]], heat) as r:
        await r.start()
        assert len(r.bus.published) > 3
        assert {e.source for e in r.bus.published} == {Component.MARKETDATA}


# --- 11 -----------------------------------------------------------------------------------


async def test_c11_hourly_rate_log_matches_stats_and_published_events(
    caplog: pytest.LogCaptureFixture,
) -> None:
    frames = recv_data("session_nba_ml.jsonl")
    cfg = MarketDataConfig(pong_timeout=timedelta(hours=2))
    heat = info("heat", tokens=(HEAT, CAVS))
    async with service([[*OPEN, *(Recv(f) for f in frames)]], heat, cfg=cfg) as r:
        await r.start()
        caplog.set_level(logging.INFO)
        caplog.clear()
        await r.vt.advance(3600)
        lines = [
            rec
            for rec in caplog.records
            if rec.levelno == logging.INFO and rec.name == "polymake.marketdata.service"
        ]
        assert len(lines) == 1
        text = lines[0].getMessage()
        got = Counter(e.type for e in r.bus.published)
        assert got["book.band_snapshot"] > 0
        assert dict(got) == r.svc.stats.events_by_type
        for typ, n in got.items():
            assert re.search(rf"{re.escape(typ)}={n}\b", text), (typ, n, text)
        assert "bbo_mi" + "smatch" not in text  # the drift counter is gone (M5b)
        assert "crossed" not in text
        assert "resyncs" in text
        assert "reconnects=0 snapshot_retries_exhausted=0" in text  # TR9: surfaced, at zero


# --- 12 -----------------------------------------------------------------------------------


def test_c12_service_imports_no_other_component() -> None:
    assert SRC.is_file()
    mods: list[str] = []
    for node in ast.walk(ast.parse(SRC.read_text())):
        if isinstance(node, ast.Import):
            mods += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mods += [node.module or "", *(f"{node.module}.{a.name}" for a in node.names)]
    bad = ("polymake.discovery", "polymake.store", "polymake.bus", "polymake.execution")
    assert [x for x in mods if any(x == b or x.startswith(b + ".") for b in bad)] == []


def test_service_source_has_no_drift_counter() -> None:
    text = SRC.read_text()
    assert "bbo_mi" + "smatch" not in text
    assert "crossed_total" not in text


# --- 13 -----------------------------------------------------------------------------------


async def test_c13_persistent_parse_errors_stop_the_service(
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = tokens(m(1))[0]
    bad = bad_book(token)
    script = [*OPEN, *(Recv(bad) for _ in range(4))]  # the 4th consecutive failure is fatal
    async with service([script, script], m(1), m(2), m(3), cfg=small_cfg()) as r:
        caplog.set_level(logging.INFO)
        await r.start()
        await r.vt.advance(600)
        crit = [rec for rec in caplog.records if rec.levelno == logging.CRITICAL]
        assert len(crit) == 1
        tail = r.statuses()[-3:]
        assert [p.kind for p in tail] == [K.DISCONNECTED, K.DISCONNECTED, K.STOPPED]
        assert {p.reason for p in tail[:2]} == {FeedReason.ERROR}
        assert tail[2].reason is None
        (detail,) = {p.detail for p in tail[:2]}
        assert detail is not None and token in detail and "book" in detail
        assert detail in crit[0].getMessage()
        assert r.transport.attempts == 2  # no reconnect
        assert not r.bus.closed  # discovery is unaffected
        n = len(r.bus.published)
        await asyncio.wait_for(r.svc.stop(), 2)  # a no-op after a fatal stop
        assert len(r.bus.published) == n


# --- 15. never stall the bus --------------------------------------------------------------


class TinyBus(InProcessBus):
    """The real in-process bus, but every subscription holds one event."""

    def subscribe(self, *event_types: Any, name: str, maxsize: int = 1024, **kw: Any) -> Any:  # pyright: ignore[reportIncompatibleMethodOverride]
        return super().subscribe(*event_types, name=name, maxsize=1, **kw)


@contextlib.asynccontextmanager
async def real_service(
    scripts: Sequence[Sequence[Step]], *markets: MarketInfo, cfg: MarketDataConfig | None = None
) -> AsyncGenerator[tuple[MarketDataService, TinyBus, VTime, ScriptedWsTransport]]:
    vt = VTime()
    vt.auto = False
    bus, transport = TinyBus(), ScriptedWsTransport(scripts, vt)
    svc = MarketDataService(
        bus,
        vt,
        cfg or MarketDataConfig(),
        transport,
        universe=uni(*markets) if markets else None,
        sleep=vt.sleep,
        rng=lambda: 0.5,
        run_id=RUN_ID,
    )
    try:
        yield svc, bus, vt, transport
    finally:
        with contextlib.suppress(BusClosedError):
            await asyncio.wait_for(svc.stop(), 2)


async def publish_all(bus: TinyBus, events: Sequence[Any]) -> None:
    for e in events:
        await bus.publish(e)


async def test_c15_burst_larger_than_the_subscription_does_not_deadlock() -> None:
    async with real_service([OPEN], m(1)) as (svc, bus, vt, transport):
        await svc.start()
        await vt.settle()
        burst = [ev for n in range(2, 6) for ev in watching(m(n))]  # 12 events, queue holds 1
        await asyncio.wait_for(publish_all(bus, burst), 5)
        await vt.settle()
        want = {tok for n in range(1, 6) for tok in tokens(m(n))}
        assert wire_tokens(transport) == want


@pytest.mark.parametrize("how", ["stop", "fatal"])
async def test_c15_publishing_after_stop_does_not_block(how: str) -> None:
    token = tokens(m(1))[0]
    script = [*OPEN, *(Recv(bad_book(token)) for _ in range(4))]
    async with real_service([script], m(1)) as (svc, bus, vt, _):
        await svc.start()
        if how == "stop":
            await asyncio.wait_for(svc.stop(), 2)
        else:
            await vt.advance(600)
        more = [
            lifecycle("m1", from_state="watching", to_state="watching", accepting_orders=a)
            for a in (False, True, False)
        ]
        await asyncio.wait_for(publish_all(bus, more), 2)


class GatedBus(FakeBus):
    """The first ``publish`` waits for ``gate``."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self._first = True

    async def publish(self, event: Any) -> None:
        if self._first:
            self._first = False
            await self.gate.wait()
        await super().publish(event)


async def test_c15_stop_while_start_publishes_started() -> None:
    vt = VTime()
    vt.auto = False
    bus, transport = GatedBus(), ScriptedWsTransport([OPEN], vt)
    svc = MarketDataService(
        bus.as_bus(),
        vt,
        MarketDataConfig(),
        transport,
        universe=uni(m(1)),
        sleep=vt.sleep,
        run_id=RUN_ID,
    )
    starting = asyncio.create_task(svc.start())
    await vt.settle()
    assert not starting.done()
    stopping = asyncio.create_task(svc.stop())
    await vt.settle()
    bus.gate.set()
    await asyncio.wait_for(asyncio.gather(starting, stopping), 2)
    await vt.settle()
    kinds = [e.payload.kind for e in bus.published if isinstance(e, FeedStatus)]
    assert kinds[-1] is K.STOPPED and kinds.count(K.STOPPED) == 1
    assert K.CONNECTED not in kinds and transport.attempts == 0
    assert all(sub.closed for sub in bus.subs)


class BoomBus(FakeBus):
    """Publishing a server-close DISCONNECTED raises, which escapes that shard's task."""

    async def publish(self, event: Any) -> None:
        if isinstance(event, FeedStatus) and event.payload.reason is FeedReason.SERVER_CLOSE:
            raise RuntimeError("boom")
        await super().publish(event)


async def test_c15_unexpected_shard_exception_takes_the_fatal_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    vt = VTime()
    vt.auto = False
    bus = BoomBus()
    transport = ScriptedWsTransport([[*OPEN, Close(1006, "")], OPEN], vt)
    svc = MarketDataService(
        bus.as_bus(),
        vt,
        small_cfg(),
        transport,
        universe=uni(m(1), m(2), m(3)),
        sleep=vt.sleep,
        run_id=RUN_ID,
    )
    caplog.set_level(logging.INFO)
    await svc.start()
    await vt.settle()
    crit = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(crit) == 1 and "RuntimeError: boom" in crit[0].getMessage()
    sts = [e.payload for e in bus.published if isinstance(e, FeedStatus)]
    assert sts[-1].kind is K.STOPPED
    errs = [p for p in sts if p.kind is K.DISCONNECTED and p.reason is FeedReason.ERROR]
    assert errs and all(p.detail == "RuntimeError: boom" for p in errs)
    assert transport.attempts == 2  # no reconnect
    await asyncio.wait_for(svc.stop(), 2)


async def test_c15_closed_shard_id_is_reused_with_a_fresh_connection() -> None:
    async with service([OPEN, OPEN, OPEN], m(1), m(2), m(3), cfg=small_cfg()) as r:
        await r.start()
        assert r.transport.attempts == 2  # m3 is alone on shard 1
        await r.feed(
            lifecycle(
                "m3",
                from_state="watching",
                to_state="resolved",
                resolution_kind=ResolutionKind.FIFTY_FIFTY,
                accepting_orders=False,
            )
        )
        assert [p.reason for p in r.statuses(K.UNSUBSCRIBED)] == [FeedReason.LIFECYCLE]
        assert r.transport.conns[1].closed
        await r.feed(*watching(m(4)))
        assert r.transport.attempts == 3
        assert r.statuses(K.CONNECTED)[-1].connection_id == "s1.c1"
        assert ops(r.transport.conns[2]) == [("open", frozenset(tokens(m(4))))]


class GateBus(TinyBus):
    """Once armed, every publish by market data waits for ``gate`` (a slow store)."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.armed = False

    async def publish(self, event: Any) -> None:
        if self.armed and event.source is Component.MARKETDATA:
            await self.gate.wait()
        await super().publish(event)


async def test_c15_universe_reader_drains_while_own_publishes_are_blocked() -> None:
    vt = VTime()
    vt.auto = False
    bus, transport = GateBus(), ScriptedWsTransport([OPEN], vt)
    svc = MarketDataService(
        bus, vt, MarketDataConfig(), transport, universe=uni(m(1)), sleep=vt.sleep, run_id=RUN_ID
    )
    await svc.start()
    await vt.settle()
    bus.armed = True
    try:
        for n in range(2, 6):  # 12 events through a one-event subscription
            for ev in watching(m(n)):
                await asyncio.wait_for(bus.publish(ev), 2)
                await vt.settle()
        bus.gate.set()
        await vt.settle()
        assert wire_tokens(transport) == {tok for n in range(1, 6) for tok in tokens(m(n))}
    finally:
        bus.gate.set()
        with contextlib.suppress(BusClosedError):
            await asyncio.wait_for(svc.stop(), 2)


def test_m2_criterion_7_service_source_has_no_sticky_or_ranking() -> None:
    src = SRC.read_text()
    assert "sticky" not in src.lower()
    assert "top_n" not in src


# --- M7: records_book / neg_risk_of / run id wiring, rate line, docstring ---------------------
# Plan docs/plans/phase1-book-storage.md M7 criteria 1, 2, 2a, 3, 4; OQ1, OQ1b, OQ1c, OQ14.

EP = "6f1c2f7a-0a54-4b8e-9d1d-3a1f2c0e7b11"
BOOK_MS = 1795983222229
_RAW_KEY = "retain_raw_" + "book_events"  # built from parts: the literal is banned by the E2 guard
LONG = MarketDataConfig(pong_timeout=timedelta(hours=2))


def sbook(market: MarketInfo, token: str, seq: int, size: str = "100") -> Recv:
    """A sequenced NEX-shaped book for ``token``: bid 0.48 x ``size``, ask 0.52 x 100."""
    return Recv(
        json.dumps(
            {
                "market": market.condition_id,
                "asset_id": token,
                "timestamp": str(BOOK_MS),
                "hash": "",
                "bids": [{"price": "0.48", "size": size}],
                "asks": [{"price": "0.52", "size": "100"}],
                "event_type": "book",
                "epoch": EP,
                "seq": seq,
            }
        )
    )


def mirror_pair(market: MarketInfo, seq: int) -> Recv:
    """A mirrored price_change on both tokens of ``market`` (BS21)."""
    a, b = tokens(market)

    def one(token: str, side: str, price: str, bid: str, ask: str) -> dict[str, Any]:
        return {
            "asset_id": token,
            "price": price,
            "size": "10",
            "side": side,
            "hash": "",
            "best_bid": bid,
            "best_ask": ask,
            "epoch": EP,
            "seq": seq,
        }

    return Recv(
        json.dumps(
            {
                "market": market.condition_id,
                "price_changes": [
                    one(a, "BUY", "0.49", "0.49", "0.52"),
                    one(b, "SELL", "0.51", "0.48", "0.51"),
                ],
                "timestamp": str(BOOK_MS),
                "event_type": "price_change",
            }
        )
    )


def band_tokens(r: Rig) -> list[str]:
    """Token of every band snapshot or delta published, in order."""
    return [e.payload.token_id for e in r.bus.published if isinstance(e, BandSnapshot | BandDelta)]


def binary(n: int) -> MarketInfo:
    return m(n, neg_risk=False)


def negrisk(n: int) -> MarketInfo:
    return m(n, neg_risk=True)


async def test_m7_c1_binary_and_negrisk_subscribe_four_tokens_and_record_three() -> None:
    bin_, neg = binary(1), negrisk(2)
    (ba, bb), (na, nb) = tokens(bin_), tokens(neg)
    script = [
        *OPEN,
        sbook(bin_, ba, 1),
        sbook(bin_, bb, 1),
        sbook(neg, na, 1),
        sbook(neg, nb, 1),
    ]
    async with service([script], bin_, neg, cfg=LONG) as r:
        await r.start()
        assert r.subscribed() == {ba, bb, na, nb}
        snaps = [e for e in r.bus.published if isinstance(e, BandSnapshot)]
        assert sorted(e.payload.token_id for e in snaps) == sorted([ba, na, nb])
        assert {e.payload.run_id for e in snaps} == {RUN_ID}  # run id reaches the core
        assert band_tokens(r).count(bb) == 0
        assert r.svc.stats.dropped_by_reason.get("book_not_recorded") == 1


@pytest.mark.parametrize(
    ("neg_risk", "cls"), [(True, "neg_risk"), (False, "binary"), (None, "unknown")]
)
async def test_m7_neg_risk_of_is_wired_to_the_mirror_class(neg_risk: bool | None, cls: str) -> None:
    mk = m(1, neg_risk=neg_risk)
    a, b = tokens(mk)
    script = [*OPEN, sbook(mk, a, 1), sbook(mk, b, 1), mirror_pair(mk, 2)]
    async with service([script], mk, cfg=LONG) as r:
        await r.start()
        mirror = r.svc.stats.mirror
        assert set(mirror) == {cls}
        assert mirror[cls]["ok"] == 1
        assert mirror[cls]["violation"] == 0


async def test_m7_c2_mid_run_addition_on_an_existing_shard_follows_the_rule() -> None:
    first, bin_, neg = binary(1), binary(3), negrisk(4)
    (ba, bb), (na, nb) = tokens(bin_), tokens(neg)
    script = [
        *OPEN,
        Wait(1),
        sbook(bin_, ba, 1),
        sbook(bin_, bb, 1),
        sbook(neg, na, 1),
        sbook(neg, nb, 1),
    ]
    async with service([script], first, cfg=LONG) as r:
        await r.start()
        await r.feed(*watching(bin_), *watching(neg))
        assert r.subscribed() >= {ba, bb, na, nb}
        await r.vt.advance(1)
        assert sorted(band_tokens(r)) == sorted([ba, na, nb])
        assert len(r.transport.conns) == 1
        snaps = [e for e in r.bus.published if isinstance(e, BandSnapshot)]
        assert {e.payload.run_id for e in snaps} == {RUN_ID}


async def test_m7_c2_mid_run_addition_on_a_new_shard_follows_the_rule() -> None:
    cfg = MarketDataConfig(
        pong_timeout=timedelta(hours=2), max_tokens_per_connection=2, max_tokens_per_frame=2
    )
    first, neg, bin_ = binary(1), negrisk(5), binary(6)
    (na, nb), (ba, bb) = tokens(neg), tokens(bin_)
    second = [*OPEN, sbook(neg, na, 1), sbook(neg, nb, 1)]
    third = [*OPEN, sbook(bin_, ba, 1), sbook(bin_, bb, 1)]
    async with service([OPEN, second, third], first, cfg=cfg) as r:
        await r.start()
        await r.feed(*watching(neg))
        await r.feed(*watching(bin_))
        assert len(r.transport.conns) == 3
        assert sorted(band_tokens(r)) == sorted([na, nb, ba])
        assert {e.payload.run_id for e in r.bus.published if isinstance(e, BandSnapshot)} == {
            RUN_ID
        }


@pytest.mark.parametrize(
    ("before", "after", "records_before", "records_after"),
    [(None, False, True, False), (False, True, False, True)],
)
async def test_m7_c2a_rediscovery_flips_records_book_without_a_subscription_change(
    before: bool | None, after: bool, records_before: bool, records_after: bool
) -> None:
    old, new = m(1, neg_risk=before), m(1, neg_risk=after)
    a, b = tokens(old)
    script = [
        *OPEN,
        sbook(old, a, 1),
        sbook(old, b, 1),
        Wait(1),
        sbook(old, a, 2, "200"),
        sbook(old, b, 2, "200"),
    ]
    async with service([script], old, cfg=LONG) as r:
        await r.start()
        assert (b in band_tokens(r)) is records_before
        subs_before = r.statuses(K.SUBSCRIBED, K.UNSUBSCRIBED)
        wire_before = r.subscribed()
        await r.feed(discovered(new))
        # No subscription change: same tokens, no SUBSCRIBED/UNSUBSCRIBED status.
        assert r.subscribed() == wire_before == {a, b}
        assert r.statuses(K.SUBSCRIBED, K.UNSUBSCRIBED) == subs_before
        published_before = len(r.bus.published)
        await r.vt.advance(1)
        later = [e for e in r.bus.published[published_before:] if isinstance(e, BandSnapshot)]
        assert (b in [e.payload.token_id for e in later]) is records_after
        assert a in [e.payload.token_id for e in later]  # outcomes[0] always records


@pytest.mark.parametrize(("before", "after"), [(None, False), (False, True)])
async def test_m7_oq14_flip_resyncs_only_the_flipped_token(
    before: bool | None, after: bool
) -> None:
    old, new = m(1, neg_risk=before), m(1, neg_risk=after)
    a, b = tokens(old)
    script = [*OPEN, sbook(old, a, 1), sbook(old, b, 1)]
    async with service([script], old, cfg=LONG) as r:
        await r.start()
        assert r.statuses(K.RESYNC_REQUESTED) == []
        sent_before = len(ops(r.transport.conns[0]))
        await r.feed(discovered(new))
        (resync,) = r.statuses(K.RESYNC_REQUESTED)
        assert resync.token_ids == (b,)
        assert resync.reason == FeedReason.RECORDS_BOOK_CHANGED
        assert ops(r.transport.conns[0])[sent_before:] == [
            ("unsubscribe", frozenset({b})),
            ("subscribe", frozenset({b})),
        ]
        assert r.statuses(K.SUBSCRIBED, K.UNSUBSCRIBED) == []


async def test_m7_oq14_unchanged_flag_does_not_resync() -> None:
    old, new = m(1, neg_risk=None), m(1, neg_risk=True)  # both record every token
    a, b = tokens(old)
    script = [
        *OPEN,
        sbook(old, a, 1),
        sbook(old, b, 1),
        mirror_pair(old, 2),
        Wait(1),
        mirror_pair(old, 3),
    ]
    async with service([script], old, cfg=LONG) as r:
        await r.start()
        assert set(r.svc.stats.mirror) == {"unknown"}
        assert r.svc.stats.mirror["unknown"]["ok"] == 1
        await r.feed(discovered(new))
        assert r.statuses(K.RESYNC_REQUESTED) == []
        assert len(ops(r.transport.conns[0])) == 1
        await r.vt.advance(1)
        # A neg_risk-only change updates the mirror class without a resync.
        mirror = r.svc.stats.mirror
        assert mirror["unknown"]["ok"] == 1
        assert mirror["neg_risk"]["ok"] == 1
        assert mirror["neg_risk"]["violation"] == 0
        assert r.statuses(K.RESYNC_REQUESTED) == []


NEW_COUNTERS = (
    "out_of_band",
    "awaiting_delta",
    "snapshot_unchanged",
    "book_not_recorded",
    "duplicate_entry",
    "unsequenced_entry",
    "stale_unsequenced_book",
    "pre_request_book",
    "seq_gap",
    "book_mismatch_at_seq",
    "overflow_frames_dropped",
    "overflow_trades_lost",
    "inbound_overflows",
)


async def test_m7_c3_rate_line_has_the_band_overflow_and_mirror_counters(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bin_ = binary(1)
    a, b = tokens(bin_)
    script = [*OPEN, sbook(bin_, a, 1), sbook(bin_, b, 1), mirror_pair(bin_, 2)]
    async with service([script], bin_, cfg=LONG) as r:
        await r.start()
        caplog.set_level(logging.INFO)
        caplog.clear()
        await r.vt.advance(3600)
        (line,) = [
            rec
            for rec in caplog.records
            if rec.levelno == logging.INFO and rec.name == "polymake.marketdata.service"
        ]
        text = line.getMessage()
        for name in NEW_COUNTERS:
            assert name in text, (name, text)
        # 2: counted per book or change input of a non-recording token; token b gets its
        # book and its half of the mirror pair.
        assert re.search(r"book_not_recorded=2\b", text), text
        assert re.search(r"inbound_overflows=0\b", text), text
        tail = text[text.index("mirror") :]
        for word in ("binary", "neg_risk", "unknown", "ok", "violation"):
            assert word in tail, (word, text)


def test_m7_c4_service_source_has_no_md9_note_or_raw_retention_key() -> None:
    text = SRC.read_text()
    assert "MD9" not in text.replace("MD9b", "")  # MD9b (the rate log) stays
    assert _RAW_KEY not in text
    assert "Runbook note" not in text
