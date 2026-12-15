"""Market-data counters.

Plan: docs/plans/phase1-marketdata.md section 2.4. Plain mutable counters owned by the
service and exposed read-only; the first-run measurement reads them (CF14).

Band counters (book-storage plan M5): ``dropped_by_reason`` gains ``out_of_band``,
``awaiting_delta``, ``snapshot_unchanged``, ``book_not_recorded``, ``duplicate_entry``,
``unsequenced_entry`` and ``stale_unsequenced_book`` (an unsequenced book equal to the full book
of a token that holds a cursor, OQ15; the runner reports them per hour), ``resyncs_by_reason``
gains ``seq_gap``, and ``mirror`` holds the live mirror check (BS21) by ``neg_risk`` class.
``book_mismatch_at_seq`` counts sequenced books at the token's cursor that differ from its full
book (OQ17), a live health signal. The drift counters were deleted with the drift check (BS20).

Overflow counters (M6, BS9): ``inbound_overflows`` counts episodes (from the first dropped frame
until the runner hands the pending overflow to the core), ``overflow_frames_dropped`` the
dropped frames and ``overflow_trades_lost`` the trades they carried.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Literal

__all__ = ["MIRROR_CLASSES", "MarketDataStats", "MirrorOutcome"]

MirrorOutcome = Literal["ok", "violation"]

MIRROR_CLASSES: Final = ("neg_risk", "binary", "unknown")
"""``mirror`` keys: the market's ``neg_risk`` True, False, or unknown (``None``)."""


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
    resyncs_by_reason: dict[str, int] = field(default_factory=dict[str, int])
    reconnects: int = 0
    inbound_overflows: int = 0
    """Inbound overflow episodes (M6)."""
    overflow_frames_dropped: int = 0
    """Inbound frames dropped on a full queue (M6, BS9)."""
    overflow_trades_lost: int = 0
    """``last_trade_price`` messages in those frames (M6)."""
    snapshot_diff_levels: int = 0
    book_mismatch_at_seq: int = 0
    """Sequenced books at the token's cursor ``(epoch, seq)`` that differ from its full book
    (OQ17). The book still replaces the full book; not counted while awaiting."""
    unassigned_tokens: int = 0
    snapshot_retries_exhausted: int = 0
    """Tokens that hit ``max_snapshot_retries`` without a snapshot (S10)."""
    mirror: dict[str, dict[MirrorOutcome, int]] = field(
        default_factory=dict[str, dict[MirrorOutcome, int]]
    )
    """Live mirror check (BS21), one count per entry pair: ``{class: {"ok": n, "violation": n}}``
    with the class from ``MIRROR_CLASSES``. A class appears with both keys once it is seen."""

    @property
    def mirror_ok(self) -> dict[str, int]:
        """Mirror-check passes by ``neg_risk`` class (a view of ``mirror``)."""
        return {c: o["ok"] for c, o in self.mirror.items()}

    @property
    def mirror_violation(self) -> dict[str, int]:
        """Mirror-check failures by ``neg_risk`` class (a view of ``mirror``)."""
        return {c: o["violation"] for c, o in self.mirror.items()}

    def __post_init__(self) -> None:
        if self.started_at.tzinfo is None or self.started_at.utcoffset() is None:
            raise ValueError("started_at must be timezone-aware")
