"""Market-data counters.

Plan: docs/plans/phase1-marketdata.md section 2.4. Plain mutable counters owned by the
service and exposed read-only; the first-run measurement reads them (CF14).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

__all__ = ["MarketDataStats"]


@dataclass(kw_only=True, slots=True)
class MarketDataStats:
    started_at: datetime
    """From the injected clock; must be timezone-aware."""
    frames_by_type: dict[str, int] = field(default_factory=dict[str, int])
    """Frames received, by message type."""
    events_by_type: dict[str, int] = field(default_factory=dict[str, int])
    """Events published, by event type."""
    dropped_by_reason: dict[str, int] = field(default_factory=dict[str, int])
    """Dropped messages, by reason (MD5 types, parse errors, ...)."""
    bbo_mismatch_by_token: dict[str, int] = field(default_factory=dict[str, int])
    bbo_mismatch_total: int = 0
    crossed_by_token: dict[str, int] = field(default_factory=dict[str, int])
    crossed_total: int = 0
    resyncs_by_reason: dict[str, int] = field(default_factory=dict[str, int])
    reconnects: int = 0
    inbound_overflows: int = 0
    snapshot_diff_levels: int = 0
    unassigned_tokens: int = 0
    snapshot_retries_exhausted: int = 0
    """Tokens that hit ``max_snapshot_retries`` without a snapshot (S10)."""

    def __post_init__(self) -> None:
        if self.started_at.tzinfo is None or self.started_at.utcoffset() is None:
            raise ValueError("started_at must be timezone-aware")
