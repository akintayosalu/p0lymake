"""Helpers shared by the store implementations (plan S13 to S15)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

from polymake.contracts.store import STORE_LOGGER_NAME
from polymake.events.base import EventBase
from polymake.events.registry import EVENT_TYPES, UnknownEventTypeError, event_type_of

__all__ = [
    "EPOCH",
    "I64_MIN",
    "check_batch_size",
    "check_max_rows_per_step",
    "check_registered",
    "from_us",
    "log_conflict",
    "logger",
    "retention_cutoff_us",
    "to_us",
    "type_names",
    "utc_aware",
    "utc_bound",
]

logger = logging.getLogger(STORE_LOGGER_NAME)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ONE_US = timedelta(microseconds=1)

I64_MIN = -(2**63)
"""The smallest SQLite integer: an open lower bound for keyset cursors."""


def to_us(dt: datetime) -> int:
    """Exact integer microseconds since the Unix epoch for an aware datetime."""
    return (dt - EPOCH) // _ONE_US


def from_us(value: int) -> datetime:
    """Inverse of ``to_us``: a UTC-aware datetime."""
    return EPOCH + timedelta(microseconds=value)


def utc_bound(dt: datetime | None, name: str) -> datetime | None:
    """Validate a replay bound: ``None`` stays open, naive datetimes are rejected."""
    return None if dt is None else utc_aware(dt, f"replay {name}")


def utc_aware(dt: datetime, name: str) -> datetime:
    """``dt`` in UTC; a naive datetime raises ``ValueError`` naming ``name``."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware, got naive {dt!r}")
    return dt.astimezone(UTC)


def retention_cutoff_us(cutoff: datetime) -> int:
    """``to_us`` of a retention cutoff; a naive (timezone-unaware) cutoff is rejected."""
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError(f"retention cutoff must be timezone-aware, got naive {cutoff!r}")
    return to_us(cutoff)


def check_max_rows_per_step(max_rows_per_step: int) -> None:
    if max_rows_per_step < 1:
        raise ValueError(f"max_rows_per_step must be >= 1, got {max_rows_per_step}")


def check_batch_size(batch_size: int) -> None:
    if batch_size < 1:
        raise ValueError(f"batch_size must be >= 1, got {batch_size}")


def check_registered(events: Sequence[EventBase]) -> None:
    """Reject the whole batch if any event is not an instance of its registered class.

    Raises ``UnknownEventTypeError`` (a ``ValueError``) before anything is stored, so
    only events that ``parse_event`` can read back are ever written.
    """
    for event in events:
        if EVENT_TYPES.get(event.type) is not type(event):
            raise UnknownEventTypeError(
                f"unregistered event type {event.type!r} ({type(event).__name__})"
            )


def type_names(types: Sequence[type[EventBase]] | None) -> frozenset[str] | None:
    """``None`` means every type; an empty sequence means no types."""
    if types is None:
        return None
    return frozenset(event_type_of(cls) for cls in types)


def log_conflict(event_id: UUID, seq: int) -> None:
    logger.warning(
        "conflicting duplicate event_id %s: contents differ from stored seq %d; "
        "keeping the original",
        event_id,
        seq,
    )
