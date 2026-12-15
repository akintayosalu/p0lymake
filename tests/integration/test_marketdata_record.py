"""S14, rewritten for band events: market data through the real bus, recorder and SQLite store.

Plan: docs/plans/phase1-book-storage.md step M5 (criterion 19; CF21), keeping S14 criteria 1 to
4 and 6 to 9 in band terms. Band events are not in ``replay``: each recorded token's events come
from ``read_book`` and are merged with ``replay`` by ``ts`` (``gaps.merge_timeline``; a
``feed.status`` sorts first at equal ``ts``). The virtual clock ticks 1 microsecond per ``now()``
call so every event has its own ``ts`` and the merge is unambiguous.

The wiring is only here. ``MarketDataService`` runs over ``ScriptedWsTransport`` replaying the
recorded fixtures; discovery events are synthetic, built from the fixture market's real ids.
Time is virtual (``VTime``); real time appears only as hang guards.

One deliberate deviation from CF14's startup text: the recorder starts before the service,
otherwise ``STARTED`` is published before the recorder subscribes and never reaches the store
(criterion 1 expects it there).

Each scenario ends with a sentinel frame (a real ``book`` frame for an unsubscribed token). The
connection drops it and counts it in ``stats``, which proves every earlier frame was published.
A ``Close`` right after it would race the inbound queue, so the script waits one virtual second.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from polymake.bus.inprocess import InProcessBus
from polymake.events import (
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    MarketDiscovered,
    MarketInfo,
    MarketLifecycleChanged,
    ResolutionKind,
    TradeObserved,
    dump_event,
    parse_event,
)
from polymake.events.base import EventBase
from polymake.events.book import BandDelta, BandEvent, BandSnapshot
from polymake.events.market import LifecyclePayload
from polymake.events.primitives import Component, LifecycleState
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.service import MarketDataService
from polymake.marketdata.universe import Universe, rehydrate_universe
from polymake.store.recorder import Recorder
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import T0, FixedClock, t
from tests.integration.gaps import gap_validity, merge_timeline, valid_intervals
from tests.marketdata._universe_helpers import discovered, info
from tests.marketdata.fakes import AwaitSend, Close, Recv, ScriptedWsTransport, Step, VTime, Wait
from tests.marketdata.ws_helpers import CAVS, HEAT, lines, recv_data

RUN1, RUN2 = UUID(int=14), UUID(int=15)
K = FeedStatusKind
GUARD = 30.0  # hang guard only, never a real wait
MARKET_ID = "nba-heat-cavs"
CONDITION = "0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184"
BOTH = tuple(sorted((HEAT, CAVS)))
SERVICE_TYPES = {"feed.status", "book.band_snapshot", "book.band_delta", "trade.observed"}
BAND_TYPES = {"book.band_snapshot", "book.band_delta"}


# --- fixtures as scripts -------------------------------------------------------------------


def is_opening(text: str) -> bool:
    return text.startswith("{") and json.loads(text).get("type") == "market"


def frames_1() -> list[str]:
    return recv_data("session_nba_ml.jsonl")


def frames_2() -> list[str]:
    return [x["data"] for x in lines("reconnect.jsonl") if x["dir"] == "recv" and x["conn"] == 2]


def sentinel() -> str:
    """A real book frame, for a token nobody subscribed."""
    book = next(f for f in frames_1() if f.startswith("{") and '"event_type":"book"' in f)
    return json.dumps({**json.loads(book), "asset_id": "0"})


def attempt(frames: Sequence[str], *tail: Step) -> list[Step]:
    return [AwaitSend(is_opening), *(Recv(f) for f in frames), Recv(sentinel()), *tail]


# --- wiring --------------------------------------------------------------------------------


def market() -> MarketInfo:
    m = info(MARKET_ID, tokens=(HEAT, CAVS))
    return m.model_copy(update={"condition_id": CONDITION})


def life(from_state: str | None, to_state: str, vt: VTime, **extra: Any) -> MarketLifecycleChanged:
    payload = LifecyclePayload(
        market_id=MARKET_ID,
        condition_id=CONDITION,
        from_state=None if from_state is None else LifecycleState(from_state),
        to_state=LifecycleState(to_state),
        **extra,
    )
    return MarketLifecycleChanged(ts=vt.now(), source=Component.DISCOVERY, payload=payload)


class TickVTime(VTime):
    """``VTime`` whose ``now()`` advances 1 microsecond per call, so every ``ts`` is unique."""

    def now(self) -> datetime:
        self._now += timedelta(microseconds=1)
        return self._now


class FlakyStore(SqliteEventStore):
    """Holds every write until ``gate`` is set; permanently fails one ``local_seq == 3`` delta."""

    gate = asyncio.Event()
    doomed: BandDelta | None = None

    async def append_many(self, events: Sequence[EventBase]) -> list[int]:
        await self.gate.wait()
        for e in events:
            if self.doomed is None and isinstance(e, BandDelta) and e.payload.local_seq == 3:
                FlakyStore.doomed = e
        if self.doomed is not None and any(e.event_id == self.doomed.event_id for e in events):
            raise OSError("disk says no")
        return await super().append_many(events)


async def no_sleep(_: float) -> None:
    return None


@dataclass
class Rig:
    vt: VTime
    transport: ScriptedWsTransport
    svc: MarketDataService
    bus: InProcessBus
    recorder: Recorder
    conflicts: int = 0

    def drops(self) -> int:
        return self.svc.stats.dropped_by_reason.get("unsubscribed_asset", 0)

    async def until(self, pred: Callable[[], bool], *, tick: bool = False) -> None:
        async def spin() -> None:
            while not pred():
                await (self.vt.advance(1) if tick else asyncio.sleep(0))

        await asyncio.wait_for(spin(), GUARD)

    async def announce(self) -> None:
        for ev in (
            discovered(market(), ts=self.vt.now()),
            life(None, "discovered", self.vt),
            life("discovered", "watching", self.vt),
        ):
            await self.bus.publish(ev)


@contextlib.asynccontextmanager
async def rig(
    path: Path,
    scripts: Sequence[Sequence[Step]],
    *,
    run_id: UUID = RUN1,
    start: datetime = T0,
    universe: Universe | None = None,
    store_cls: type[SqliteEventStore] = SqliteEventStore,
) -> AsyncGenerator[Rig]:
    store = await store_cls.open(path, clock=FixedClock(T0))
    vt = TickVTime(start)
    vt.auto = False
    bus = InProcessBus()
    transport = ScriptedWsTransport(scripts, vt)
    svc = MarketDataService(
        bus,
        vt,
        MarketDataConfig(),
        transport,
        universe=universe,
        sleep=vt.sleep,
        rng=lambda: 0.5,
        run_id=run_id,
    )
    recorder = Recorder(bus, store, sleep=no_sleep)
    r = Rig(vt, transport, svc, bus, recorder)
    try:
        await recorder.start()
        await asyncio.wait_for(svc.start(), GUARD)
        yield r
    finally:  # CF14 shutdown order
        try:
            await asyncio.wait_for(svc.stop(), GUARD)
            await asyncio.wait_for(bus.close(drain=True), GUARD)
            await asyncio.wait_for(recorder.stop(), GUARD)
        finally:
            r.conflicts = store.duplicate_conflicts
            await store.close()


@dataclass
class Done:
    events: list[EventBase]
    """``replay`` merged with every ``read_book`` by ``ts`` (CF21 timeline)."""
    path: Path
    stats: dict[str, int]
    transport: ScriptedWsTransport
    conflicts: int


async def replay(path: Path, types: Sequence[type[EventBase]] | None = None) -> list[EventBase]:
    store = await SqliteEventStore.open(path, clock=FixedClock(T0))
    try:
        return [se.event async for se in store.replay(types=types)]
    finally:
        await store.close()


async def timeline(path: Path) -> list[EventBase]:
    """``replay`` and ``read_book`` of both tokens, merged (criterion 19)."""
    store = await SqliteEventStore.open(path, clock=FixedClock(T0))
    try:
        replayed = [se.event async for se in store.replay()]
        band: list[BandEvent] = []
        for token in (HEAT, CAVS):
            band.extend([e async for e in store.read_book(token)])
        return merge_timeline(replayed, band)
    finally:
        await store.close()


async def play(
    path: Path,
    scripts: Sequence[Sequence[Step]],
    body: Callable[[Rig], Awaitable[None]],
    *,
    announce: bool = True,
    **kw: Any,
) -> Done:
    async with rig(path, scripts, **kw) as r:
        if announce:
            await r.announce()
        await body(r)
    stats = dict(r.svc.stats.events_by_type)
    return Done(await timeline(path), path, stats, r.transport, r.conflicts)


async def one_attempt(r: Rig) -> None:
    await r.until(lambda: r.drops() >= 1)


async def two_attempts(r: Rig) -> None:
    await one_attempt(r)
    await r.until(lambda: r.drops() >= 2, tick=True)  # the tick pays the reconnect backoff


# --- module-scoped runs (plain asyncio.run, no loop scoping) -------------------------------


@pytest.fixture(scope="module")
def session(tmp_path_factory: pytest.TempPathFactory) -> Done:
    path = tmp_path_factory.mktemp("session") / "s.db"
    return asyncio.run(play(path, [attempt(frames_1())], one_attempt))


@pytest.fixture(scope="module")
def reconnect(tmp_path_factory: pytest.TempPathFactory) -> Done:
    path = tmp_path_factory.mktemp("reconnect") / "s.db"
    scripts = [attempt(frames_1(), Wait(1), Close(1006, "")), attempt(frames_2())]
    return asyncio.run(play(path, scripts, two_attempts))


def statuses(events: Sequence[EventBase], kind: FeedStatusKind | None = None) -> list[FeedStatus]:
    return [e for e in events if isinstance(e, FeedStatus) and kind in (None, e.payload.kind)]


def index_of(events: Sequence[EventBase], kind: FeedStatusKind, nth: int = 0) -> int:
    hits = [i for i, e in enumerate(events) if isinstance(e, FeedStatus) and e.payload.kind is kind]
    return hits[nth]


def book_seqs(events: Sequence[EventBase], token: str) -> list[int]:
    return [
        e.payload.local_seq
        for e in events
        if isinstance(e, BandSnapshot | BandDelta) and e.payload.token_id == token
    ]


# --- 1 to 3: session run -------------------------------------------------------------------


def test_c1_session_store_has_the_run_in_replay_order(session: Done) -> None:
    ev = [e for e in session.events if not isinstance(e, MarketDiscovered | MarketLifecycleChanged)]
    assert session.conflicts == 0
    assert all(parse_event(dump_event(e)) == e for e in ev)
    started, connected, disconnected, stopped = ev[0], ev[1], ev[-2], ev[-1]
    assert [e.payload.kind for e in statuses([started, connected, disconnected, stopped])] == [
        K.STARTED,
        K.CONNECTED,
        K.DISCONNECTED,
        K.STOPPED,
    ]
    assert isinstance(connected, FeedStatus) and connected.payload.token_ids == BOTH
    assert isinstance(disconnected, FeedStatus)
    assert disconnected.payload.reason is FeedReason.SHUTDOWN
    assert {type(e) for e in ev[2:-2]} == {BandSnapshot, BandDelta, TradeObserved}
    for token in (HEAT, CAVS):
        first = next(
            e for e in ev if isinstance(e, BandSnapshot | BandDelta) and e.payload.token_id == token
        )
        assert isinstance(first, BandSnapshot) and first.payload.local_seq == 1


def test_c2_local_seq_is_exactly_1_to_n_per_token(session: Done) -> None:
    for token in (HEAT, CAVS):
        seqs = book_seqs(session.events, token)
        assert len(seqs) > 100
        assert seqs == list(range(1, len(seqs) + 1))


def test_c3_each_token_is_valid_from_first_snapshot_to_shutdown(session: Done) -> None:
    ev = session.events
    shutdown = index_of(ev, K.DISCONNECTED)
    for token in (HEAT, CAVS):
        first = next(
            i
            for i, e in enumerate(ev)
            if isinstance(e, BandSnapshot) and e.payload.token_id == token
        )
        (iv,) = valid_intervals(ev)[token]
        assert (iv.start, iv.end, iv.end_kind) == (first, shutdown, "disconnected")
    assert gap_validity(ev)[1] == []


# --- 4: reconnect --------------------------------------------------------------------------


def test_c4_reconnect_gives_one_gap_per_token(reconnect: Done) -> None:
    ev = reconnect.events
    disc, conn2 = index_of(ev, K.DISCONNECTED, 0), index_of(ev, K.CONNECTED, 1)
    first_disc = ev[disc]
    assert isinstance(first_disc, FeedStatus)
    assert first_disc.payload.reason is FeedReason.SERVER_CLOSE
    assert disc < conn2
    for token in (HEAT, CAVS):
        before = book_seqs(ev[:disc], token)
        one, two = valid_intervals(ev)[token]
        assert (one.end, one.end_kind) == (disc, "disconnected")
        assert two.start > conn2 and two.end_kind == "disconnected"
        resumed = ev[two.start]
        assert isinstance(resumed, BandSnapshot)
        assert resumed.payload.local_seq == before[-1] + 1
    assert gap_validity(ev)[1] == []


# --- 5: band storage -----------------------------------------------------------------------


def test_c5_band_events_live_in_the_book_tables_and_never_in_events(session: Done) -> None:
    con = sqlite3.connect(f"file:{session.path}?mode=ro", uri=True)
    try:
        types = {str(r[0]) for r in con.execute("SELECT DISTINCT type FROM events")}
        book_rows = int(con.execute("SELECT count(*) FROM book_event").fetchone()[0])
    finally:
        con.close()
    assert not {t for t in types if t.startswith("book.")}
    band = [e for e in session.events if isinstance(e, BandSnapshot | BandDelta)]
    assert book_rows == len(band) > 0
    for e in band:  # the stored event is the published one: it round-trips through the codecs
        assert parse_event(dump_event(e)) == e


# --- 6: restart (MD11) ---------------------------------------------------------------------


async def test_c6_restart_rehydrates_and_reconnects_without_discovery(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    frames = frames_1()[:30]
    await play(path, [attempt(frames)], one_attempt, run_id=RUN1)
    past = await replay(path, [MarketDiscovered, MarketLifecycleChanged])
    universe, _ = rehydrate_universe(past)
    two = await play(
        path,
        [attempt(frames)],
        one_attempt,
        announce=False,
        run_id=RUN2,
        start=t(1000),
        universe=universe,
    )
    (conn,) = two.transport.conns
    assert set(json.loads(conn.sent[0])["assets_ids"]) == {HEAT, CAVS}
    ev = two.events
    boundary = next(i for i, e in enumerate(ev) if e.ts >= t(1000))
    new_started = ev[boundary]
    assert isinstance(new_started, FeedStatus) and new_started.payload.kind is K.STARTED
    assert new_started.payload.run_id == RUN2
    for token in (HEAT, CAVS):
        assert book_seqs(ev[boundary:], token)[0] == 1
    # As after a crash (no DISCONNECTED or STOPPED for run 1): only the new STARTED separates
    # the runs, so local_seq going back to 1 must not count as a discontinuity.
    head = [
        e
        for e in ev[:boundary]
        if not (isinstance(e, FeedStatus) and e.payload.kind in (K.DISCONNECTED, K.STOPPED))
    ]
    crashed = head + ev[boundary:]
    for token in (HEAT, CAVS):
        old, new = valid_intervals(crashed)[token]
        assert old.end_kind == "started" and new.start > len(head)
    assert gap_validity(crashed)[1] == []


# --- 7: lifecycle unsubscribe --------------------------------------------------------------


async def test_c7_resolved_mid_run_unsubscribes_with_lifecycle(tmp_path: Path) -> None:
    async def body(r: Rig) -> None:
        await one_attempt(r)
        resolved = life(
            "watching",
            "resolved",
            r.vt,
            resolution_kind=ResolutionKind.FIFTY_FIFTY,
            accepting_orders=False,
        )
        await r.bus.publish(resolved)
        await r.until(lambda: any('"unsubscribe"' in s for s in r.transport.conns[0].sent))

    done = await play(tmp_path / "s.db", [attempt(frames_1()[:5])], body)
    (frame,) = (json.loads(s) for s in done.transport.conns[0].sent if '"unsubscribe"' in s)
    assert (frame["operation"], set(frame["assets_ids"])) == ("unsubscribe", {HEAT, CAVS})
    (unsub,) = statuses(done.events, K.UNSUBSCRIBED)
    assert (unsub.payload.reason, unsub.payload.token_ids) == (FeedReason.LIFECYCLE, BOTH)
    ends = {tok: iv[0].end_kind for tok, iv in valid_intervals(done.events).items()}
    assert ends == {HEAT: "unsubscribed", CAVS: "unsubscribed"}


# --- 8: recorder failure -------------------------------------------------------------------


async def test_c8_a_lost_book_event_shows_as_a_gap(tmp_path: Path) -> None:
    gate = asyncio.Event()
    FlakyStore.gate, FlakyStore.doomed = gate, None
    async with rig(tmp_path / "s.db", [attempt(frames_1()[:30])], store_cls=FlakyStore) as r:
        await r.announce()
        await one_attempt(r)
        gate.set()
    assert (r.recorder.failed, r.recorder.abandoned) == (1, 0)
    doomed = FlakyStore.doomed
    assert doomed is not None
    ev = await timeline(tmp_path / "s.db")
    token = doomed.payload.token_id
    assert 3 not in book_seqs(ev, token)
    intervals = valid_intervals(ev)
    (iv,) = intervals[token]
    broken = ev[cast("int", iv.end)]
    assert iv.end_kind == "seq_break"
    assert isinstance(broken, BandSnapshot | BandDelta) and broken.payload.local_seq == 4
    (other,) = intervals[HEAT if token == CAVS else CAVS]
    assert other.end_kind == "disconnected"
    assert len(gap_validity(ev)[1]) == 1


# --- 9: measurement check (MD9b, CF14) -----------------------------------------------------


def test_c9_stats_match_store_counts(session: Done) -> None:
    counted = Counter(e.type for e in session.events)
    assert session.stats == {k: v for k, v in counted.items() if k in SERVICE_TYPES}
    con = sqlite3.connect(f"file:{session.path}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT type, count(*) FROM events GROUP BY type").fetchall()
        book = con.execute("SELECT count(*), sum(is_snapshot) FROM book_event").fetchone()
        levels = int(con.execute("SELECT count(*) FROM book_level").fetchone()[0])
    finally:
        con.close()
    assert {str(r[0]): int(r[1]) for r in rows} == {
        k: v for k, v in counted.items() if k not in BAND_TYPES
    }
    assert (int(book[0]), int(book[1])) == (
        counted["book.band_snapshot"] + counted["book.band_delta"],
        counted["book.band_snapshot"],
    )
    assert levels >= counted["book.band_snapshot"]


# --- 19: gaps.py is band-only ---------------------------------------------------------------


def test_c19_gaps_module_names_no_legacy_book_event_type() -> None:
    import re

    source = (Path(__file__).parent / "gaps.py").read_text()
    assert re.search(r"\bBook(Snapshot|Delta)\b", source) is None
