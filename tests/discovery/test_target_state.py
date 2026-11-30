"""S7: time-window target state (plan docs/plans/phase1-discovery.md step S7).

W = 48h, E = 12h, now = T0 unless stated. Decisions OD5, OD6, OD8.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.lifecycle import target_state
from polymake.events.primitives import LifecycleState as S
from tests.discovery.lifecycle_helpers import CFG, T0, make_cfg

US = timedelta(microseconds=1)
H = timedelta(hours=1)


def _ts(
    current: S | None, kickoff: datetime | None, now: datetime = T0, cfg: DiscoveryConfig = CFG
) -> S:
    return target_state(current=current, kickoff=kickoff, now=now, cfg=cfg)


# Criterion 1
@pytest.mark.parametrize(
    ("kickoff", "expected"),
    [
        (T0 + 49 * H, S.DISCOVERED),
        (T0 + 48 * H, S.WATCHING),
        (T0 + 48 * H + US, S.DISCOVERED),
    ],
)
def test_c1_watch_boundary_is_inclusive(kickoff: datetime, expected: S) -> None:
    assert _ts(None, kickoff) is expected


# Criterion 2
@pytest.mark.parametrize(
    ("kickoff", "expected"),
    [(T0 + 12 * H, S.ENTRY_WINDOW), (T0 + 12 * H + US, S.WATCHING)],
)
def test_c2_entry_boundary_is_inclusive(kickoff: datetime, expected: S) -> None:
    assert _ts(None, kickoff) is expected


# Criterion 3
@pytest.mark.parametrize(
    ("kickoff", "expected"),
    [
        (T0, S.IN_PLAY),
        (T0 + US, S.ENTRY_WINDOW),
        (T0 - 3 * H, S.IN_PLAY),
    ],
)
def test_c3_kickoff_boundary_is_inclusive(kickoff: datetime, expected: S) -> None:
    assert _ts(None, kickoff) is expected


# Criterion 4
@pytest.mark.parametrize(
    ("current", "expected"),
    [
        (None, S.DISCOVERED),
        (S.DISCOVERED, S.DISCOVERED),
        (S.WATCHING, S.WATCHING),
        (S.ENTRY_WINDOW, S.WATCHING),
        (S.IN_PLAY, S.IN_PLAY),
    ],
)
def test_c4_unknown_kickoff(current: S | None, expected: S) -> None:
    assert _ts(current, None) is expected


# Criterion 5
def test_c5_in_play_never_moves_back() -> None:
    assert _ts(S.IN_PLAY, T0 + 5 * H) is S.IN_PLAY


def test_c5_in_play_never_moves_back_for_any_future_kickoff() -> None:
    for hours in (1, 11, 13, 47, 49, 24 * 30):
        assert _ts(S.IN_PLAY, T0 + hours * H) is S.IN_PLAY


# Criterion 6
def test_c6_entry_window_demotes_to_watching() -> None:
    assert _ts(S.ENTRY_WINDOW, T0 + 30 * H) is S.WATCHING


def test_c6_entry_window_demotes_to_discovered() -> None:
    assert _ts(S.ENTRY_WINDOW, T0 + 100 * H) is S.DISCOVERED


def test_c6_watching_can_demote_to_discovered_and_promote_to_in_play() -> None:
    assert _ts(S.WATCHING, T0 + 100 * H) is S.DISCOVERED
    assert _ts(S.WATCHING, T0 - H) is S.IN_PLAY


# Criterion 7
@pytest.mark.parametrize(
    "kickoff",
    [None, T0 - 5 * H, T0, T0 + US, T0 + 6 * H, T0 + 30 * H, T0 + 100 * H],
)
def test_c7_resolved_stays_resolved(kickoff: datetime | None) -> None:
    assert _ts(S.RESOLVED, kickoff) is S.RESOLVED


# Criterion 8
@pytest.mark.parametrize("offset_hours", [-8, -5, 1, 5.5, 14])
def test_c8_non_utc_now_gives_same_answer(offset_hours: float) -> None:
    tz = timezone(timedelta(hours=offset_hours))
    now_local = T0.astimezone(tz)
    assert now_local.utcoffset() != timedelta(0)
    for kickoff in (T0 + 48 * H, T0 + 48 * H + US, T0 + 12 * H, T0, T0 + US, T0 - H):
        assert _ts(None, kickoff, now_local) is _ts(None, kickoff, T0)


def test_c8_non_utc_kickoff_is_compared_by_instant() -> None:
    tz = timezone(timedelta(hours=9))
    assert _ts(None, (T0 + 12 * H).astimezone(tz)) is S.ENTRY_WINDOW


# Extra: now moves, kickoff fixed (the clock-driven walk through the windows)
def test_walk_through_windows_as_now_advances() -> None:
    kickoff = T0 + 100 * H
    seen = [
        _ts(None, kickoff, kickoff - 60 * H),
        _ts(None, kickoff, kickoff - 48 * H),
        _ts(None, kickoff, kickoff - 12 * H),
        _ts(None, kickoff, kickoff),
    ]
    assert seen == [S.DISCOVERED, S.WATCHING, S.ENTRY_WINDOW, S.IN_PLAY]


# OD5/config: entry_lead == watch_lead skips WATCHING
def test_entry_lead_equal_to_watch_lead_goes_straight_to_entry_window() -> None:
    cfg = make_cfg(watch=24 * H, entry=24 * H)
    assert _ts(None, T0 + 24 * H + US, cfg=cfg) is S.DISCOVERED
    assert _ts(None, T0 + 24 * H, cfg=cfg) is S.ENTRY_WINDOW
    assert _ts(S.DISCOVERED, T0 + 24 * H, cfg=cfg) is S.ENTRY_WINDOW
    assert _ts(None, T0 + 30 * H, cfg=cfg) is S.DISCOVERED


def test_entry_lead_equal_to_watch_lead_unknown_kickoff_demotes_to_watching() -> None:
    cfg = make_cfg(watch=24 * H, entry=24 * H)
    assert _ts(S.ENTRY_WINDOW, None, cfg=cfg) is S.WATCHING


# Purity: same inputs, same output
def test_target_state_is_deterministic() -> None:
    assert {_ts(S.WATCHING, T0 + 10 * H) for _ in range(3)} == {S.ENTRY_WINDOW}
