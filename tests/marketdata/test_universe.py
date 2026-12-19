"""S7: universe fold and subscription eligibility (plan phase1-marketdata.md, MD3, MD11, CF8)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from polymake.events import EventBase, LifecycleState, ResolutionKind
from polymake.events.registry import parse_event
from polymake.marketdata.universe import Universe, apply, eligible, rehydrate_universe
from tests.conftest import T0, make_band_delta, make_band_snapshot, make_trade
from tests.marketdata._universe_helpers import discovered, info, lifecycle

SAMPLE_STREAM = Path(__file__).parents[1] / "fixtures" / "events" / "phase1_sample_stream.jsonl"


def fold(*events: EventBase) -> tuple[Universe, tuple[str, ...]]:
    u = Universe()
    warnings: tuple[str, ...] = ()
    for e in events:
        warnings += tuple(apply(u, e))
    return u, warnings


def _start() -> list[EventBase]:
    return [
        discovered(info("m1", accepting_orders=True)),
        lifecycle("m1", from_state=None, to_state="discovered", accepting_orders=True),
    ]


def _to(state_from: str, state_to: str, **extra: Any) -> EventBase:
    return lifecycle("m1", from_state=state_from, to_state=state_to, **extra)


def _resolved() -> EventBase:
    return lifecycle(
        "m1",
        from_state="in_play",
        to_state="resolved",
        resolution_kind=ResolutionKind.FIFTY_FIFTY,
    )


def test_criterion_1_discovered_then_discovered_state_not_eligible() -> None:
    u, w = fold(*_start())
    view = u.markets["m1"]
    assert view.state is LifecycleState.DISCOVERED
    assert view.accepting_orders is True
    assert not eligible(view)
    assert w == ()


def test_criterion_2_watching_entry_window_in_play_are_eligible() -> None:
    events = _start()
    u, _ = fold(*events)
    for a, b in (
        ("discovered", "watching"),
        ("watching", "entry_window"),
        ("entry_window", "in_play"),
    ):
        apply(u, _to(a, b))
        assert u.markets["m1"].state is LifecycleState(b)
        assert eligible(u.markets["m1"]), b


def test_criterion_3_accepting_orders_false_then_true_toggles_eligibility() -> None:
    u, _ = fold(*_start(), _to("discovered", "watching"))
    assert eligible(u.markets["m1"])
    apply(u, _to("watching", "watching", accepting_orders=False))
    assert u.markets["m1"].state is LifecycleState.WATCHING
    assert u.markets["m1"].accepting_orders is False
    assert not eligible(u.markets["m1"])
    apply(u, _to("watching", "watching", accepting_orders=True))
    assert eligible(u.markets["m1"])


def test_criterion_4_kickoff_change_with_none_keeps_accepting_orders() -> None:
    kick = T0 + timedelta(hours=5)
    u, _ = fold(
        *_start(),
        _to("discovered", "watching"),
        _to("watching", "watching", accepting_orders=False),
    )
    apply(
        u,
        _to(
            "watching",
            "watching",
            previous_game_start_at=T0,
            new_game_start_at=kick,
            accepting_orders=None,
        ),
    )
    assert u.markets["m1"].accepting_orders is False
    assert not eligible(u.markets["m1"])
    # and the other direction: a kept True stays True
    u2, _ = fold(*_start(), _to("discovered", "watching"))
    apply(
        u2,
        _to("watching", "watching", previous_game_start_at=T0, new_game_start_at=kick),
    )
    assert u2.markets["m1"].accepting_orders is True
    assert eligible(u2.markets["m1"])


def test_criterion_5_resolved_not_eligible_and_ignores_later_events() -> None:
    u, _ = fold(*_start(), _to("discovered", "in_play"), _resolved())
    view = u.markets["m1"]
    assert view.state is LifecycleState.RESOLVED
    assert not eligible(view)
    for later in (
        discovered(info("m1", liquidity="999")),
        _to("discovered", "watching", accepting_orders=True),
        lifecycle("m1", from_state="in_play", to_state="in_play", accepting_orders=True),
    ):
        assert tuple(apply(u, later)) == ()
        assert u.markets == {"m1": view}


def test_criterion_6_entry_window_back_to_discovered_not_eligible() -> None:
    u, _ = fold(*_start(), _to("discovered", "watching"), _to("watching", "entry_window"))
    assert eligible(u.markets["m1"])
    apply(u, _to("entry_window", "discovered"))
    assert u.markets["m1"].state is LifecycleState.DISCOVERED
    assert not eligible(u.markets["m1"])


def test_criterion_7_orphan_lifecycle_warns_and_creates_no_view() -> None:
    u = Universe()
    w = apply(u, lifecycle("ghost", from_state=None, to_state="discovered"))
    assert tuple(w) == ("orphan",)
    assert u.markets == {}


def test_criterion_8_repeat_discovered_updates_info() -> None:
    u, _ = fold(*_start(), _to("discovered", "watching"))
    w = apply(u, discovered(info("m1", liquidity="1234.5")))
    assert tuple(w) == ()
    view = u.markets["m1"]
    assert view.info.liquidity is not None and str(view.info.liquidity) == "1234.5"
    assert view.state is LifecycleState.WATCHING  # lifecycle state is not reset
    assert eligible(view)


def test_criterion_8_different_token_ids_identity_conflict_keeps_old_view() -> None:
    u, _ = fold(*_start())
    before = u.markets["m1"]
    w = apply(u, discovered(info("m1", tokens=("other-A", "other-B"), liquidity="5")))
    assert tuple(w) == ("identity_conflict",)
    assert u.markets["m1"] == before


def test_criterion_8_apply_is_idempotent() -> None:
    u = Universe()
    for ev in (
        discovered(info("m1", liquidity="7")),
        lifecycle("m1", from_state=None, to_state="discovered", accepting_orders=True),
    ):
        apply(u, ev)
        once = dict(u.markets)
        assert tuple(apply(u, ev)) == ()
        assert u.markets == once


def test_criterion_9_reason_strings_never_affect_the_fold() -> None:
    def events(r1: str | None, r2: str | None, r3: str | None) -> list[EventBase]:
        return [
            discovered(info("m1")),
            lifecycle("m1", from_state=None, to_state="discovered", reason=r1),
            lifecycle("m1", from_state="discovered", to_state="watching", reason=r2),
            lifecycle(
                "m1", from_state="watching", to_state="watching", accepting_orders=False, reason=r3
            ),
        ]

    a = rehydrate_universe(events("seen", "in_horizon", "suspended"))
    b = rehydrate_universe(events(None, "closed_pending_resolution", "accepting_orders"))
    assert a == b
    assert not eligible(a.markets["m1"])


def test_criterion_10_sample_stream_folds_to_resolved_m1() -> None:
    events = [parse_event(line) for line in SAMPLE_STREAM.read_text().splitlines()]
    assert any(e.type == "trade.observed" for e in events)  # non-market events are ignored
    u = rehydrate_universe(events)
    assert set(u.markets) == {"m1"}
    assert u.markets["m1"].state is LifecycleState.RESOLVED
    assert not eligible(u.markets["m1"])


def test_criterion_10_book_trade_events_are_ignored() -> None:
    noise = [make_band_snapshot(), make_band_delta(), make_trade(3)]
    u = rehydrate_universe([*noise, *_start(), *noise])
    assert set(u.markets) == {"m1"}
    u2 = rehydrate_universe(_start())
    assert u == u2


def test_criterion_11_rehydrate_equals_event_by_event_fold() -> None:
    events = [
        *_start(),
        discovered(info("m2", game_id="200")),
        lifecycle("m2", from_state=None, to_state="discovered"),
        _to("discovered", "watching"),
        lifecycle("ghost", from_state=None, to_state="discovered"),
        _to("watching", "watching", accepting_orders=False),
        discovered(info("m1", liquidity="3")),
    ]
    folded, _ = fold(*events)
    # a generator, to show any Iterable is accepted
    u = rehydrate_universe(e for e in events)
    assert u == folded


def test_criterion_12_discovered_not_accepting_stays_ineligible_until_true() -> None:
    u, _ = fold(
        discovered(info("m1", accepting_orders=False)),
        lifecycle("m1", from_state=None, to_state="discovered", accepting_orders=False),
        _to("discovered", "watching"),
    )
    assert u.markets["m1"].state is LifecycleState.WATCHING
    assert not eligible(u.markets["m1"])
    apply(u, _to("watching", "watching", accepting_orders=True))
    assert eligible(u.markets["m1"])


def test_review_mixed_replay_folds_markets_and_warns_once_each() -> None:
    events: list[EventBase] = [
        make_band_snapshot(),  # non-market
        make_trade(2),  # non-market
        lifecycle("ghost", from_state="discovered", to_state="watching"),  # orphan
        discovered(info("m1", tokens=("a", "b"))),  # applied
        lifecycle("m1", from_state="discovered", to_state="watching"),  # applied
        lifecycle("m1", from_state="discovered", to_state="watching"),  # no-op repeat
        discovered(info("m1", tokens=("a", "c"))),  # identity conflict
        discovered(info("m2")),  # applied
    ]
    u, warnings = fold(*events)
    assert set(u.markets) == {"m1", "m2"}
    assert u.markets["m1"].state is LifecycleState.WATCHING
    assert sorted(warnings) == ["identity_conflict", "orphan"]
    assert rehydrate_universe(events) == u


def test_review_rehydrate_at_scale_is_fast_and_matches_apply_fold() -> None:
    import time

    n = 20_000
    events: list[EventBase] = []
    for i in range(n):
        mid = f"m{i}"
        events.append(discovered(info(mid)))
        events.append(lifecycle(mid, from_state=None, to_state="discovered"))
        events.append(lifecycle(mid, from_state="discovered", to_state="watching"))
        events.append(lifecycle(mid, from_state="watching", to_state="entry_window"))
    start = time.perf_counter()
    u = rehydrate_universe(events)
    elapsed = time.perf_counter() - start
    assert elapsed < 5.0, f"rehydrate took {elapsed:.2f}s"
    assert len(u.markets) == n
    assert u.markets["m19999"].state is LifecycleState.ENTRY_WINDOW

    sample = events[:400]
    expected, _ = fold(*sample)
    got = rehydrate_universe(sample)
    assert got == expected
