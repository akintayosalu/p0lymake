"""S8: EventStore Protocol and StoredEvent (plan section 2.5, O4, O7).

Reusable behavioural suites against real stores are S13, not here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.contracts.store import EventStore, StoredEvent, StoreFormatError
from polymake.events.base import EventBase
from polymake.events.marketdata import BookDelta, TradeObserved
from tests.conftest import T0, make_trade, t

GOLDEN = Path(__file__).resolve().parent.parent / "fixtures" / "events" / "golden"


class FakeStore:
    def __init__(self) -> None:
        self._conflicts = 0

    async def append(self, event: EventBase) -> int:
        return 1

    async def append_many(self, events: Sequence[EventBase]) -> list[int]:
        return [1 for _ in events]

    def replay(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        types: Sequence[type[EventBase]] | None = None,
        after_seq: int = 0,
        batch_size: int = 1000,
    ) -> AsyncIterator[StoredEvent]:
        return self._empty()

    async def _empty(self) -> AsyncIterator[StoredEvent]:
        return
        yield  # pragma: no cover

    async def last_seq(self) -> int:
        return 0

    @property
    def duplicate_conflicts(self) -> int:
        return self._conflicts

    async def close(self) -> None:
        return None


def test_stored_event_builds_and_is_frozen() -> None:
    trade = make_trade()
    se = StoredEvent(seq=1, recorded_at=t(5), event=trade)
    assert se.seq == 1
    assert se.recorded_at == t(5)
    assert se.event == trade
    with pytest.raises(ValidationError):
        se.seq = 2


def test_stored_event_seq_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        StoredEvent.model_validate({"seq": 0, "recorded_at": T0, "event": make_trade()})


def test_stored_event_naive_recorded_at_rejected() -> None:
    with pytest.raises(ValidationError):
        StoredEvent.model_validate(
            {"seq": 1, "recorded_at": "2026-11-27T12:00:05", "event": make_trade()}
        )


def test_stored_event_recorded_at_converted_to_utc() -> None:
    se = StoredEvent.model_validate(
        {"seq": 1, "recorded_at": "2026-11-27T14:00:05+02:00", "event": make_trade()}
    )
    assert se.recorded_at == t(5)


def test_stored_event_json_decodes_book_delta() -> None:
    body = (GOLDEN / "book.delta.json").read_text().strip()
    js = f'{{"seq":3,"recorded_at":"2026-11-27T12:00:05+00:00","event":{body}}}'
    se = StoredEvent.model_validate_json(js)
    assert isinstance(se.event, BookDelta)
    assert se.seq == 3


def test_stored_event_json_decodes_trade_and_roundtrips() -> None:
    se = StoredEvent(seq=2, recorded_at=t(1), event=make_trade(price="0.500"))
    back = StoredEvent.model_validate_json(se.model_dump_json())
    assert back == se
    assert isinstance(back.event, TradeObserved)


def test_stored_event_unknown_event_type_rejected() -> None:
    js = '{"seq":1,"recorded_at":"2026-11-27T12:00:05+00:00","event":{"type":"nope"}}'
    with pytest.raises(ValidationError):
        StoredEvent.model_validate_json(js)


def test_fake_store_assignable_to_protocol() -> None:
    store: EventStore = FakeStore()
    assert store.duplicate_conflicts == 0


async def test_fake_store_members_callable() -> None:
    store: EventStore = FakeStore()
    assert await store.append(make_trade()) == 1
    assert await store.append_many([make_trade(1), make_trade(2)]) == [1, 1]
    assert await store.last_seq() == 0
    assert [x async for x in store.replay()] == []
    await store.close()


def test_protocol_members_and_no_mutation_api() -> None:
    for m in ["append", "append_many", "replay", "last_seq", "duplicate_conflicts", "close"]:
        assert hasattr(EventStore, m), m
    for m in ["update", "delete", "truncate"]:
        assert not hasattr(EventStore, m), m


def test_store_format_error_is_runtime_error() -> None:
    assert issubclass(StoreFormatError, RuntimeError)


@pytest.mark.parametrize("bad", [1795780800, 1795780800.5])
def test_stored_event_recorded_at_rejects_unix_timestamps(bad: Any) -> None:
    with pytest.raises(ValidationError):
        StoredEvent.model_validate({"seq": 1, "recorded_at": bad, "event": make_trade()})


@pytest.mark.parametrize("seq", [True, 1.0, "1", 0, -1])
def test_stored_event_seq_strict_int_at_least_one(seq: Any) -> None:
    with pytest.raises(ValidationError):
        StoredEvent.model_validate({"seq": seq, "recorded_at": T0, "event": make_trade()})
