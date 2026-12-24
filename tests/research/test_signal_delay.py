from __future__ import annotations

from datetime import UTC, datetime, timedelta

from research.signal_delay import Seen, steady_state

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def test_steady_state_drops_backlog_seen_after_a_restart() -> None:
    def seen(traded: int, seen_at: int) -> Seen:
        return Seen(T0 + timedelta(minutes=traded), T0 + timedelta(minutes=seen_at))

    sample = [
        seen(-10, 0),  # startup look-back
        seen(1, 3),
        seen(20, 42),  # restart after a 39-minute gap: the outage's backlog
        seen(43, 45),
        seen(44, 46),
    ]
    kept = steady_state(sample, gap=timedelta(minutes=10))
    assert [s.delay_s for s in kept] == [120.0, 120.0, 120.0]
