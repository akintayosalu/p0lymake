"""CF7: recorder write-failure policy (retry, per-event fallback, counting, trip)."""

from __future__ import annotations

import logging
from uuid import UUID

import pytest
from pydantic import ValidationError

from polymake.store import RecorderFailedError as PkgRecorderFailedError
from polymake.store.memory import MemoryEventStore
from polymake.store.recorder import Recorder, RecorderConfig, RecorderFailedError
from tests.conftest import StepClock, make_trade, t
from tests.store.fakes import FakeBus, FakeSleep, SpyStore


@pytest.fixture
def mem() -> MemoryEventStore:
    return MemoryEventStore(StepClock(t(100)))


async def stored_ids(store: MemoryEventStore) -> list[int]:
    return [se.event.event_id.int async for se in store.replay()]


def store_records(caplog: pytest.LogCaptureFixture, level: int) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name.startswith("polymake.store") and r.levelno == level]


def test_error_exported_from_package() -> None:
    assert PkgRecorderFailedError is RecorderFailedError


def test_config_defaults() -> None:
    c = RecorderConfig()
    assert (c.max_attempts, c.max_consecutive_failures, c.max_failed_events) == (3, 5, 100)


# 1
async def test_transient_failure_two_attempts_then_success(mem: MemoryEventStore) -> None:
    spy = SpyStore(mem, fail_first=2)
    sleep = FakeSleep()
    bus = FakeBus()
    rec = Recorder(bus, spy, RecorderConfig(max_attempts=3), sleep=sleep)
    await rec.start()
    for n in (1, 2, 3):
        await bus.publish(make_trade(n, ts=t(n)))
    await bus.close(drain=True)
    await rec.stop()
    assert await stored_ids(mem) == [1, 2, 3]
    assert mem.duplicate_conflicts == 0
    assert rec.failed == 0
    assert len(sleep.calls) >= 2
    assert all(c > 0 for c in sleep.calls)
    assert sleep.calls == sorted(sleep.calls)


# 2
async def test_poison_event_isolated_others_stored(
    mem: MemoryEventStore, caplog: pytest.LogCaptureFixture
) -> None:
    poison = UUID(int=3)
    spy = SpyStore(mem, reject_ids=[poison])
    bus = FakeBus()
    rec = Recorder(bus, spy, RecorderConfig(), sleep=FakeSleep())
    caplog.set_level(logging.DEBUG)
    await rec.start()
    for n in (1, 2, 3, 4, 5):
        await bus.publish(make_trade(n, ts=t(n)))
    for n in (6, 7):
        await bus.publish(make_trade(n, ts=t(n)))
    await bus.close(drain=True)
    await rec.stop()
    assert await stored_ids(mem) == [1, 2, 4, 5, 6, 7]
    assert rec.failed == 1
    errors = store_records(caplog, logging.ERROR)
    assert any(str(poison) in r.getMessage() for r in errors)
    assert not store_records(caplog, logging.CRITICAL)


# 3
async def test_always_failing_store_trips_after_consecutive_failures(
    mem: MemoryEventStore, caplog: pytest.LogCaptureFixture
) -> None:
    spy = SpyStore(mem, always_fail=True)
    bus = FakeBus()
    cfg = RecorderConfig(batch_max=5, max_attempts=2, max_consecutive_failures=3)
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    caplog.set_level(logging.DEBUG)
    await rec.start()
    for n in range(1, 21):
        await bus.publish(make_trade(n, ts=t(n)))
    with pytest.raises(RecorderFailedError) as ei:
        await rec.stop()
    assert "consecutive" in str(ei.value).lower()
    assert bus.subs[0].is_closed
    assert store_records(caplog, logging.CRITICAL)
    assert rec.failed == 0
    assert rec.abandoned >= 15
    assert await stored_ids(mem) == []


# 4
@pytest.mark.parametrize("limit,trips", [(100, False), (3, True)])
async def test_scattered_poison_trips_only_on_total_failed(
    mem: MemoryEventStore, limit: int, trips: bool
) -> None:
    # Two batches of 4, each mixing good and poison events, so `failed` is meaningful.
    poison = [UUID(int=n) for n in (2, 4, 6, 8)]
    spy = SpyStore(mem, reject_ids=poison)
    bus = FakeBus()
    cfg = RecorderConfig(batch_max=4, max_consecutive_failures=2, max_failed_events=limit)
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    await rec.start()
    for n in range(1, 9):
        await bus.publish(make_trade(n, ts=t(n)))
    await bus.close(drain=True)
    if trips:
        with pytest.raises(RecorderFailedError) as ei:
            await rec.stop()
        assert "max_failed_events" in str(ei.value) or "total" in str(ei.value).lower()
        assert bus.subs[0].is_closed
        assert rec.failed == 3
    else:
        await rec.stop()
        assert rec.failed == 4
        assert rec.abandoned == 0
        assert await stored_ids(mem) == [1, 3, 5, 7]


# 5
async def test_successful_batch_resets_consecutive_count(mem: MemoryEventStore) -> None:
    # Batches of 3: two unwritable (all poison), a good one, two unwritable, a good one.
    # Never 3 failed batches in a row, so it must not trip.
    poison = [UUID(int=n) for n in (1, 2, 3, 4, 5, 6, 10, 11, 12, 13, 14, 15)]
    spy = SpyStore(mem, reject_ids=poison)
    bus = FakeBus()
    cfg = RecorderConfig(batch_max=3, max_consecutive_failures=3, max_failed_events=100)
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    await rec.start()
    for n in range(1, 19):
        await bus.publish(make_trade(n, ts=t(n)))
    await bus.close(drain=True)
    await rec.stop()  # must not raise
    assert rec.failed == 0
    assert rec.abandoned == 12
    assert await stored_ids(mem) == [7, 8, 9, 16, 17, 18]


# 5b
async def test_mixed_batch_with_a_success_does_not_count_as_failed_batch(
    mem: MemoryEventStore,
) -> None:
    # Every batch of 3 has one poison event and two good ones: failed events accumulate,
    # but the consecutive-failed-batch counter must stay at zero.
    poison = [UUID(int=n) for n in (2, 5, 8, 11)]
    spy = SpyStore(mem, reject_ids=poison)
    bus = FakeBus()
    cfg = RecorderConfig(batch_max=3, max_consecutive_failures=1, max_failed_events=100)
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    await rec.start()
    await publish_all(bus, range(1, 13))
    await bus.close(drain=True)
    await rec.stop()  # must not raise
    assert rec.failed == 4
    assert rec.abandoned == 0


# 6
@pytest.mark.parametrize("field", ["max_attempts", "max_consecutive_failures", "max_failed_events"])
def test_new_config_fields_reject_zero_and_are_frozen(field: str) -> None:
    with pytest.raises(ValidationError):
        RecorderConfig.model_validate({field: 0})
    assert getattr(RecorderConfig.model_validate({field: 1}), field) == 1
    with pytest.raises(ValidationError):
        setattr(RecorderConfig(), field, 5)


# --- Amendment: unwritable file vs bad event ---------------------------------------------


async def publish_all(bus: FakeBus, ids: range) -> None:
    for n in ids:
        await bus.publish(make_trade(n, ts=t(n)))


# a
async def test_unwritable_store_stops_fallback_after_three_singles(
    mem: MemoryEventStore, caplog: pytest.LogCaptureFixture
) -> None:
    spy = SpyStore(mem, always_fail=True)
    bus = FakeBus()
    cfg = RecorderConfig(batch_max=10, max_attempts=3)
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    caplog.set_level(logging.DEBUG)
    await rec.start()
    await publish_all(bus, range(1, 11))
    await bus.close(drain=True)
    await rec.stop()  # one failed batch does not trip
    assert spy.batch_sizes == [10] * 3 + [1] * 3
    assert rec.abandoned == 10
    assert rec.failed == 0
    errors = store_records(caplog, logging.ERROR)
    assert len(errors) == 1
    assert "10" in errors[0].getMessage()
    assert await stored_ids(mem) == []


async def test_unwritable_batches_trip_on_consecutive_not_on_failed_events(
    mem: MemoryEventStore,
) -> None:
    spy = SpyStore(mem, always_fail=True)
    bus = FakeBus()
    cfg = RecorderConfig(
        batch_max=5, max_attempts=2, max_consecutive_failures=3, max_failed_events=2
    )
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    await rec.start()
    await publish_all(bus, range(1, 21))
    with pytest.raises(RecorderFailedError) as ei:
        await rec.stop()
    msg = str(ei.value).lower()
    assert "consecutive" in msg
    assert "max_failed_events" not in msg
    assert rec.failed == 0
    assert 15 <= rec.abandoned <= 20
    assert bus.subs[0].is_closed


# b
async def test_store_recovers_after_two_unwritable_batches(mem: MemoryEventStore) -> None:
    dead = [UUID(int=n) for n in range(1, 11)]  # the first two batches of 5
    spy = SpyStore(mem, reject_ids=dead)
    bus = FakeBus()
    cfg = RecorderConfig(batch_max=5, max_consecutive_failures=3)
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    await rec.start()
    await publish_all(bus, range(1, 21))
    await bus.close(drain=True)
    await rec.stop()  # must not raise
    assert await stored_ids(mem) == list(range(11, 21))
    assert rec.abandoned == 10
    assert rec.failed == 0


# c
async def test_bad_event_mid_batch_is_failed_not_abandoned(mem: MemoryEventStore) -> None:
    spy = SpyStore(mem, reject_ids=[UUID(int=3)])
    bus = FakeBus()
    rec = Recorder(bus, spy, RecorderConfig(batch_max=5), sleep=FakeSleep())
    await rec.start()
    await publish_all(bus, range(1, 6))
    await bus.close(drain=True)
    await rec.stop()
    assert rec.failed == 1
    assert rec.abandoned == 0
    assert await stored_ids(mem) == [1, 2, 4, 5]


async def test_poison_first_in_batch_is_not_mistaken_for_unwritable(
    mem: MemoryEventStore,
) -> None:
    spy = SpyStore(mem, reject_ids=[UUID(int=1)])
    bus = FakeBus()
    rec = Recorder(bus, spy, RecorderConfig(batch_max=5), sleep=FakeSleep())
    await rec.start()
    await publish_all(bus, range(1, 6))
    await bus.close(drain=True)
    await rec.stop()
    assert rec.failed == 1
    assert rec.abandoned == 0
    assert await stored_ids(mem) == [2, 3, 4, 5]


# d
async def test_events_dropped_at_trip_are_counted_as_abandoned(
    mem: MemoryEventStore, caplog: pytest.LogCaptureFixture
) -> None:
    spy = SpyStore(mem, reject_ids=[UUID(int=2), UUID(int=3)])
    bus = FakeBus()
    cfg = RecorderConfig(batch_max=5, max_failed_events=2)
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    caplog.set_level(logging.DEBUG)
    await rec.start()
    # Publish exactly the 5 events the recorder pulls so nothing stays queued at trip time.
    await publish_all(bus, range(1, 6))
    with pytest.raises(RecorderFailedError):
        await rec.stop()
    stored = await stored_ids(mem)
    assert stored == [1]
    assert rec.failed == 2
    # events 4 and 5 were never attempted
    assert rec.abandoned == 2
    assert rec.failed + rec.abandoned + len(stored) == 5
    assert all(n not in (2, 3) for n in stored)
    critical = store_records(caplog, logging.CRITICAL)
    assert critical
    assert any(str(rec.abandoned) in r.getMessage() for r in critical)


# f: exact accounting when the trip happens mid-batch
async def test_exact_accounting_when_trip_happens_mid_batch(
    mem: MemoryEventStore, caplog: pytest.LogCaptureFixture
) -> None:
    # events 0 and 1 (ids 1, 2) fail; events 2-4 (ids 3-5) would succeed.
    spy = SpyStore(mem, reject_ids=[UUID(int=1), UUID(int=2)])
    bus = FakeBus()
    cfg = RecorderConfig(batch_max=5, max_failed_events=1)
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    caplog.set_level(logging.DEBUG)
    await rec.start()
    await publish_all(bus, range(1, 6))
    with pytest.raises(RecorderFailedError):
        await rec.stop()
    stored = await stored_ids(mem)
    assert stored == [3]
    assert rec.failed == 1
    assert rec.abandoned == 3
    critical = store_records(caplog, logging.CRITICAL)
    assert critical
    assert any(str(rec.abandoned) in r.getMessage() for r in critical)


# g: small batches that cannot be written at all
@pytest.mark.parametrize("batch_max", [1, 2])
async def test_small_unwritable_batches_are_abandoned_and_trip_on_consecutive(
    mem: MemoryEventStore, batch_max: int
) -> None:
    spy = SpyStore(mem, always_fail=True)
    bus = FakeBus()
    cfg = RecorderConfig(
        batch_max=batch_max, max_attempts=2, max_consecutive_failures=3, max_failed_events=1
    )
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    await rec.start()
    await publish_all(bus, range(1, 11))
    with pytest.raises(RecorderFailedError) as ei:
        await rec.stop()
    msg = str(ei.value).lower()
    assert "consecutive" in msg
    assert "max_failed_events" not in msg
    assert rec.failed == 0
    assert rec.abandoned >= 3 * batch_max
    assert await stored_ids(mem) == []
    assert bus.subs[0].is_closed


# h: two failures then a success inside one batch resets the consecutive counter
async def test_two_single_failures_then_success_does_not_trip(mem: MemoryEventStore) -> None:
    spy = SpyStore(mem, reject_ids=[UUID(int=1), UUID(int=2)])
    bus = FakeBus()
    cfg = RecorderConfig(batch_max=4, max_consecutive_failures=1, max_failed_events=100)
    rec = Recorder(bus, spy, cfg, sleep=FakeSleep())
    await rec.start()
    await publish_all(bus, range(1, 5))
    await bus.close(drain=True)
    await rec.stop()  # must not raise
    assert rec.failed == 2
    assert rec.abandoned == 0
    assert await stored_ids(mem) == [3, 4]


# e
def test_abandoned_is_read_only_and_zero_by_default() -> None:
    rec = Recorder(FakeBus(), MemoryEventStore(StepClock(t(100))), sleep=FakeSleep())
    assert rec.abandoned == 0
    assert isinstance(rec.abandoned, int)
    with pytest.raises(AttributeError):
        rec.abandoned = 5  # type: ignore[misc]
