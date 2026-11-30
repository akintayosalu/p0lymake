"""D0: reason vocabulary constants (plan docs/plans/phase1-discovery.md section 2.4).

Constant names are the upper-cased reason strings (e.g. ``FIRST_SEEN = "first_seen"``).
"""

from __future__ import annotations

import pytest

from polymake.discovery import lifecycle

REASONS = [
    "first_seen",
    "time_window",
    "kickoff_time",
    "kickoff_changed",
    "kickoff_unknown",
    "suspended",
    "resumed",
    "closed_pending_resolution",
    "resolved",
    "resolution_timeout",
    "archived",
]


@pytest.mark.parametrize("reason", REASONS)
def test_constant_equals_reason_string(reason: str) -> None:
    assert getattr(lifecycle, reason.upper()) == reason
