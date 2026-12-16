"""S1: `feed.status` event (plan docs/plans/phase1-marketdata.md 2.1, FS1 to FS5, CF13)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

import polymake.events as events_pkg
from polymake.events.feed import (
    FeedName,
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
)
from polymake.events.primitives import Component
from polymake.events.registry import dump_event, parse_event
from tests.conftest import T0

U1 = UUID(int=101)
K = FeedStatusKind
R = FeedReason


def _status(
    kind: FeedStatusKind,
    *,
    connection_id: str | None = None,
    token_ids: Any = (),
    reason: FeedReason | None = None,
    detail: str | None = None,
    ts: Any = T0,
) -> FeedStatus:
    return FeedStatus(
        ts=ts,
        source=Component.MARKETDATA,
        payload=FeedStatusPayload(
            run_id=U1,
            kind=kind,
            connection_id=connection_id,
            token_ids=token_ids,
            reason=reason,
            detail=detail,
        ),
    )


def _scoped(kind: FeedStatusKind, reason: FeedReason | None = None, **kw: Any) -> FeedStatus:
    return _status(kind, connection_id="s0.c1", token_ids=("a", "b"), reason=reason, **kw)


# 1. builds with defaults


def test_c1_started_builds_with_defaults() -> None:
    e = FeedStatus(
        ts=T0, source=Component.MARKETDATA, payload=FeedStatusPayload(run_id=U1, kind=K.STARTED)
    )
    assert e.payload.feed is FeedName.CLOB_MARKET
    assert e.payload.token_ids == ()
    assert e.payload.connection_id is None
    assert e.payload.reason is None
    assert e.payload.detail is None
    assert e.type == "feed.status"
    assert e.schema_version == 1


def test_c1_enum_values() -> None:
    assert FeedName.CLOB_MARKET == "clob_market"
    assert {k.name: k.value for k in K} == {
        "STARTED": "started",
        "CONNECTED": "connected",
        "SUBSCRIBED": "subscribed",
        "RESYNC_REQUESTED": "resync_requested",
        "UNSUBSCRIBED": "unsubscribed",
        "DISCONNECTED": "disconnected",
        "STOPPED": "stopped",
    }
    assert {r.name: r.value for r in R} == {
        "SERVER_CLOSE": "server_close",
        "CLIENT_CLOSE": "client_close",
        "ERROR": "error",
        "PING_TIMEOUT": "ping_timeout",
        "SHUTDOWN": "shutdown",
        "PARSE_ERROR": "parse_error",
        "BACKPRESSURE": "backpressure",
        "SNAPSHOT_TIMEOUT": "snapshot_timeout",
        "SEQ_GAP": "seq_gap",
        "RECORDS_BOOK_CHANGED": "records_book_changed",
        "LIFECYCLE": "lifecycle",
        "SCOPE": "scope",
    }


# 2. FS1


def test_c2_fs1_started_rejects_connection_id() -> None:
    with pytest.raises(ValidationError):
        _status(K.STARTED, connection_id="s0.c1")


def test_c2_fs1_started_rejects_token_ids() -> None:
    with pytest.raises(ValidationError):
        _status(K.STARTED, token_ids=("a",))


def test_c2_fs1_stopped_rejects_token_ids_and_connection_id() -> None:
    with pytest.raises(ValidationError):
        _status(K.STOPPED, token_ids=("a",))
    with pytest.raises(ValidationError):
        _status(K.STOPPED, connection_id="s0.c1")


# 3. FS2


@pytest.mark.parametrize(
    "kind", [K.CONNECTED, K.SUBSCRIBED, K.RESYNC_REQUESTED, K.UNSUBSCRIBED, K.DISCONNECTED]
)
def test_c3_fs2_scoped_kinds_need_connection_id_and_tokens(kind: FeedStatusKind) -> None:
    reason = {
        K.RESYNC_REQUESTED: R.BACKPRESSURE,
        K.UNSUBSCRIBED: R.SCOPE,
        K.DISCONNECTED: R.ERROR,
    }.get(kind)
    with pytest.raises(ValidationError):
        _status(kind, connection_id=None, token_ids=("a",), reason=reason)
    with pytest.raises(ValidationError):
        _status(kind, connection_id="s0.c1", token_ids=(), reason=reason)
    ok = _status(kind, connection_id="s0.c1", token_ids=("a", "b"), reason=reason)
    assert ok.payload.token_ids == ("a", "b")


def test_c3_connected_builds() -> None:
    e = _scoped(K.CONNECTED)
    assert e.payload.connection_id == "s0.c1"
    assert e.payload.token_ids == ("a", "b")


def test_c3_token_ids_accepts_list_and_stores_tuple() -> None:
    e = _status(K.CONNECTED, connection_id="s0.c1", token_ids=["a", "b"])
    assert isinstance(e.payload.token_ids, tuple)


def test_c3_single_token_builds() -> None:
    assert _status(K.SUBSCRIBED, connection_id="s0.c1", token_ids=("a",)).payload.token_ids == (
        "a",
    )


# 4. FS3


@pytest.mark.parametrize(
    "tokens",
    [("b", "a"), ("a", "a"), ("a", "b", "a"), ("a", "c", "b"), ("a", "B")],
)
def test_c4_fs3_token_ids_must_be_strictly_ascending(tokens: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        _status(K.CONNECTED, connection_id="s0.c1", token_ids=tokens)


def test_c4_fs3_long_numeric_token_ids_sort_as_strings() -> None:
    lo = "1" + "0" * 76
    hi = "9" + "0" * 76
    assert _status(K.CONNECTED, connection_id="s0.c1", token_ids=(lo, hi)).payload.token_ids == (
        lo,
        hi,
    )
    with pytest.raises(ValidationError):
        _status(K.CONNECTED, connection_id="s0.c1", token_ids=(hi, lo))
    # "9" < "10" is false as strings, so a numeric-minded producer would be rejected.
    with pytest.raises(ValidationError):
        _status(K.CONNECTED, connection_id="s0.c1", token_ids=("9", "10"))


# 5. FS4


def test_c5_fs4_disconnected_requires_reason() -> None:
    with pytest.raises(ValidationError):
        _scoped(K.DISCONNECTED)


def test_c5_fs4_disconnected_server_close_with_detail_builds() -> None:
    e = _scoped(K.DISCONNECTED, R.SERVER_CLOSE, detail="1006")
    assert e.payload.reason is R.SERVER_CLOSE
    assert e.payload.detail == "1006"


@pytest.mark.parametrize("kind", [K.RESYNC_REQUESTED, K.UNSUBSCRIBED])
def test_c5_fs4_resync_and_unsubscribed_require_reason(kind: FeedStatusKind) -> None:
    with pytest.raises(ValidationError):
        _scoped(kind)


@pytest.mark.parametrize("kind", [K.STARTED, K.CONNECTED, K.SUBSCRIBED])
@pytest.mark.parametrize("reason", list(R))
def test_c5_fs4_reason_forbidden_for_started_connected_subscribed(
    kind: FeedStatusKind, reason: FeedReason
) -> None:
    kw: dict[str, Any] = (
        {} if kind is K.STARTED else {"connection_id": "s0.c1", "token_ids": ("a",)}
    )
    with pytest.raises(ValidationError):
        _status(kind, reason=reason, **kw)


def test_c5_fs4_connected_with_shutdown_raises() -> None:
    with pytest.raises(ValidationError):
        _scoped(K.CONNECTED, R.SHUTDOWN)


def test_c5_fs4_stopped_reason_optional() -> None:
    assert _status(K.STOPPED, reason=None).payload.reason is None
    assert _status(K.STOPPED, reason=R.SHUTDOWN).payload.reason is R.SHUTDOWN


# 6. FS5


def test_c6_fs5_named_examples() -> None:
    with pytest.raises(ValidationError):
        _scoped(K.RESYNC_REQUESTED, R.SERVER_CLOSE)
    with pytest.raises(ValidationError):
        _scoped(K.UNSUBSCRIBED, R.SEQ_GAP)
    assert _scoped(K.RESYNC_REQUESTED, R.BACKPRESSURE).payload.reason is R.BACKPRESSURE
    with pytest.raises(ValidationError):
        _status(K.STOPPED, reason=R.ERROR)


_DISCONNECT_REASONS = {R.SERVER_CLOSE, R.CLIENT_CLOSE, R.ERROR, R.PING_TIMEOUT, R.SHUTDOWN}
_RESYNC_REASONS = {
    R.PARSE_ERROR,
    R.BACKPRESSURE,
    R.SNAPSHOT_TIMEOUT,
    R.SEQ_GAP,
    R.RECORDS_BOOK_CHANGED,
}
_UNSUB_REASONS = {R.LIFECYCLE, R.SCOPE}
_ALLOWED: dict[FeedStatusKind, set[FeedReason | None]] = {
    K.STARTED: {None},
    K.CONNECTED: {None},
    K.SUBSCRIBED: {None},
    K.RESYNC_REQUESTED: set(_RESYNC_REASONS),
    K.UNSUBSCRIBED: set(_UNSUB_REASONS),
    K.DISCONNECTED: set(_DISCONNECT_REASONS),
    K.STOPPED: {None, R.SHUTDOWN},
}


def test_m5b_drift_reasons_are_gone_and_seq_gap_still_builds() -> None:
    assert not [r for r in R if r.value in ("bbo_mi" + "smatch", "crossed_book")]
    assert not hasattr(R, "BBO_MI" + "SMATCH")
    assert not hasattr(R, "CROSSE" + "D_BOOK")
    with pytest.raises(ValueError):
        R("bbo_mi" + "smatch")
    with pytest.raises(ValueError):
        R("crossed_book")
    assert _scoped(K.RESYNC_REQUESTED, R.SEQ_GAP).payload.reason is R.SEQ_GAP


def test_c6_reason_groups_partition_all_reasons() -> None:
    assert set(R) == _DISCONNECT_REASONS | _RESYNC_REASONS | _UNSUB_REASONS


@pytest.mark.parametrize("kind", list(K))
@pytest.mark.parametrize("reason", [None, *R])
def test_c6_full_kind_reason_matrix(kind: FeedStatusKind, reason: FeedReason | None) -> None:
    kw: dict[str, Any] = (
        {} if kind in (K.STARTED, K.STOPPED) else {"connection_id": "s0.c1", "token_ids": ("a",)}
    )
    if reason in _ALLOWED[kind]:
        assert _status(kind, reason=reason, **kw).payload.reason is reason
    else:
        with pytest.raises(ValidationError):
            _status(kind, reason=reason, **kw)


# 7. no raw, no periodic


def test_c7_payload_has_no_raw_field() -> None:
    assert "raw" not in FeedStatusPayload.model_fields
    with pytest.raises(ValidationError):
        FeedStatusPayload.model_validate({"run_id": U1, "kind": "started", "raw": "{}"})


def test_c7_feed_reason_has_no_periodic() -> None:
    assert not hasattr(FeedReason, "PERIODIC")
    assert "periodic" not in {r.value for r in FeedReason}
    with pytest.raises(ValueError):
        FeedReason("periodic")


# shape, strictness, envelope


def test_payload_is_frozen_and_forbids_extra() -> None:
    e = _scoped(K.CONNECTED)
    with pytest.raises(ValidationError):
        e.payload.detail = "x"  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ValidationError):
        FeedStatusPayload.model_validate({"run_id": U1, "kind": "started", "extra": 1})
    assert FeedStatusPayload.model_config.get("extra") == "forbid"
    assert FeedStatusPayload.model_config.get("frozen") is True


def test_run_id_and_kind_required() -> None:
    with pytest.raises(ValidationError):
        FeedStatusPayload.model_validate({"kind": "started"})
    with pytest.raises(ValidationError):
        FeedStatusPayload.model_validate({"run_id": U1})


def test_run_id_must_be_a_uuid() -> None:
    with pytest.raises(ValidationError):
        FeedStatusPayload.model_validate({"run_id": "not-a-uuid", "kind": "started"})


def test_unknown_kind_and_feed_rejected() -> None:
    with pytest.raises(ValidationError):
        FeedStatusPayload.model_validate({"run_id": U1, "kind": "paused"})
    with pytest.raises(ValidationError):
        FeedStatusPayload.model_validate({"run_id": U1, "kind": "started", "feed": "sports"})


def test_detail_is_informational_any_string() -> None:
    assert _scoped(K.DISCONNECTED, R.ERROR, detail="boom: x=1").payload.detail == "boom: x=1"
    assert _status(K.STARTED, detail="note").payload.detail == "note"


def test_naive_ts_rejected() -> None:
    with pytest.raises(ValidationError):
        _status(K.STARTED, ts=datetime(2026, 11, 27, 12, 0, 0))  # noqa: DTZ001


def test_ts_normalised_to_utc() -> None:
    e = _status(K.STARTED, ts="2026-11-27T14:00:00+02:00")
    assert e.ts == T0
    assert '"ts":"2026-11-27T12:00:00.000000+00:00"' in dump_event(e)


def test_round_trip_through_codec_every_kind() -> None:
    events = [
        _status(K.STARTED),
        _status(K.STOPPED),
        _status(K.STOPPED, reason=R.SHUTDOWN),
        _scoped(K.CONNECTED),
        _scoped(K.SUBSCRIBED),
        _scoped(K.RESYNC_REQUESTED, R.SNAPSHOT_TIMEOUT),
        _scoped(K.UNSUBSCRIBED, R.LIFECYCLE),
        _scoped(K.DISCONNECTED, R.PING_TIMEOUT, detail="1006"),
    ]
    for e in events:
        back = parse_event(dump_event(e))
        assert back == e
        assert type(back) is FeedStatus


def test_dump_is_deterministic_and_has_no_raw_key() -> None:
    e = _scoped(K.CONNECTED)
    s = dump_event(e)
    assert s == dump_event(e)
    assert '"token_ids":["a","b"]' in s
    assert '"raw"' not in s
    assert '"type":"feed.status"' in s


# 11. package exports


@pytest.mark.parametrize(
    "name",
    ["FeedStatus", "FeedStatusPayload", "FeedStatusKind", "FeedReason", "FeedName"],
)
def test_c11_importable_from_package(name: str) -> None:
    assert getattr(events_pkg, name) is getattr(
        __import__("polymake.events.feed", fromlist=[name]), name
    )


# 12. docstring carries the CF13 rule


def test_c12_docstring_states_cf13_gap_rule() -> None:
    doc = FeedStatus.__doc__
    assert doc is not None
    assert "local_seq" in doc
    assert "RESYNC_REQUESTED" in doc
    assert "UNSUBSCRIBED" in doc
    assert "DISCONNECTED" in doc
    assert "STOPPED" in doc
    assert "STARTED" in doc
    low = doc.lower()
    assert "valid" in low
    assert "verified" in low
    assert "gap" in low


# book-storage plan E1, criterion 8 (BS18): SEQ_GAP is a RESYNC_REQUESTED reason only


def test_e1_seq_gap_value() -> None:
    assert R.SEQ_GAP.value == "seq_gap"


def test_e1_resync_requested_seq_gap_builds() -> None:
    e = _scoped(K.RESYNC_REQUESTED, R.SEQ_GAP, detail="gap")
    assert e.payload.reason is R.SEQ_GAP
    assert e.payload.detail == "gap"
    for detail in ("epoch", "unsequenced"):
        assert _scoped(K.RESYNC_REQUESTED, R.SEQ_GAP, detail=detail).payload.detail == detail


def test_e1_resync_requested_seq_gap_round_trips() -> None:
    e = _scoped(K.RESYNC_REQUESTED, R.SEQ_GAP, detail="gap")
    assert parse_event(dump_event(e)) == e


@pytest.mark.parametrize(
    "kind", [K.UNSUBSCRIBED, K.DISCONNECTED, K.CONNECTED, K.SUBSCRIBED], ids=lambda k: k.value
)
def test_e1_seq_gap_rejected_for_other_kinds(kind: FeedStatusKind) -> None:
    with pytest.raises(ValidationError):
        _scoped(kind, R.SEQ_GAP)


def test_e1_seq_gap_rejected_for_started_and_stopped() -> None:
    with pytest.raises(ValidationError):
        _status(K.STOPPED, reason=R.SEQ_GAP)
    with pytest.raises(ValidationError):
        _status(K.STARTED, reason=R.SEQ_GAP)


# criterion 10: the FeedStatus docstring carries CF21, the sequence gate and the gap-test rule


def test_e1_docstring_states_cf21_sequence_gate_and_gap_test_rule() -> None:
    doc = FeedStatus.__doc__
    assert doc is not None
    assert "CF21" in doc
    low = doc.lower()
    assert "sequence gate" in low
    assert "exchange_seq" in low
    assert "gap test" in low
