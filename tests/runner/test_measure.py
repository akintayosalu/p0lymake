"""RN3 and R2: pure measurement functions.

Plans: docs/plans/phase1-runner.md step RN3 and docs/plans/phase1-book-storage.md step R2.

A local stand-in with the ``WrittenStats`` attributes (``events``, ``body_chars``,
``record_bytes``, ``level_rows``) is used in samples. Market data does not yet produce the
R2 counters (M5 to M7 wire them), so samples are built directly.

R2 names chosen by the tester (the plan does not fix them; see the hand-off report):
``Sample.resyncs_by_reason``, ``Sample.dropped_by_reason``, ``Sample.overflow_frames_dropped``,
``Sample.overflow_trades_lost``, ``Sample.inbound_overflows``, ``Sample.mirror``
(``{class: {"ok": n, "violation": n}}``) and ``Sample.book_rows_deleted``, all defaulting to
empty or 0. The report passes the overflow counters, ``mirror`` and ``book_rows_deleted``
through under the same names.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

import polymake.runner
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
    record_bytes: int = 0
    level_rows: int = 0


BAND_DELTA = "book.band_delta"
BAND_SNAPSHOT = "book.band_snapshot"
# Built by concatenation so this file does not contain the removed strings (R2 criterion 5).
LEGACY_DELTA = "book" + ".delta"
LEGACY_SNAPSHOT = "book" + ".snapshot"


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
    a = sample(T0, written={BAND_DELTA: W(0)})
    b = sample(T0 + gap, written={BAND_DELTA: W(count)})
    assert row(a, b)["stored_per_hour"][BAND_DELTA] == 36000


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


def test_book_share() -> None:
    w = {
        BAND_DELTA: W(9, 0, 800, 12),
        BAND_SNAPSHOT: W(1, 0, 100, 3),
        "trade.observed": W(1, 50, 50),
        "feed.status": W(1, 50, 50),
    }
    assert row(sample(written=w))["book_share"] == "0.9000"
    assert row(sample(written={}))["book_share"] is None
    assert row(sample(written={BAND_DELTA: W(0)}))["book_share"] is None


@pytest.mark.parametrize(
    ("band", "other", "expected"),
    [(1, 2, "0.3333"), (2, 1, "0.6667"), (5, 27, "0.1562"), (0, 10, "0.0000"), (10, 0, "1.0000")],
)
def test_book_share_rounding(band: int, other: int, expected: str) -> None:
    w = {BAND_DELTA: W(1, 0, band, 1), "trade.observed": W(1, 0, other)}
    assert row(sample(written=w))["book_share"] == expected


def test_book_share_ignores_legacy_types() -> None:
    w = {
        LEGACY_DELTA: W(9, 900, 900),
        LEGACY_SNAPSHOT: W(1, 50, 50),
        "trade.observed": W(1, 0, 50),
    }
    assert row(sample(written=w))["book_share"] == "0.0000"
    only_legacy = {LEGACY_DELTA: W(9, 900, 900)}
    assert row(sample(written=only_legacy))["book_share"] == "0.0000"


def test_book_share_uses_record_bytes_not_body_chars() -> None:
    w = {BAND_DELTA: W(5, 0, 10, 5), "trade.observed": W(5, 990, 10)}
    assert row(sample(written=w))["book_share"] == "0.5000"


def test_book_rows_per_hour() -> None:
    a = sample(T0, written={BAND_DELTA: W(0)})
    b = sample(T0 + timedelta(hours=1), written={BAND_DELTA: W(150_000, 0, 1, 165_000)})
    assert row(a, b)["book_rows_per_hour"] == {"book_event": 150_000, "book_level": 165_000}


def test_book_rows_sum_band_types_and_scale() -> None:
    a = sample(T0, written={BAND_DELTA: W(0), BAND_SNAPSHOT: W(0), "trade.observed": W(0)})
    b = sample(
        T0 + timedelta(minutes=30),
        written={
            BAND_DELTA: W(70_000, 0, 1, 80_000),
            BAND_SNAPSHOT: W(5_000, 0, 1, 2_000),
            "trade.observed": W(999, 0, 1, 0),
        },
    )
    assert row(a, b)["book_rows_per_hour"] == {"book_event": 150_000, "book_level": 164_000}


def test_book_rows_none_cases() -> None:
    assert row(sample(written={BAND_DELTA: W(5, 0, 1, 5)}))["book_rows_per_hour"] is None
    a = sample(T0, written={BAND_DELTA: W(100, 0, 1, 500)})
    b = sample(T0 + timedelta(hours=1), written={BAND_DELTA: W(50, 0, 1, 600)})
    r = row(a, b)["book_rows_per_hour"]
    assert r["book_event"] is None  # counter went down
    assert r["book_level"] == 100


def test_book_rows_ignore_legacy_types() -> None:
    a = sample(T0, written={LEGACY_DELTA: W(0)})
    b = sample(T0 + timedelta(hours=1), written={LEGACY_DELTA: W(10, 0, 5, 7)})
    assert row(a, b)["book_rows_per_hour"] == {"book_event": 0, "book_level": 0}


def test_book_bytes_per_day() -> None:
    a = sample(T0, written={BAND_DELTA: W(0)})
    b = sample(T0 + timedelta(hours=6), written={BAND_DELTA: W(10, 0, GB, 20)})
    assert row(a, b)["book_bytes_per_day"] == 4 * GB


def test_book_bytes_per_day_sums_band_types_only() -> None:
    a = sample(T0, written={BAND_DELTA: W(0), BAND_SNAPSHOT: W(0), "trade.observed": W(0)})
    b = sample(
        T0 + timedelta(hours=12),
        written={
            BAND_DELTA: W(1, 0, 3 * GB, 1),
            BAND_SNAPSHOT: W(1, 0, GB, 1),
            "trade.observed": W(1, 0, 50 * GB),
        },
    )
    assert row(a, b)["book_bytes_per_day"] == 8 * GB


def test_book_bytes_per_day_none_cases() -> None:
    assert row(sample(written={BAND_DELTA: W(1, 0, GB, 1)}))["book_bytes_per_day"] is None
    a = sample(T0, written={BAND_DELTA: W(5, 0, GB, 5)})
    b = sample(T0 + timedelta(hours=1), written={BAND_DELTA: W(1, 0, 10, 1)})
    assert row(a, b)["book_bytes_per_day"] is None


def test_new_sample_fields_default_to_zero_or_empty() -> None:
    s = sample()
    assert s.book_rows_deleted == 0
    assert s.overflow_frames_dropped == 0
    assert s.overflow_trades_lost == 0
    assert s.inbound_overflows == 0
    assert not s.resyncs_by_reason
    assert not s.dropped_by_reason
    assert not s.mirror
    r = row(s)
    assert r["book_rows_deleted"] == 0
    assert r["mirror"] == {}
    assert r["resyncs_per_hour"] is None
    assert r["md_dropped_per_hour"] is None


@pytest.mark.parametrize(
    ("gap", "count"),
    [(timedelta(minutes=30), 3), (timedelta(hours=1), 6), (timedelta(hours=2), 12)],
)
def test_resyncs_per_hour_seq_gap(gap: timedelta, count: int) -> None:
    a = sample(T0, resyncs_by_reason={"seq_gap": 10, "parse_error": 1})
    b = sample(T0 + gap, resyncs_by_reason={"seq_gap": 10 + count, "parse_error": 1})
    r = row(a, b)["resyncs_per_hour"]
    assert r["seq_gap"] == 6
    assert r["parse_error"] == 0


def test_resyncs_per_hour_decrease_and_new_reason() -> None:
    a = sample(T0, resyncs_by_reason={"seq_gap": 10})
    b = sample(T0 + timedelta(minutes=30), resyncs_by_reason={"seq_gap": 4, "backpressure": 2})
    r = row(a, b)["resyncs_per_hour"]
    assert r["seq_gap"] is None
    assert r["backpressure"] == 4


def test_md_dropped_per_hour() -> None:
    a = sample(T0, dropped_by_reason={"out_of_band": 100})
    b = sample(
        T0 + timedelta(hours=2),
        dropped_by_reason={
            "out_of_band": 300,
            "duplicate_entry": 8,
            "unsequenced_entry": 2,
        },
    )
    r = row(a, b)["md_dropped_per_hour"]
    assert r == {"duplicate_entry": 4, "out_of_band": 100, "unsequenced_entry": 1}


def test_md_dropped_decrease_is_none() -> None:
    a = sample(T0, dropped_by_reason={"out_of_band": 100})
    b = sample(T0 + timedelta(hours=1), dropped_by_reason={"out_of_band": 99})
    assert row(a, b)["md_dropped_per_hour"]["out_of_band"] is None


def test_overflow_mirror_and_deleted_pass_through_cumulative() -> None:
    mirror = {"neg_risk": {"ok": 10, "violation": 1}, "binary": {"ok": 500, "violation": 0}}
    a = sample(T0, book_rows_deleted=7)
    b = sample(
        T0 + timedelta(hours=1),
        overflow_frames_dropped=4,
        overflow_trades_lost=2,
        inbound_overflows=3,
        mirror=mirror,
        book_rows_deleted=1234,
    )
    r = row(a, b)
    assert r["overflow_frames_dropped"] == 4
    assert r["overflow_trades_lost"] == 2
    assert r["inbound_overflows"] == 3
    assert r["mirror"] == mirror
    assert r["book_rows_deleted"] == 1234
    assert row(b)["mirror"] == mirror  # a single sample still reports the counters


def test_decreasing_counter_gives_none_not_negative() -> None:
    a = sample(T0, written={BAND_DELTA: W(500), "trade.observed": W(0)})
    b = sample(T0 + timedelta(hours=1), written={BAND_DELTA: W(10), "trade.observed": W(60)})
    r = row(a, b)
    assert r["stored_per_hour"][BAND_DELTA] is None
    assert r["stored_per_hour"]["trade.observed"] == 60


def test_sample_and_report_have_no_raw_flag() -> None:
    key = "raw_book_" + "events"
    assert key not in Sample.model_fields
    a = sample(T0, written={BAND_DELTA: W(0, 0)})
    b = sample(T0 + timedelta(hours=1), written={BAND_DELTA: W(5, 100)})
    r = row(a, b, final=True, reason="signal")
    assert key not in r
    assert key not in (report_row.__doc__ or "")
    assert "raw=" not in format_line(r)


def test_row_is_json_safe_with_documented_keys() -> None:
    a = sample(T0, written={BAND_DELTA: W(0, 0)})
    b = sample(T0 + timedelta(hours=1), written={BAND_DELTA: W(5, 100)})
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
    a = sample(T0, written={BAND_DELTA: W(0), "trade.observed": W(0), "a.x": W(0), "b.y": W(0)})
    b = sample(
        T0 + timedelta(hours=1),
        db=2 * GB,
        written={
            BAND_DELTA: W(1000, 0, 900),
            "trade.observed": W(500, 0, 50),
            "a.x": W(300, 0, 25),
            "b.y": W(1, 0, 25),
        },
        tokens_subscribed=42,
        connections_open=3,
    )
    line = format_line(row(a, b))
    assert "\n" not in line
    for needle in (BAND_DELTA, "trade.observed", "a.x", "running", "0.9000", "42", "3"):
        assert needle in line
    assert "b.y" not in line  # only the three highest stored_per_hour types


def test_format_line_book_share_na_when_nothing_written() -> None:
    assert "book_share=n/a" in format_line(row(sample()))


def test_book_body_metric_removed() -> None:
    assert not hasattr(polymake.runner, "book_bo" + "dy_share")
    assert not hasattr(polymake.runner, "_book_bo" + "dy_share")
    assert "book_bo" + "dy_share" not in row(sample())
    assert "book_bo" + "dy_share" not in (report_row.__doc__ or "")
    assert "book_bo" + "dy_share" not in format_line(row(sample()))


def test_report_keys_equal_docstring_and_exclude_removed() -> None:
    a = sample(T0, written={BAND_DELTA: W(0)})
    b = sample(T0 + timedelta(hours=1), written={BAND_DELTA: W(5, 0, 100, 9)})
    r = row(a, b)
    documented = set(re.findall(r"``([a-z_]+)``", report_row.__doc__ or ""))
    assert documented == set(r)
    for key in (
        "book_rows_per_hour",
        "book_bytes_per_day",
        "book_share",
        "resyncs_per_hour",
        "md_dropped_per_hour",
        "overflow_frames_dropped",
        "overflow_trades_lost",
        "inbound_overflows",
        "mirror",
        "book_rows_deleted",
    ):
        assert key in r
    for gone in ("book_bo" + "dy_share", "raw_book_" + "events", "raw_f" + "rames"):
        assert gone not in r


def test_no_legacy_book_type_strings_in_sources() -> None:
    runner_src = Path(polymake.runner.__file__).read_text(encoding="utf-8")
    test_src = Path(__file__).read_text(encoding="utf-8")
    for needle in (LEGACY_DELTA, LEGACY_SNAPSHOT):
        assert needle not in runner_src
        assert needle not in test_src
    assert "book_bo" + "dy_share" not in runner_src


def test_row_with_book_counters_is_json_safe() -> None:
    a = sample(T0, written={BAND_DELTA: W(0)})
    b = sample(
        T0 + timedelta(hours=1),
        written={BAND_DELTA: W(5, 0, 100, 9)},
        resyncs_by_reason={"seq_gap": 1},
        dropped_by_reason={"out_of_band": 3},
        mirror={"binary": {"ok": 1, "violation": 0}},
    )
    json.dumps(row(a, b))
