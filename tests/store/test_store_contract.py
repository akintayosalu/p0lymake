"""S13: shared EventStore contract suite, run against Memory and SQLite (plan S13 criteria 1-18)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

import pytest
from pydantic import BaseModel

from polymake.contracts.store import STORE_LOGGER_NAME, EventStore, StoredEvent
from polymake.events import MarketDiscovered, MarketLifecycleChanged, TradeObserved
from polymake.events.base import EventBase
from polymake.events.primitives import Component
from tests.conftest import T0, make_discovered, make_lifecycle, make_trade, t


class _Payload(BaseModel):
    x: int


async def collect(store: EventStore, **kwargs: object) -> list[StoredEvent]:
    return [se async for se in store.replay(**kwargs)]  # type: ignore[arg-type]


def ids(stored: list[StoredEvent]) -> list[int]:
    return [se.event.event_id.int for se in stored]


def store_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.name == STORE_LOGGER_NAME and r.levelno >= logging.WARNING
    ]


# 1
async def test_empty_store(store: EventStore) -> None:
    assert await store.last_seq() == 0
    assert store.duplicate_conflicts == 0
    assert await collect(store) == []


# 2
async def test_append_returns_sequential_seq(store: EventStore) -> None:
    assert await store.append(make_trade(1)) == 1
    assert await store.append(make_trade(2)) == 2
    assert await store.last_seq() == 2


# 3
async def test_identical_duplicate_is_noop(
    store: EventStore, caplog: pytest.LogCaptureFixture
) -> None:
    e1 = make_trade(1)
    await store.append(e1)
    await store.append(make_trade(2))
    with caplog.at_level(logging.DEBUG, logger=STORE_LOGGER_NAME):
        assert await store.append(e1) == 1
    assert await store.last_seq() == 2
    assert store.duplicate_conflicts == 0
    assert store_warnings(caplog) == []
    assert len(await collect(store)) == 2


# 4
async def test_conflicting_duplicate_keeps_original_and_warns(
    store: EventStore, caplog: pytest.LogCaptureFixture
) -> None:
    e1 = make_trade(1, size="10")
    await store.append(e1)
    await store.append(make_trade(2))
    with caplog.at_level(logging.DEBUG, logger=STORE_LOGGER_NAME):
        assert await store.append(make_trade(1, size="99")) == 1
    assert await store.last_seq() == 2
    assert store.duplicate_conflicts == 1
    warnings = store_warnings(caplog)
    assert len(warnings) == 1
    assert str(e1.event_id) in warnings[0].getMessage()
    first = (await collect(store))[0]
    assert first.event == e1


# 5
async def test_second_conflict_counts_again(store: EventStore) -> None:
    await store.append(make_trade(1, size="10"))
    await store.append(make_trade(1, size="11"))
    await store.append(make_trade(1, size="12"))
    assert store.duplicate_conflicts == 2
    assert await store.last_seq() == 1


# 6
async def test_append_many(store: EventStore) -> None:
    await store.append(make_trade(1))
    await store.append(make_trade(2))
    assert await store.append_many([make_trade(3), make_trade(4)]) == [3, 4]
    assert await store.append_many([]) == []
    assert await store.last_seq() == 4


# 7
async def test_append_many_duplicates_within_batch(store: EventStore) -> None:
    for n in range(1, 5):
        await store.append(make_trade(n))
    assert await store.append_many([make_trade(5), make_trade(5)]) == [5, 5]
    assert store.duplicate_conflicts == 0
    assert await store.last_seq() == 5
    assert await store.append_many([make_trade(6, size="1"), make_trade(6, size="2")]) == [6, 6]
    assert store.duplicate_conflicts == 1
    assert await store.last_seq() == 6
    stored = await collect(store)
    assert len(stored) == 6
    e6 = next(se.event for se in stored if se.event.event_id.int == 6)
    assert e6 == make_trade(6, size="1")


# 8
async def test_replay_roundtrip_and_recorded_at_from_clock(store: EventStore) -> None:
    e1 = make_trade(1, ts=t(1), raw="rawmsg")
    e2 = make_lifecycle(2, ts=t(2))
    await store.append(e1)
    await store.append(e2)
    stored = await collect(store)
    assert [se.event for se in stored] == [e1, e2]
    assert type(stored[0].event) is TradeObserved
    assert type(stored[1].event) is MarketLifecycleChanged
    assert [se.seq for se in stored] == [1, 2]
    assert stored[0].recorded_at == t(100)
    assert stored[1].recorded_at == t(100) + timedelta(microseconds=1)


# 9
async def test_recorded_at_independent_of_ts(store: EventStore) -> None:
    await store.append(make_trade(1, ts=t(0)))
    (se,) = await collect(store)
    assert se.event.ts == t(0)
    assert se.recorded_at == t(100)


async def _seed_t0_to_t3(store: EventStore) -> None:
    for n in range(4):
        await store.append(make_trade(n + 1, ts=t(n)))


# 10
async def test_range_start_inclusive_end_exclusive(store: EventStore) -> None:
    await _seed_t0_to_t3(store)
    assert [se.event.ts for se in await collect(store, start=t(1), end=t(3))] == [t(1), t(2)]
    assert len(await collect(store, start=None, end=None)) == 4
    assert [se.event.ts for se in await collect(store, start=t(2))] == [t(2), t(3)]
    assert [se.event.ts for se in await collect(store, end=t(2))] == [t(0), t(1)]


# 11
@pytest.mark.parametrize("which", ["start", "end"])
async def test_naive_bound_rejected(store: EventStore, which: str) -> None:
    await _seed_t0_to_t3(store)
    naive = datetime(2026, 11, 27, 12, 0, 1)  # noqa: DTZ001 (deliberately naive)
    with pytest.raises(ValueError):
        await collect(store, **{which: naive})


# 12
async def test_type_filter(store: EventStore) -> None:
    await store.append(make_trade(1, ts=t(0)))
    await store.append(make_lifecycle(2, ts=t(1)))
    await store.append(make_trade(3, ts=t(2)))
    assert ids(await collect(store, types=[TradeObserved])) == [1, 3]
    assert ids(await collect(store, types=[TradeObserved, MarketLifecycleChanged])) == [1, 2, 3]
    assert await collect(store, types=[]) == []


# 13
async def test_ordering_by_ts_then_seq(store: EventStore) -> None:
    await store.append(make_trade(1, ts=t(2)))
    await store.append(make_trade(2, ts=t(0)))
    await store.append(make_trade(3, ts=t(1)))
    stored = await collect(store)
    assert [se.event.ts for se in stored] == [t(0), t(1), t(2)]
    assert [se.seq for se in stored] == [2, 3, 1]


async def test_equal_ts_ordered_by_seq(store: EventStore) -> None:
    await store.append(make_trade(9, ts=t(1)))
    await store.append(make_trade(3, ts=t(1)))
    await store.append(make_trade(5, ts=t(1)))
    assert [se.seq for se in await collect(store)] == [1, 2, 3]
    assert ids(await collect(store)) == [9, 3, 5]


# 14
async def test_after_seq(store: EventStore) -> None:
    await store.append(make_trade(1, ts=t(5)))
    await store.append(make_trade(2, ts=t(4)))
    await store.append(make_trade(3, ts=t(3)))
    await store.append(make_trade(4, ts=t(1)))
    await store.append(make_trade(5, ts=t(2)))
    stored = await collect(store, after_seq=2)
    assert [se.seq for se in stored] == [4, 5, 3]


# 15
async def test_snapshot_ignores_appends_during_iteration(store: EventStore) -> None:
    for n in range(1, 4):
        await store.append(make_trade(n, ts=t(10 + n)))
    seen: list[int] = []
    appended = False
    async for se in store.replay(batch_size=1):
        seen.append(se.seq)
        if not appended:
            appended = True
            await store.append(make_trade(99, ts=t(50)))  # after the cursor: only the HWM hides it
    assert seen == [1, 2, 3]
    assert await store.last_seq() == 4


# 16
async def test_batch_size_pages_all_events_in_order(store: EventStore) -> None:
    for n in range(1, 6):
        await store.append(make_trade(n, ts=t(n % 3)))
    expected = ids(await collect(store))
    assert len(expected) == 5
    assert ids(await collect(store, batch_size=2)) == expected
    assert ids(await collect(store, batch_size=1)) == expected
    assert expected == [3, 1, 4, 2, 5]  # ts t0: 3; t1: 1,4; t2: 2,5


@pytest.mark.parametrize("bad", [0, -1])
async def test_batch_size_below_one_rejected(store: EventStore, bad: int) -> None:
    await store.append(make_trade(1))
    with pytest.raises(ValueError):
        await collect(store, batch_size=bad)


# 17
async def test_append_after_close_raises(store: EventStore) -> None:
    await store.close()
    with pytest.raises(RuntimeError):
        await store.append(make_trade(1))


# 18
@pytest.mark.parametrize("name", ["update", "delete", "truncate"])
def test_no_mutation_api(store: EventStore, name: str) -> None:
    assert not hasattr(store, name)


class _Unregistered(EventBase):
    type: Literal["test.unregistered"] = "test.unregistered"
    schema_version: Literal[1] = 1
    payload: _Payload


# S12/S13: unregistered event types are rejected at append, nothing stored
async def test_unregistered_event_type_rejected(store: EventStore) -> None:
    await store.append(make_trade(1))
    bad = _Unregistered(
        event_id=UUID(int=500), ts=T0, source=Component.MARKETDATA, payload=_Payload(x=1)
    )
    with pytest.raises(ValueError):  # UnknownEventTypeError subclasses ValueError
        await store.append(bad)
    with pytest.raises(ValueError):
        await store.append_many([make_trade(2), bad])
    assert await store.last_seq() == 1
    assert ids(await collect(store)) == [1]


# Multi-type paging
async def _seed_three_types(store: EventStore) -> list[StoredEvent]:
    tss = [5, 1, 3, 3, 0, 4, 2, 5, 1, 4, 2, 0]
    makers = [make_trade, make_lifecycle, make_discovered]
    for n, ts in enumerate(tss, start=1):
        await store.append(makers[n % 3](n, ts=t(ts)))
    return await collect(store)


@pytest.mark.parametrize("batch_size", [1, 2, 3])
async def test_multi_type_paging_exact_and_ordered(store: EventStore, batch_size: int) -> None:
    everything = await _seed_three_types(store)
    assert len(everything) == 12
    wanted = (TradeObserved, MarketDiscovered)
    expected = [se.seq for se in everything if isinstance(se.event, wanted)]
    assert len(expected) == 8
    got = await collect(store, types=list(wanted), batch_size=batch_size)
    assert [se.seq for se in got] == expected
    assert len(set(expected)) == len(got)


@pytest.mark.parametrize("batch_size", [1, 2])
async def test_multi_type_paging_with_range_through_middle(
    store: EventStore, batch_size: int
) -> None:
    everything = await _seed_three_types(store)
    wanted = (MarketLifecycleChanged, TradeObserved)
    expected = [
        se.seq for se in everything if isinstance(se.event, wanted) and t(2) <= se.event.ts < t(5)
    ]
    assert expected
    got = await collect(store, types=list(wanted), start=t(2), end=t(5), batch_size=batch_size)
    assert [se.seq for se in got] == expected


# Snapshot timing: the high-water mark is taken when iteration starts, not at replay().
async def test_snapshot_taken_when_iteration_starts(store: EventStore) -> None:
    await store.append(make_trade(1, ts=t(1)))
    it = store.replay()
    await store.append(make_trade(2, ts=t(2)))
    collected = [se async for se in it]
    assert [se.event.event_id.int for se in collected] == [1, 2]


async def test_append_after_first_yielded_row_not_included(store: EventStore) -> None:
    await store.append(make_trade(1, ts=t(1)))
    await store.append(make_trade(2, ts=t(2)))
    seen: list[int] = []
    it = store.replay(batch_size=1)
    async for se in it:
        seen.append(se.seq)
        if len(seen) == 1:
            await store.append(make_trade(3, ts=t(0)))
    assert seen == [1, 2]
