"""S8: EventStore Protocol and StoredEvent (plan section 2.5, O4, O7).

Reusable behavioural suites against real stores are S13, not here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.contracts.store import (
    BookStore,
    EventStore,
    StoredEvent,
    StoreFormatError,
    WrittenStats,
)
from polymake.events.base import EventBase
from polymake.events.book import BandEvent
from polymake.events.marketdata import TradeObserved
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


class FakeBookStore:
    def read_book(
        self,
        token_id: str,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        batch_size: int = 1000,
    ) -> AsyncIterator[BandEvent]:
        return self._empty()

    async def _empty(self) -> AsyncIterator[BandEvent]:
        return
        yield  # pragma: no cover

    async def delete_book_before(self, cutoff: datetime, *, max_rows_per_step: int = 20_000) -> int:
        return 0

    @property
    def book_duplicates(self) -> int:
        return 0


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


def test_stored_event_json_decodes_trade_observed() -> None:
    body = (GOLDEN / "trade.observed.json").read_text().strip()
    js = f'{{"seq":3,"recorded_at":"2026-11-27T12:00:05+00:00","event":{body}}}'
    se = StoredEvent.model_validate_json(js)
    assert isinstance(se.event, TradeObserved)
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


def test_fake_book_store_assignable_to_protocol() -> None:
    store: BookStore = FakeBookStore()
    assert store.book_duplicates == 0


async def test_fake_book_store_members_callable() -> None:
    store: BookStore = FakeBookStore()
    assert [x async for x in store.read_book("tokA", start=T0, end=t(5), batch_size=10)] == []
    assert await store.delete_book_before(T0, max_rows_per_step=5) == 0


def test_book_store_members_and_no_mutation_api() -> None:
    for m in ["read_book", "delete_book_before", "book_duplicates"]:
        assert hasattr(BookStore, m), m
    for m in ["append", "update", "truncate"]:
        assert not hasattr(BookStore, m), m


def test_written_stats_fields() -> None:
    assert [f.name for f in fields(WrittenStats)] == [
        "events",
        "body_chars",
        "record_bytes",
        "level_rows",
    ]


def test_event_store_docstring_states_band_routing() -> None:
    doc = " ".join((EventStore.__doc__ or "").split())
    lowered = doc.lower()
    assert "same transaction" in lowered
    assert "book table" in lowered
    assert "`0`" in doc or "``0``" in doc
    assert "ValueError" in doc
    assert "replay" in doc
    assert "refus" in lowered
    assert "band" in lowered
    assert "StoreFormatError" in doc
    assert "unchanged" in lowered


def _doc(obj: object) -> str:
    return " ".join((getattr(obj, "__doc__", None) or "").split())


def test_replay_docstring_states_band_never_replayed() -> None:
    doc = _doc(EventStore.replay).lower()
    assert "never" in doc
    assert "band" in doc


def test_append_docstring_states_band_dedup() -> None:
    doc = _doc(EventStore.append)
    assert "book key" in doc
    assert "book_duplicates" in doc
    assert "duplicate_conflicts" in doc


def test_written_stats_record_bytes_is_required() -> None:
    kwargs: dict[str, Any] = {"events": 1, "body_chars": 2}
    with pytest.raises(TypeError):
        WrittenStats(**kwargs)
    ok = WrittenStats(events=1, body_chars=2, record_bytes=3)
    assert ok.level_rows == 0


def test_written_stats_docstring_semantics() -> None:
    doc = _doc(WrittenStats)
    assert "every row" in doc
    assert "book_event" in doc
    assert "book_level" in doc
    assert "body_chars" in doc
    assert "0 for band" in doc
    assert "level_rows" in doc


def test_delete_book_before_docstring() -> None:
    doc = _doc(BookStore.delete_book_before)
    assert "naive" in doc
    assert "ValueError" in doc
    assert "book_event" in doc
    assert "max_rows_per_step" in doc
