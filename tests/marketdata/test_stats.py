"""S3: MarketDataStats (plan section 2.4; S10 criterion 12 needs snapshot_retries_exhausted)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta, timezone

import pytest

from polymake.marketdata.stats import MarketDataStats

T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

EXPECTED_FIELDS = {
    "started_at",
    "frames_by_type",
    "events_by_type",
    "dropped_by_reason",
    "resyncs_by_reason",
    "reconnects",
    "inbound_overflows",
    "overflow_frames_dropped",
    "overflow_trades_lost",
    "snapshot_diff_levels",
    "unassigned_tokens",
    "snapshot_retries_exhausted",
    "mirror",
    "book_mismatch_at_seq",
}


def test_stats_keeps_started_at_from_the_clock() -> None:
    s = MarketDataStats(started_at=T0)
    assert s.started_at == T0


def test_naive_started_at_rejected() -> None:
    with pytest.raises(ValueError):
        MarketDataStats(started_at=datetime(2026, 11, 30, 12, 0))  # noqa: DTZ001


def test_non_utc_aware_started_at_accepted() -> None:
    tz = timezone(timedelta(hours=2))
    assert MarketDataStats(started_at=datetime(2026, 11, 30, 14, 0, tzinfo=tz)).started_at == T0


def test_counter_field_set_is_pinned() -> None:
    assert {f.name for f in dataclasses.fields(MarketDataStats)} == EXPECTED_FIELDS


def test_no_drift_counter_fields() -> None:
    names = {f.name for f in dataclasses.fields(MarketDataStats)}
    assert not [n for n in names if n.startswith(("bbo_mi" + "smatch", "crossed_"))]
    stats = MarketDataStats(started_at=T0)
    assert not hasattr(stats, "bbo_mi" + "smatch_total")
    assert not hasattr(stats, "crossed_total")


def test_counters_start_at_zero_and_maps_are_independent() -> None:
    a = MarketDataStats(started_at=T0)
    b = MarketDataStats(started_at=T0)
    assert a.snapshot_retries_exhausted == 0
    assert a.reconnects == 0
    assert a.inbound_overflows == 0
    assert a.snapshot_diff_levels == 0
    assert a.unassigned_tokens == 0
    assert a.book_mismatch_at_seq == 0
    assert a.frames_by_type == {}
    a.frames_by_type["book"] = 1
    a.snapshot_retries_exhausted += 1
    assert b.frames_by_type == {}
    assert b.snapshot_retries_exhausted == 0
