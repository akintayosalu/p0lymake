"""S2: event envelope (plan section 2.2, O5)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from polymake.events.base import EventBase
from polymake.events.primitives import Component
from tests.conftest import T0, t


class _PingPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    n: int = 0


class _Ping(EventBase):
    type: Literal["test.ping"] = "test.ping"
    schema_version: Literal[1] = 1
    payload: _PingPayload


def _ping(**kw: Any) -> _Ping:
    args: dict[str, Any] = {"ts": T0, "source": Component.STORE, "payload": _PingPayload()}
    args.update(kw)
    return _Ping(**args)


def _validate(**kw: Any) -> _Ping:
    data: dict[str, Any] = {"ts": T0, "source": "store", "payload": {}}
    data.update(kw)
    return _Ping.model_validate(data)


def test_defaults() -> None:
    e = _ping()
    assert isinstance(e.event_id, UUID)
    assert e.schema_version == 1
    assert e.type == "test.ping"
    assert e.correlation_id is None
    assert e.causation_id is None


def test_event_ids_unique() -> None:
    assert _ping().event_id != _ping().event_id


def test_frozen() -> None:
    e = _ping()
    with pytest.raises(ValidationError):
        e.ts = t(1)


def test_missing_ts_raises() -> None:
    with pytest.raises(ValidationError):
        _Ping.model_validate({"source": "store", "payload": {}})


def test_naive_ts_raises() -> None:
    with pytest.raises(ValidationError):
        _validate(ts="2026-11-27T12:00:00")


def test_extra_field_forbidden() -> None:
    with pytest.raises(ValidationError):
        _validate(foo=1)


@pytest.mark.parametrize("kw", [{"type": "other"}, {"schema_version": 2}])
def test_type_and_schema_version_narrowed(kw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _validate(**kw)


def test_correlation_and_causation_kept() -> None:
    u1, u2 = uuid4(), uuid4()
    e = _ping(correlation_id=u1, causation_id=u2)
    assert e.correlation_id == u1
    assert e.causation_id == u2


def test_causation_must_be_uuid() -> None:
    with pytest.raises(ValidationError):
        _validate(causation_id="abc")


def test_non_utc_ts_normalised() -> None:
    e = _validate(ts="2026-11-27T14:00:00+02:00")
    assert e.ts == T0
    assert e.ts.isoformat() == "2026-11-27T12:00:00+00:00"


@pytest.mark.parametrize("bad", [1795780800, 1795780800.5, 0])
def test_ts_rejects_unix_timestamps(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _validate(ts=bad)


def test_ts_accepts_iso_str_and_aware_datetime() -> None:
    assert _validate(ts="2026-11-27T12:00:00+00:00").ts == T0
    assert _validate(ts=datetime(2026, 11, 27, 12, 0, tzinfo=UTC)).ts == T0


def test_event_without_declared_payload_does_not_silently_drop_one() -> None:
    class _NoPayload(EventBase):
        type: Literal["test.nopayload"] = "test.nopayload"
        schema_version: Literal[1] = 1

    # Either payload is not a field (extra="forbid" rejects it) or it is validated by a
    # concrete model that forbids extras. A bare BaseModel would accept and drop it.
    with pytest.raises(ValidationError):
        _NoPayload.model_validate({"ts": T0, "source": "store", "payload": {"secret": 1}})


def test_event_base_cannot_be_instantiated_directly() -> None:
    with pytest.raises(TypeError):
        EventBase(ts=T0, source=Component.API)
    with pytest.raises(TypeError):
        EventBase.model_validate({"ts": T0, "source": "api"})
    with pytest.raises(TypeError):
        EventBase.model_validate_json('{"ts": "2026-11-27T12:00:00+00:00", "source": "api"}')


def test_event_base_subclass_still_instantiates() -> None:
    assert _validate().source is not None
