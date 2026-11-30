"""S13: ``DiscoveryService.run()``, wake-up scheduling and ``stop()``.

Plan: docs/plans/phase1-discovery.md.

Interface under test (``polymake.discovery.service``):
``await service.run(*, sleep=asyncio.sleep)`` and ``await service.stop()``; ``run`` calls
``self.poll()`` and ``self.evaluate()`` (the tests wrap those two methods to inject failures) and
passes the sleep duration in seconds as the only argument of ``sleep``.

Nothing here sleeps for real. The injected ``sleep`` advances a ``FixedClock`` and yields once,
and the run is ended by calling ``stop()`` from inside it once the simulated end time is reached
(the ``stop`` then has to interrupt that very sleep). ``asyncio.wait_for`` is only a hang guard.

Assumptions the plan leaves open (see the report): after a failed ``poll`` the next poll is due
``poll_interval`` later (no hot loop); the first ``poll`` happens before any ``sleep``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timedelta
from typing import Any

import pytest

import polymake.discovery.service as service_module
from polymake.contracts.bus import BusClosedError
from polymake.discovery.config import DiscoveryConfig, LeagueConfig
from polymake.discovery.model import Track
from polymake.discovery.service import DiscoveryConfigError, DiscoveryService, TickReport
from polymake.events import EventBase, LifecycleState, MarketLifecycleChanged, Sport
from tests.conftest import FixedClock
from tests.discovery.service_helpers import (
    EMPTY_PAGE,
    NOW,
    Call,
    RecordingBus,
    ScriptedGammaSource,
    market_id_of,
    read_fixture,
    signature,
    state_of,
    synthetic_track,
)

S = LifecycleState
H = timedelta(hours=1)
M = timedelta(minutes=1)
NBA_TAG = 745
NBA_ONLY = DiscoveryConfig(leagues=(LeagueConfig(code="nba", sport=Sport.NBA),))
"""One league with an empty listing: the only markets are the tracks the test seeds."""


def _build(
    *tracks: Track,
    cfg: DiscoveryConfig = NBA_ONLY,
    bus: RecordingBus | None = None,
    leagues_listing: bool = True,
) -> tuple[DiscoveryService, ScriptedGammaSource, RecordingBus, FixedClock]:
    clock = FixedClock(NOW)
    source = ScriptedGammaSource(
        sports_text=read_fixture("sports.json"),
        listings={NBA_TAG: {None: EMPTY_PAGE}} if leagues_listing else {},
        stamp=clock.now,
    )
    the_bus = bus if bus is not None else RecordingBus()
    service = DiscoveryService(source, the_bus, clock, cfg, state=state_of(*tracks))
    return service, source, the_bus, clock


async def _run_until(
    service: DiscoveryService,
    clock: FixedClock,
    *,
    end: datetime,
    inclusive: bool,
    max_sleeps: int | None = None,
) -> list[float]:
    """Run until the next wake would pass ``end`` (``>= end`` if not ``inclusive``)."""
    sleeps: list[float] = []
    stoppers: list[asyncio.Task[None]] = []

    async def sleep(delay: float) -> None:
        wake = clock.now() + timedelta(seconds=delay)
        too_many = max_sleeps is not None and len(sleeps) >= max_sleeps
        if too_many or (wake > end if inclusive else wake >= end):
            stoppers.append(asyncio.get_running_loop().create_task(service.stop()))
            await asyncio.get_running_loop().create_future()  # only stop() can end this sleep
            return
        sleeps.append(delay)
        clock.set(wake)
        await asyncio.sleep(0)

    await asyncio.wait_for(service.run(sleep=sleep), timeout=5)
    await asyncio.gather(*stoppers)
    return sleeps


def _times(source: ScriptedGammaSource, kind: str) -> list[datetime | None]:
    return [c.at for c in source.of_kind(kind)]


# --- criterion 3 and 4 --------------------


async def test_s13_c3_polls_hourly_and_evaluates_exactly_at_the_boundary() -> None:
    track = synthetic_track("t1", state=S.WATCHING, kickoff=NOW + 12 * H + 10 * M)
    service, source, bus, clock = _build(track)
    sleeps = await _run_until(service, clock, end=NOW + 2 * H, inclusive=True)
    assert _times(source, "sports") == [NOW]
    assert _times(source, "list_events") == [NOW, NOW + H, NOW + 2 * H]
    # the poll re-fetches the unlisted track; the evaluate at T0+10min makes no Gamma call at all
    assert {t for t in _times(source, "get_markets")} <= {NOW, NOW + H, NOW + 2 * H}
    assert [signature(e) for e in bus.events] == [
        ("market.lifecycle_changed", "t1", S.WATCHING, S.ENTRY_WINDOW)
    ]
    assert bus.events[0].ts == NOW + 10 * M
    assert sleeps == [600, 3000, 3600]


async def test_s13_c4_a_kickoff_between_polls_fires_at_exactly_that_time_from_evaluate() -> None:
    kickoff = NOW + H + timedelta(seconds=30)
    track = synthetic_track("t1", state=S.ENTRY_WINDOW, kickoff=kickoff)
    service, source, bus, clock = _build(track)
    sleeps = await _run_until(service, clock, end=kickoff, inclusive=True)
    assert [signature(e) for e in bus.events] == [
        ("market.lifecycle_changed", "t1", S.ENTRY_WINDOW, S.IN_PLAY)
    ]
    assert bus.events[0].ts == kickoff
    assert _times(source, "list_events") == [NOW, NOW + H]
    assert sleeps == [3600, 30]


async def test_s13_a_boundary_exactly_at_a_poll_time_is_handled_once_by_the_poll() -> None:
    track = synthetic_track("t1", state=S.WATCHING, kickoff=NOW + H + 12 * H)
    service, source, bus, clock = _build(track)
    await _run_until(service, clock, end=NOW + H, inclusive=True)
    assert _times(source, "list_events") == [NOW, NOW + H]
    assert [signature(e) for e in bus.events] == [
        ("market.lifecycle_changed", "t1", S.WATCHING, S.ENTRY_WINDOW)
    ]
    assert bus.events[0].ts == NOW + H


async def test_s13_c1_with_no_tracks_the_loop_sleeps_until_the_next_poll() -> None:
    service, source, bus, clock = _build()
    sleeps = await _run_until(service, clock, end=NOW + 3 * H, inclusive=True)
    assert sleeps == [3600, 3600, 3600]
    assert _times(source, "list_events") == [NOW, NOW + H, NOW + 2 * H, NOW + 3 * H]
    assert bus.events == []


async def test_s13_a_configured_poll_interval_is_used() -> None:
    cfg = DiscoveryConfig(leagues=NBA_ONLY.leagues, poll_interval=timedelta(minutes=20))
    service, source, _, clock = _build(cfg=cfg)
    sleeps = await _run_until(service, clock, end=NOW + H, inclusive=True)
    assert sleeps == [1200, 1200, 1200]
    assert _times(source, "list_events") == [NOW + k * 20 * M for k in range(4)]


# --- criterion 5: Gamma volume --------------------


async def test_s13_c5_a_simulated_day_costs_at_most_25_listing_calls_whatever_the_boundaries() -> (
    None
):
    tracks = [
        synthetic_track(
            f"t{k:02d}", state=S.WATCHING, kickoff=NOW + 12 * H + k * 7 * M + timedelta(seconds=13)
        )
        for k in range(30)
    ]
    service, source, bus, clock = _build(*tracks)
    await _run_until(service, clock, end=NOW + 24 * H, inclusive=False)
    gamma = len(source.of_kind("sports")) + len(source.of_kind("list_events"))
    assert len(source.of_kind("sports")) == 1
    assert len(source.of_kind("list_events")) == 24  # T0, T0+1h ... T0+23h
    assert gamma <= 25
    # every boundary fired on time, none waited for a poll
    got = sorted(
        (e.payload.market_id, e.payload.to_state.value, e.ts)
        for e in bus.events
        if isinstance(e, MarketLifecycleChanged)
    )
    want = sorted(
        item
        for k in range(30)
        for item in (
            (f"t{k:02d}", "entry_window", NOW + k * 7 * M + timedelta(seconds=13)),
            (f"t{k:02d}", "in_play", NOW + 12 * H + k * 7 * M + timedelta(seconds=13)),
        )
    )
    assert got == want
    polls = {NOW + k * H for k in range(24)}
    assert {t for t in _times(source, "list_events")} == polls


# --- criterion 6 and 7: failures --------------------


async def test_s13_c6_a_poll_that_raises_is_logged_and_the_loop_continues(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, source, _, clock = _build()
    real_poll = service.poll
    calls: list[datetime] = []

    async def flaky_poll() -> TickReport:
        calls.append(clock.now())
        if len(calls) == 1:
            raise RuntimeError("boom")
        return await real_poll()

    monkeypatch.setattr(service, "poll", flaky_poll)
    with caplog.at_level(logging.ERROR, logger="polymake.discovery"):
        sleeps = await _run_until(service, clock, end=NOW + H, inclusive=True)
    assert calls == [NOW, NOW + H]
    assert sleeps[0] == 3600  # no hot loop: the failed poll still counts as the scheduled one
    errors = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and r.name.startswith("polymake.discovery")
    ]
    assert errors
    assert len(source.of_kind("list_events")) == 1


async def test_s13_c7_bus_closed_during_poll_ends_run_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _, _, _ = _build()
    calls = 0

    async def closed_poll() -> TickReport:
        nonlocal calls
        calls += 1
        raise BusClosedError("closed")

    monkeypatch.setattr(service, "poll", closed_poll)

    async def never(delay: float) -> None:
        raise AssertionError("must not sleep after the bus closed")

    assert await asyncio.wait_for(service.run(sleep=never), timeout=5) is None
    assert calls == 1


async def test_s13_c7_bus_closed_during_evaluate_ends_run_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    track = synthetic_track("t1", state=S.WATCHING, kickoff=NOW + 12 * H + 10 * M)
    service, _, _, clock = _build(track)
    seen: list[datetime] = []

    async def closed_evaluate() -> TickReport:
        seen.append(clock.now())
        raise BusClosedError("closed")

    monkeypatch.setattr(service, "evaluate", closed_evaluate)

    async def sleep(delay: float) -> None:
        clock.set(clock.now() + timedelta(seconds=delay))
        await asyncio.sleep(0)

    assert await asyncio.wait_for(service.run(sleep=sleep), timeout=5) is None
    assert seen == [NOW + 10 * M]


async def test_s13_c7_a_real_bus_closing_mid_publish_ends_run_cleanly() -> None:
    track = synthetic_track("t1", state=S.WATCHING, kickoff=NOW + 12 * H + 10 * M)
    bus = RecordingBus(fail_at=1)
    service, _, _, clock = _build(track, bus=bus)

    async def sleep(delay: float) -> None:
        clock.set(clock.now() + timedelta(seconds=delay))
        await asyncio.sleep(0)

    assert await asyncio.wait_for(service.run(sleep=sleep), timeout=5) is None
    assert bus.events == []
    assert bus.attempts == 1


async def test_s13_a_config_error_propagates_out_of_run() -> None:
    cfg = DiscoveryConfig(leagues=(LeagueConfig(code="zzz-not-a-league", sport=Sport.SOCCER),))
    service, _, bus, _ = _build(cfg=cfg)

    async def never(delay: float) -> None:
        raise AssertionError("must not sleep")

    with pytest.raises(DiscoveryConfigError):
        await asyncio.wait_for(service.run(sleep=never), timeout=5)
    assert bus.events == []


# --- criterion 8 and 9: stop --------------------


async def test_s13_c8_stop_before_run_makes_run_return_without_polling() -> None:
    service, source, bus, _ = _build()
    await service.stop()
    await service.stop()  # idempotent

    async def never(delay: float) -> None:
        raise AssertionError("must not sleep")

    await asyncio.wait_for(service.run(sleep=never), timeout=5)
    assert source.calls == []
    assert bus.events == []


async def test_s13_c8_stop_after_run_has_finished_is_harmless() -> None:
    service, _, _, clock = _build()
    await _run_until(service, clock, end=NOW, inclusive=True)
    await service.stop()
    await service.stop()


async def test_s13_c9_stop_interrupts_a_long_sleep_and_nothing_is_published_afterwards() -> None:
    track = synthetic_track("t1", state=S.WATCHING, kickoff=NOW + 12 * H + 10 * M)
    service, source, bus, clock = _build(track)
    sleeping = asyncio.Event()
    requested: list[float] = []

    async def long_sleep(delay: float) -> None:
        requested.append(delay)
        sleeping.set()
        await asyncio.get_running_loop().create_future()  # never completes by itself

    task = asyncio.create_task(service.run(sleep=long_sleep))
    await asyncio.wait_for(sleeping.wait(), timeout=1)
    published, calls = len(bus.events), len(source.calls)
    await service.stop()
    clock.set(NOW + 5 * H)  # even if time moved on, nothing more may happen
    await asyncio.wait_for(task, timeout=1)
    assert task.exception() is None
    assert len(bus.events) == published
    assert len(source.calls) == calls
    assert requested == [600]


async def test_s13_c9_stop_during_a_poll_lets_it_finish_and_then_returns() -> None:
    clock = FixedClock(NOW)
    holder: list[DiscoveryService] = []
    stopped: list[bool] = []

    async def stop_on_listing(call: Call) -> None:
        if not stopped:
            stopped.append(True)
            await holder[0].stop()

    source = ScriptedGammaSource(
        sports_text=read_fixture("sports.json"),
        listings={NBA_TAG: {None: EMPTY_PAGE}},
        stamp=clock.now,
        on_call=stop_on_listing,
    )
    service = DiscoveryService(source, RecordingBus(), clock, NBA_ONLY, state=state_of())
    holder.append(service)
    slept: list[float] = []

    async def sleep(delay: float) -> None:
        slept.append(delay)
        clock.set(clock.now() + timedelta(seconds=delay))
        await asyncio.sleep(0)

    await asyncio.wait_for(service.run(sleep=sleep), timeout=5)
    assert len(source.of_kind("list_events")) == 1  # the poll in progress completed
    clock.set(NOW + 10 * H)
    assert len(source.of_kind("list_events")) == 1  # and no further poll


# --- reviewer follow-ups ----------------------------------------------------------------------


def _failing_build_for(monkeypatch: pytest.MonkeyPatch, market_id: str) -> list[int]:
    """Make ``build_events`` raise ``ValueError`` for one market. Returns its attempt counter."""
    real = service_module.build_events
    attempts: list[int] = []

    def build(outputs: Any, *, track_before: Track | None, obs: Any, clock: Any) -> Any:
        if track_before is not None and track_before.info.market_id == market_id:
            attempts.append(1)
            raise ValueError("scripted: this market's events cannot be built")
        return real(outputs, track_before=track_before, obs=obs, clock=clock)

    monkeypatch.setattr(service_module, "build_events", build)
    return attempts


async def test_s13_a_market_that_cannot_be_built_is_skipped_alone_until_the_next_poll(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    kick = NOW + 12 * H
    tracks = [
        synthetic_track("x-bad", state=S.WATCHING, kickoff=kick + 5 * M),
        synthetic_track("y-ok", state=S.WATCHING, kickoff=kick + 10 * M),
        synthetic_track("z-ok", state=S.WATCHING, kickoff=kick + 20 * M),
    ]
    attempts = _failing_build_for(monkeypatch, "x-bad")
    service, source, bus, clock = _build(*tracks)
    with caplog.at_level(logging.ERROR, logger="polymake.discovery"):
        await _run_until(service, clock, end=NOW + 30 * M, inclusive=True)
    # the others still fire exactly on time, not at the next poll
    assert [(signature(e), e.ts) for e in bus.events] == [
        (("market.lifecycle_changed", "y-ok", S.WATCHING, S.ENTRY_WINDOW), NOW + 10 * M),
        (("market.lifecycle_changed", "z-ok", S.WATCHING, S.ENTRY_WINDOW), NOW + 20 * M),
    ]
    assert len(attempts) == 1  # skipped (not retried) at the later evaluates
    assert _times(source, "list_events") == [NOW]
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert service.state.tracks["x-bad"].state is S.WATCHING


async def test_s13_a_skipped_market_is_tried_again_by_the_next_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kick = NOW + 12 * H
    tracks = [
        synthetic_track("x-bad", state=S.WATCHING, kickoff=kick + 5 * M),
        synthetic_track("y-ok", state=S.WATCHING, kickoff=kick + 10 * M),
    ]
    attempts = _failing_build_for(monkeypatch, "x-bad")
    service, source, bus, clock = _build(*tracks)
    await _run_until(service, clock, end=NOW + H, inclusive=True)
    assert _times(source, "list_events") == [NOW, NOW + H]
    assert len(attempts) == 2  # the evaluate at T0+5min, then the poll at T0+1h
    assert [market_id_of(e) for e in bus.events] == ["y-ok"]


@pytest.mark.parametrize("kind", ["poll", "evaluate"])
async def test_s13_a_build_error_is_logged_at_error_and_does_not_commit_the_market(
    kind: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    bad = synthetic_track("x-bad", state=S.WATCHING, kickoff=NOW + 6 * H)
    good = synthetic_track("y-ok", state=S.WATCHING, kickoff=NOW + 6 * H + M)
    _failing_build_for(monkeypatch, "x-bad")
    service, _, bus, _ = _build(bad, good)
    with caplog.at_level(logging.ERROR, logger="polymake.discovery"):
        report = await (service.poll() if kind == "poll" else service.evaluate())
    assert any(
        r.levelno == logging.ERROR and r.name.startswith("polymake.discovery")
        for r in caplog.records
    )
    assert len(report.errors) == 1
    assert [market_id_of(e) for e in bus.events] == ["y-ok"]
    assert service.state.tracks["x-bad"] == bad  # not committed
    assert service.state.tracks["y-ok"].state is S.ENTRY_WINDOW


async def test_s13_the_loop_does_not_spin_when_next_boundary_says_now_but_nothing_publishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, source, bus, clock = _build()

    def always_now(state: object, *, now: datetime, cfg: object) -> datetime:
        return now

    monkeypatch.setattr(service_module, "next_boundary", always_now)
    real_evaluate = service.evaluate
    evaluated: list[datetime] = []

    async def counting_evaluate() -> TickReport:
        evaluated.append(clock.now())
        return await real_evaluate()

    monkeypatch.setattr(service, "evaluate", counting_evaluate)
    sleeps = await _run_until(service, clock, end=NOW + 3 * H, inclusive=True, max_sleeps=50)
    assert bus.events == []
    assert len(sleeps) < 50, "the loop kept waking without making progress"
    assert len(set(evaluated)) == len(evaluated), "evaluate ran twice at the same now"
    assert len(evaluated) <= 5
    assert all(delay > 0 for delay in sleeps)
    assert len(source.of_kind("list_events")) <= 4  # still at most one listing per interval


class _GatedBus(RecordingBus):
    """``publish`` blocks until ``release`` is set; ``entered`` is set when it is reached."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def publish(self, event: EventBase) -> None:
        self.entered.set()
        await self.release.wait()
        await super().publish(event)


async def _turns(n: int = 10) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


async def test_s13_stop_from_another_task_waits_for_the_tick_in_publish_to_finish() -> None:
    track = synthetic_track("t1", state=S.WATCHING, kickoff=NOW + 6 * H)
    bus = _GatedBus()
    service, _, _, _ = _build(track, bus=bus)
    slept: list[float] = []

    async def sleep(delay: float) -> None:
        slept.append(delay)
        await asyncio.get_running_loop().create_future()

    run_task = asyncio.create_task(service.run(sleep=sleep))
    await asyncio.wait_for(bus.entered.wait(), timeout=1)
    stop_task = asyncio.create_task(service.stop())
    await _turns()
    assert not stop_task.done(), "stop() returned while a tick was still publishing"
    assert not run_task.done()
    bus.release.set()
    await asyncio.wait_for(asyncio.gather(stop_task, run_task), timeout=1)
    published = len(bus.events)
    assert published == 1  # the in-flight publish completed
    assert slept == []  # and the loop did not go back to sleep
    await _turns()
    assert len(bus.events) == published  # nothing after stop() returned


async def test_s13_stop_with_a_timeout_returns_and_logs_a_warning_when_the_tick_is_stuck(
    caplog: pytest.LogCaptureFixture,
) -> None:
    if "timeout" not in inspect.signature(DiscoveryService.stop).parameters:
        pytest.skip("stop() has no timeout parameter")
    track = synthetic_track("t1", state=S.WATCHING, kickoff=NOW + 6 * H)
    bus = _GatedBus()
    service, _, _, _ = _build(track, bus=bus)

    async def sleep(delay: float) -> None:
        await asyncio.get_running_loop().create_future()

    run_task = asyncio.create_task(service.run(sleep=sleep))
    await asyncio.wait_for(bus.entered.wait(), timeout=1)
    with caplog.at_level(logging.WARNING, logger="polymake.discovery"):
        await asyncio.wait_for(service.stop(timeout=0.0), timeout=1)  # type: ignore[call-arg]
    assert any(
        r.levelno == logging.WARNING and r.name.startswith("polymake.discovery")
        for r in caplog.records
    )
    assert not run_task.done()
    bus.release.set()
    await asyncio.wait_for(run_task, timeout=1)
