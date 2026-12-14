"""RN3: pure measurement functions. Plan: docs/plans/phase1-runner.md step RN3.

``WrittenStats`` (ST2) may not exist yet, so a local stand-in with the same two
attributes (``events``, ``body_chars``) is used in samples.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from polymake.events import Component, FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.feed import FeedReason
from polymake.runner import FeedView, Sample, fold_feed, format_line, report_row

RUN = UUID("abcdef12-0000-4000-8000-000000000000")
T0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
GB = 10**9
K = FeedStatusKind


@dataclass(frozen=True)
class W:
    events: int
    body_chars: int = 0


def fs(
    kind: FeedStatusKind,
    cid: str | None = None,
    toks: tuple[str, ...] = (),
    reason: FeedReason | None = None,
    detail: str | None = None,
) -> FeedStatus:
    return FeedStatus(
        ts=T0,
        source=Component.MARKETDATA,
        payload=FeedStatusPayload(
            run_id=RUN,
            kind=kind,
            connection_id=cid,
            token_ids=toks,
            reason=reason,
            detail=detail,
        ),
    )


def empty_view() -> FeedView:
    return FeedView(connections={}, stopped=False, last_error=None)


def test_fold_sequence() -> None:
    steps = [
        (fs(K.STARTED), (0, 0)),
        (fs(K.CONNECTED, "s0.c1", ("a", "b")), (2, 1)),
        (fs(K.SUBSCRIBED, "s0.c1", ("c",)), (3, 1)),
        (fs(K.CONNECTED, "s1.c1", ("d",)), (4, 2)),
        (fs(K.UNSUBSCRIBED, "s0.c1", ("a",), FeedReason.SCOPE), (3, 2)),
        (fs(K.RESYNC_REQUESTED, "s0.c1", ("b",), FeedReason.PARSE_ERROR), (3, 2)),
        (fs(K.DISCONNECTED, "s1.c1", ("d",), FeedReason.SERVER_CLOSE), (2, 1)),
        (fs(K.DISCONNECTED, "s0.c1", ("b", "c"), FeedReason.ERROR, "parse_error x"), (0, 0)),
        (fs(K.STOPPED), (0, 0)),
    ]
    view = empty_view()
    for event, expected in steps:
        before = (dict(view.connections), view.stopped, view.last_error)
        new = fold_feed(view, event)
        assert (dict(view.connections), view.stopped, view.last_error) == before  # not mutated
        assert (new.tokens_subscribed, new.connections_open) == expected
        view = new
    assert view.last_error == "parse_error x"
    assert view.stopped is True
    assert fold_feed(view, fs(K.STARTED)).stopped is False


def sample(
    at: datetime = T0,
    *,
    db: int = GB,
    wal: int = 0,
    published: dict[str, int] | None = None,
    written: dict[str, W] | None = None,
    **over: Any,
) -> Sample:
    kw: dict[str, Any] = {
        "at": at,
        "db_bytes": db,
        "wal_bytes": wal,
        "free_disk_bytes": 100 * GB,
        "published_by_type": published or {},
        "written_by_type": written or {},
        "tokens_subscribed": 10,
        "connections_open": 1,
        "marketdata_state": "running",
        "marketdata_fatal_detail": None,
        "recorder_failed": 0,
        "recorder_abandoned": 0,
        "bus_stalls": 0,
        "feed_dropped": 0,
    }
    kw.update(over)
    return Sample(**kw)


def row(*history: Sample, final: bool = False, reason: str | None = None) -> dict[str, Any]:
    return report_row(list(history), run_id=RUN, final=final, stop_reason=reason)


def test_single_sample_has_no_rates() -> None:
    r = row(sample(db=3 * GB, wal=GB // 2))
    assert r["stored_per_hour"] is None
    assert r["published_per_hour"] is None
    assert r["growth_bytes_per_day"] is None
    assert r["store_bytes"] == 3 * GB + GB // 2


@pytest.mark.parametrize(
    ("gap", "count"), [(timedelta(hours=1), 36000), (timedelta(minutes=30), 18000)]
)
def test_stored_rate_per_hour(gap: timedelta, count: int) -> None:
    a = sample(T0, written={"book.delta": W(0)})
    b = sample(T0 + gap, written={"book.delta": W(count)})
    assert row(a, b)["stored_per_hour"]["book.delta"] == 36000


def test_published_rate_per_hour() -> None:
    a = sample(T0, published={"trade.observed": 10})
    b = sample(T0 + timedelta(hours=2), published={"trade.observed": 210})
    assert row(a, b)["published_per_hour"]["trade.observed"] == 100


def test_growth_two_samples() -> None:
    a = sample(T0, db=GB)
    b = sample(T0 + timedelta(hours=6), db=int(2.5 * GB))
    assert row(a, b)["growth_bytes_per_day"] == 6 * GB


def test_growth_reference_is_oldest_within_24h() -> None:
    hist = [
        sample(T0 + timedelta(hours=h), db=0 if h <= 6 else (h - 6) * 2 * GB) for h in range(31)
    ]
    # reference is h6 (0 bytes), now h30 (48 GB) over exactly 24 h
    assert row(*hist)["growth_bytes_per_day"] == 48 * GB


def test_book_body_share() -> None:
    w = {
        "book.delta": W(9, 900),
        "book.snapshot": W(1, 50),
        "trade.observed": W(1, 50),
    }
    assert row(sample(written=w))["book_body_share"] == "0.9500"
    assert row(sample(written={}))["book_body_share"] is None


def test_decreasing_counter_gives_none_not_negative() -> None:
    a = sample(T0, written={"book.delta": W(500), "trade.observed": W(0)})
    b = sample(T0 + timedelta(hours=1), written={"book.delta": W(10), "trade.observed": W(60)})
    r = row(a, b)
    assert r["stored_per_hour"]["book.delta"] is None
    assert r["stored_per_hour"]["trade.observed"] == 60


def test_sample_and_report_have_no_raw_flag() -> None:
    key = "raw_book_" + "events"
    assert key not in Sample.model_fields
    a = sample(T0, written={"book.delta": W(0, 0)})
    b = sample(T0 + timedelta(hours=1), written={"book.delta": W(5, 100)})
    r = row(a, b, final=True, reason="signal")
    assert key not in r
    assert key not in (report_row.__doc__ or "")
    assert "raw=" not in format_line(r)


def test_row_is_json_safe_with_documented_keys() -> None:
    a = sample(T0, written={"book.delta": W(0, 0)})
    b = sample(T0 + timedelta(hours=1), written={"book.delta": W(5, 100)})
    r = row(a, b, final=True, reason="signal")
    json.dumps(r)
    for key in ("run_id", "final", "stop_reason"):
        assert key in r
    assert r["final"] is True
    assert r["stop_reason"] == "signal"
    assert str(r["run_id"]) == str(RUN)
    assert isinstance(r["store_bytes"], int)
    doc = report_row.__doc__ or ""
    # every emitted key is documented in the report_row docstring
    assert all(k in doc for k in r)
    # and every backticked name in it is an emitted key
    assert set(re.findall(r"``([a-z_]+)``", doc)) <= set(r)
    assert any(isinstance(v, str) and v.endswith("Z") for v in r.values())


def test_format_line_contents() -> None:
    a = sample(T0, written={"book.delta": W(0), "trade.observed": W(0), "a.x": W(0), "b.y": W(0)})
    b = sample(
        T0 + timedelta(hours=1),
        db=2 * GB,
        written={
            "book.delta": W(1000, 900),
            "trade.observed": W(500, 50),
            "a.x": W(300, 25),
            "b.y": W(1, 25),
        },
        tokens_subscribed=42,
        connections_open=3,
    )
    line = format_line(row(a, b))
    assert "\n" not in line
    for needle in ("book.delta", "trade.observed", "a.x", "running", "0.9000", "42", "3"):
        assert needle in line
    assert "b.y" not in line  # only the three highest stored_per_hour types
