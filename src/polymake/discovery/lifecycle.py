"""Discovery lifecycle.

Plan: docs/plans/phase1-discovery.md section 2.4.

This module currently holds the reason vocabulary only; steps S7 and S8 add the
lifecycle functions. Reasons are informational (CF8): consumers must not branch
on them, and the vocabulary may change. When one event has several causes, the
reason is the one for the state change, or ``KICKOFF_CHANGED`` for a same-state
event.
"""

from __future__ import annotations

import typing

__all__ = [
    "ARCHIVED",
    "CLOSED_PENDING_RESOLUTION",
    "FIRST_SEEN",
    "KICKOFF_CHANGED",
    "KICKOFF_TIME",
    "KICKOFF_UNKNOWN",
    "RESOLUTION_TIMEOUT",
    "RESOLVED",
    "RESUMED",
    "SUSPENDED",
    "TIME_WINDOW",
]

FIRST_SEEN: typing.Final = "first_seen"
TIME_WINDOW: typing.Final = "time_window"
KICKOFF_TIME: typing.Final = "kickoff_time"
KICKOFF_CHANGED: typing.Final = "kickoff_changed"
KICKOFF_UNKNOWN: typing.Final = "kickoff_unknown"
SUSPENDED: typing.Final = "suspended"
RESUMED: typing.Final = "resumed"
CLOSED_PENDING_RESOLUTION: typing.Final = "closed_pending_resolution"
RESOLVED: typing.Final = "resolved"
RESOLUTION_TIMEOUT: typing.Final = "resolution_timeout"
ARCHIVED: typing.Final = "archived"
