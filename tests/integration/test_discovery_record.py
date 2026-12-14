"""S15: discovery through the real InProcessBus, Recorder and SqliteEventStore (tests only).

Plan: docs/plans/phase1-discovery.md step S15 (OD10, CF6, CF11). Only this test wires components.

Shutdown follows CF6/CF11: ``service.stop()``, ``bus.close(drain=True)``, ``recorder.stop()``,
``store.close()``. Gamma is ``ScriptedGammaSource`` over the curated fixtures. Time is a
``FixedClock``; nothing sleeps and nothing touches the network.

No S15 criterion depends on F-ID (a by-id re-fetch with final prices), so there is no xfail here.
That path is covered by S12 criterion 7.

Criterion 3 (as clarified in the plan): companions share a kickoff and earlier boundaries fall
first, so the added events are compared with the pure clock-only ``step`` over the rehydrated
tracks, not with a single market's ENTRY_WINDOW event.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from polymake.bus.inprocess import InProcessBus
from polymake.contracts.bus import BackpressurePolicy, E, Subscription
from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.lifecycle import step
from polymake.discovery.model import DiscoveryState, TransitionOut
from polymake.discovery.rehydrate import rehydrate
from polymake.discovery.service import DiscoveryService
from polymake.events import (
    EventBase,
    LifecycleState,
    MarketDiscovered,
    MarketLifecycleChanged,
    dump_event,
    parse_event,
)
from polymake.store.recorder import Recorder
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import FixedClock, StepClock, t
from tests.discovery.service_helpers import (
    NOW,
    ExpectedPoll,
    ScriptedGammaSource,
    expected_poll,
    fixture_listings,
    market_id_of,
    signature,
)

CFG = DiscoveryConfig()
GUARD = 10.0  # hang guard only, never a real wait
S = LifecycleState


class TapBus:
    """Delegates to a real bus and records what was published, in order."""

    def __init__(self, inner: InProcessBus) -> None:
        self.inner = inner
        self.published: list[EventBase] = []

    async def publish(self, event: EventBase) -> None:
        await self.inner.publish(event)
        self.published.append(event)

    def subscribe(
        self,
        *event_types: type[E],
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[E]:
        return self.inner.subscribe(*event_types, name=name, maxsize=maxsize, policy=policy)

    def subscribe_all(
        self,
        *,
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[EventBase]:
        return self.inner.subscribe_all(name=name, maxsize=maxsize, policy=policy)

    async def close(self, *, drain: bool = True) -> None:
        await self.inner.close(drain=drain)


class Session:
    """One process lifetime: store, bus, recorder, service and a scripted source."""

    def __init__(
        self,
        store: SqliteEventStore,
        bus: TapBus,
        recorder: Recorder,
        service: DiscoveryService,
        source: ScriptedGammaSource,
        clock: FixedClock,
    ) -> None:
        self.store = store
        self.bus = bus
        self.recorder = recorder
        self.service = service
        self.source = source
        self.clock = clock

    async def shutdown(self) -> None:
        """CF6 / CF11 order."""
        await asyncio.wait_for(self.service.stop(), GUARD)
        await asyncio.wait_for(self.bus.close(drain=True), GUARD)
        await asyncio.wait_for(self.recorder.stop(), GUARD)
        await self.store.close()


async def start_session(
    db: Path, *, state: DiscoveryState | None = None, clock: FixedClock | None = None
) -> Session:
    store = await SqliteEventStore.open(db, clock=StepClock(t(100)))
    bus = TapBus(InProcessBus())
    recorder = Recorder(bus.inner, store)
    await recorder.start()
    the_clock = clock if clock is not None else FixedClock(NOW)
    sports_text, listings = fixture_listings(CFG)
    source = ScriptedGammaSource(sports_text=sports_text, listings=listings, stamp=the_clock.now)
    service = DiscoveryService(source, bus, the_clock, CFG, state=state)
    return Session(store, bus, recorder, service, source, the_clock)


async def read_all(store: SqliteEventStore) -> list[EventBase]:
    return [se.event async for se in store.replay()]


async def rehydrated_state(
    session_db: Path, *, now_clock: FixedClock
) -> tuple[DiscoveryState, SqliteEventStore]:
    """Reopen the store and fold the lookback window (OD10); the caller owns the store."""
    store = await SqliteEventStore.open(session_db, clock=StepClock(t(200)))
    events = [
        se.event
        async for se in store.replay(
            start=now_clock.now() - CFG.rehydrate_lookback,
            types=[MarketDiscovered, MarketLifecycleChanged],
        )
    ]
    state, report = rehydrate(events)
    assert report.orphans == 0
    return state, store


def expected() -> ExpectedPoll:
    sports_text, listings = fixture_listings(CFG)
    return expected_poll(cfg=CFG, listings=listings, sports_text=sports_text, now=NOW)


async def first_run(db: Path) -> tuple[list[EventBase], list[EventBase]]:
    """One poll, CF6 shutdown. Returns (published, read back from the store)."""
    session = await start_session(db)
    try:
        report = await asyncio.wait_for(session.service.poll(), GUARD)
        assert report.errors == ()
        await asyncio.wait_for(session.service.stop(), GUARD)
        await asyncio.wait_for(session.bus.close(drain=True), GUARD)
        await asyncio.wait_for(session.recorder.stop(), GUARD)
        assert session.recorder.failed == 0
        assert session.recorder.abandoned == 0
        assert session.store.duplicate_conflicts == 0
        stored = await read_all(session.store)
    finally:
        await session.store.close()
    return list(session.bus.published), stored


# --- criterion 1 ---------------------------------------------------------------------------------


async def test_c1_store_holds_every_in_scope_market_and_lifecycle_events_parse(
    tmp_path: Path,
) -> None:
    exp = expected()
    assert len(exp.order) > 20
    _, stored = await first_run(tmp_path / "e.db")

    discovered = [e for e in stored if isinstance(e, MarketDiscovered)]
    assert len(discovered) == len(exp.order)
    assert {e.payload.market.market_id for e in discovered} == set(exp.order)
    # Book storage D1 (criterion 4): the defaults discover moneylines only. The count is the
    # 38 distinct moneyline markets across the eight league listing fixtures (236 markets in all).
    assert {e.payload.market.sports_market_type for e in discovered} == {"moneyline"}
    assert len(discovered) == 38

    lifecycle = [e for e in stored if isinstance(e, MarketLifecycleChanged)]
    assert lifecycle
    for event in lifecycle:
        assert parse_event(dump_event(event)) == event
    assert [signature(e) for e in stored] == exp.flat()


async def test_c1_cf6_shutdown_order_with_stop_first(tmp_path: Path) -> None:
    session = await start_session(tmp_path / "e.db")
    try:
        await asyncio.wait_for(session.service.poll(), GUARD)
        await session.shutdown()  # stop, bus.close(drain), recorder.stop, store.close
    finally:
        await session.store.close()  # idempotent safety net
    assert session.recorder.failed == 0
    assert session.recorder.abandoned == 0
    reopened = await SqliteEventStore.open(tmp_path / "e.db", clock=StepClock(t(300)))
    try:
        stored = await read_all(reopened)
    finally:
        await reopened.close()
    assert [signature(e) for e in stored] == expected().flat()


# --- store equals what was published -------------------------------------------------------------


async def test_store_round_trips_published_events_with_ts_and_causation(tmp_path: Path) -> None:
    published, stored = await first_run(tmp_path / "e.db")
    assert len(published) == len(stored) > 0
    assert stored == published  # same order, same event ids, payloads and raw
    assert [dump_event(e) for e in stored] == [dump_event(e) for e in published]
    assert all(e.ts == NOW for e in stored)
    assert len({e.event_id for e in stored}) == len(stored)

    last_by_market: dict[str, EventBase] = {}
    for event in stored:
        mid = market_id_of(event)
        prev = last_by_market.get(mid)
        assert event.causation_id == (None if prev is None else prev.event_id)
        last_by_market[mid] = event


# --- criterion 2 ---------------------------------------------------------------------------------


async def test_c2_restart_identical_poll_publishes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "e.db"
    published, _ = await first_run(db)

    clock = FixedClock(NOW)
    state, store = await rehydrated_state(db, now_clock=clock)
    await store.close()
    assert set(state.tracks) == {market_id_of(e) for e in published}

    session = await start_session(db, state=state, clock=clock)
    try:
        before = await session.store.last_seq()
        assert before == len(published)
        report = await asyncio.wait_for(session.service.poll(), GUARD)
        assert report.events_published == 0
        assert session.bus.published == []
        await asyncio.wait_for(session.service.stop(), GUARD)
        await asyncio.wait_for(session.bus.close(drain=True), GUARD)
        await asyncio.wait_for(session.recorder.stop(), GUARD)
        assert await session.store.last_seq() == before
        assert session.store.duplicate_conflicts == 0
        assert session.recorder.failed == 0
    finally:
        await session.store.close()


async def test_c2_rehydrated_state_matches_first_run_tracks(tmp_path: Path) -> None:
    db = tmp_path / "e.db"
    await first_run(db)
    state, store = await rehydrated_state(db, now_clock=FixedClock(NOW))
    await store.close()
    exp = expected()
    assert set(state.tracks) == set(exp.order)
    for mid, track in exp.tracks.items():
        got = state.tracks[mid]
        assert got.state is track.state
        assert got.game_start_at == track.game_start_at
        assert got.closed_since == track.closed_since


# --- criterion 3 ---------------------------------------------------------------------------------


async def test_c3_restart_then_clock_past_entry_boundary_adds_exactly_the_due_clock_transitions(
    tmp_path: Path,
) -> None:
    db = tmp_path / "e.db"
    published, _ = await first_run(db)
    last_event = {market_id_of(e): e for e in published}

    state, store = await rehydrated_state(db, now_clock=FixedClock(NOW))
    await store.close()

    watching = [
        tr
        for tr in state.tracks.values()
        if tr.state is S.WATCHING and tr.game_start_at is not None
    ]
    assert watching, "fixtures must hold a WATCHING market"
    first = min(watching, key=lambda tr: cast(datetime, tr.game_start_at))
    later = cast(datetime, first.game_start_at) - CFG.entry_lead  # inclusive boundary
    assert later > NOW

    # Expected additions: the pure clock-only step over the rehydrated tracks, in the service's
    # order (kickoff, market_id; unknown kickoffs last).
    ordered = sorted(
        state.tracks.values(),
        key=lambda tr: (
            tr.game_start_at is None,
            tr.game_start_at or datetime.min.replace(tzinfo=UTC),
            tr.info.market_id,
        ),
    )
    want: list[tuple[str, S | None, S]] = []
    for tr in ordered:
        for out in step(tr, None, now=later, cfg=CFG).outputs:
            assert isinstance(out, TransitionOut)
            want.append((tr.info.market_id, out.from_state, out.to_state))
    entry = {w[0] for w in want if w[2] is S.ENTRY_WINDOW}
    assert first.info.market_id in entry
    assert all(w[1] is S.WATCHING for w in want if w[2] is S.ENTRY_WINDOW)
    assert entry == {
        tr.info.market_id
        for tr in watching
        if cast(datetime, tr.game_start_at) - CFG.entry_lead <= later
    }

    clock = FixedClock(later)
    session = await start_session(db, state=state, clock=clock)
    try:
        before = await session.store.last_seq()
        report = await asyncio.wait_for(session.service.evaluate(), GUARD)
        assert report.gamma_calls == 0
        assert session.source.calls == []
        await asyncio.wait_for(session.service.stop(), GUARD)
        await asyncio.wait_for(session.bus.close(drain=True), GUARD)
        await asyncio.wait_for(session.recorder.stop(), GUARD)
        new = session.bus.published
        stored = await read_all(session.store)
        assert session.store.duplicate_conflicts == 0
        assert session.recorder.failed == 0
    finally:
        await session.store.close()

    assert all(isinstance(e, MarketLifecycleChanged) for e in new)
    assert [
        (e.payload.market_id, e.payload.from_state, e.payload.to_state)
        for e in new
        if isinstance(e, MarketLifecycleChanged)
    ] == want
    # Stored: the first run unchanged, then exactly the new events, in order.
    assert len(stored) == before + len(new)
    assert stored[:before] == published
    assert stored[before:] == new
    # ts and causation chains hold across the restart.
    for event in new:
        mid = market_id_of(event)
        assert event.ts == later
        assert event.causation_id == last_event[mid].event_id
        last_event[mid] = event


async def test_c3_restart_before_boundary_evaluate_publishes_nothing(tmp_path: Path) -> None:
    db = tmp_path / "e.db"
    await first_run(db)
    clock = FixedClock(NOW + timedelta(minutes=1))
    state, store = await rehydrated_state(db, now_clock=FixedClock(NOW))
    await store.close()
    session = await start_session(db, state=state, clock=clock)
    try:
        report = await asyncio.wait_for(session.service.evaluate(), GUARD)
        assert report.events_published == 0
        assert session.source.calls == []
        assert session.bus.published == []
    finally:
        await asyncio.wait_for(session.service.stop(), GUARD)
        await asyncio.wait_for(session.bus.close(drain=True), GUARD)
        await asyncio.wait_for(session.recorder.stop(), GUARD)
        await session.store.close()


# --- criterion 4 ---------------------------------------------------------------------------------


async def test_c4_no_duplicate_conflicts_across_both_runs(tmp_path: Path) -> None:
    db = tmp_path / "e.db"
    await first_run(db)  # asserts duplicate_conflicts == 0 and recorder.failed == 0
    state, store = await rehydrated_state(db, now_clock=FixedClock(NOW))
    await store.close()
    session = await start_session(db, state=state)
    try:
        await asyncio.wait_for(session.service.poll(), GUARD)
        await asyncio.wait_for(session.service.poll(), GUARD)
        await asyncio.wait_for(session.service.stop(), GUARD)
        await asyncio.wait_for(session.bus.close(drain=True), GUARD)
        await asyncio.wait_for(session.recorder.stop(), GUARD)
        assert session.store.duplicate_conflicts == 0
        assert session.recorder.failed == 0
        assert session.recorder.abandoned == 0
    finally:
        await session.store.close()
    reopened = await SqliteEventStore.open(db, clock=StepClock(t(400)))
    try:
        assert reopened.duplicate_conflicts == 0
        stored = await read_all(reopened)
    finally:
        await reopened.close()
    assert len({e.event_id for e in stored}) == len(stored)
