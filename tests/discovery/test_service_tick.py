"""S12: ``DiscoveryService.poll()`` and ``evaluate()`` (plan docs/plans/phase1-discovery.md).

Interface under test (``polymake.discovery.service``):

- ``DiscoveryService(source, bus, clock, cfg, *, state=None)``
- ``await poll() -> TickReport`` and ``await evaluate() -> TickReport``
- ``TickReport`` with ``markets_seen``, ``rejected`` (reason to count), ``warnings`` (name to
  count), ``events_published`` (int), ``errors`` (a sized sequence), ``truncated`` (bool) and
  ``gamma_calls`` (int, the number of ``GammaSource`` calls made in that tick)
- ``DiscoveryConfigError`` (raised by ``poll`` for a configured league missing from ``/sports``)

The tests use no ``emit`` or ``rehydrate`` internals: what was published is read off a recording
bus. Expected counts and sequences are computed from the fixtures with the merged pure functions.
Test names carry the acceptance criterion (``test_s12_cN_...``).
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import cast

import pytest

from polymake.contracts.bus import BusClosedError
from polymake.discovery.config import DiscoveryConfig, LeagueConfig
from polymake.discovery.gamma_parse import parse_page
from polymake.discovery.mapping import extract_observations
from polymake.discovery.model import DiscoveryState, Final, LeagueRef, Track
from polymake.discovery.resolution import derive_resolution
from polymake.discovery.service import DiscoveryConfigError, DiscoveryService
from polymake.events import (
    EventBase,
    LifecycleState,
    MarketDiscovered,
    MarketLifecycleChanged,
    ResolutionKind,
    Sport,
)
from tests.conftest import FixedClock
from tests.discovery.service_helpers import (
    NOW,
    AdvancingClock,
    RecordingBus,
    ScriptedGammaSource,
    expected_poll,
    fixture_listings,
    market_id_of,
    read_fixture,
    signature,
    state_of,
    synthetic_track,
)

S = LifecycleState
CFG = DiscoveryConfig()
NBA_TAG = 745
NFL_TAG = 450
EPL_TAG = 306


def _make(
    *,
    cfg: DiscoveryConfig = CFG,
    clock: FixedClock | AdvancingClock | None = None,
    bus: RecordingBus | None = None,
    state: DiscoveryState | None = None,
    stamp: bool = True,
    markets_text: str = "[]",
    sports_failures: int = 0,
    failing_tags: set[int] | None = None,
) -> tuple[DiscoveryService, ScriptedGammaSource, RecordingBus, FixedClock]:
    sports_text, listings = fixture_listings(cfg)
    fixed = clock if isinstance(clock, FixedClock) else FixedClock(NOW)
    the_clock = clock if clock is not None else fixed
    source = ScriptedGammaSource(
        sports_text=sports_text,
        listings=listings,
        markets_text=markets_text,
        stamp=fixed.now if stamp else None,
        sports_failures=sports_failures,
        failing_tags=failing_tags,
    )
    the_bus = bus if bus is not None else RecordingBus()
    service = DiscoveryService(source, the_bus, the_clock, cfg, state=state)
    return service, source, the_bus, fixed


# --- criterion 1 to 3 ----------------------------------------------------------------------------


async def test_s12_c1_first_poll_discovers_every_in_scope_market_in_step_order() -> None:
    exp = expected_poll(
        cfg=CFG, listings=fixture_listings(CFG)[1], sports_text=fixture_listings(CFG)[0], now=NOW
    )
    assert len(exp.order) > 20  # the fixtures hold plenty of in-scope markets
    service, source, bus, _ = _make()
    report = await service.poll()
    discovered = [e for e in bus.events if isinstance(e, MarketDiscovered)]
    assert len(discovered) == len(exp.order)
    assert len({e.payload.market.market_id for e in discovered}) == len(exp.order)
    assert [signature(e) for e in bus.events] == exp.flat()
    assert len(source.of_kind("sports")) == 1
    assert report.events_published == len(bus.events)
    assert report.gamma_calls == len(source.calls)
    assert len(report.errors) == 0


async def test_s12_c1_every_market_is_discovered_before_its_lifecycle_events() -> None:
    service, _, bus, _ = _make()
    await service.poll()
    seen: set[str] = set()
    for event in bus.events:
        mid = market_id_of(event)
        if isinstance(event, MarketDiscovered):
            assert mid not in seen
            seen.add(mid)
        else:
            assert mid in seen


async def test_s12_c1_published_events_are_built_by_the_discovery_component() -> None:
    service, _, bus, _ = _make()
    await service.poll()
    assert bus.events
    assert {e.source.value for e in bus.events} == {"discovery"}
    assert len({e.event_id for e in bus.events}) == len(bus.events)


async def test_s12_c2_companion_markets_are_discovered_from_the_listing_alone() -> None:
    service, source, bus, _ = _make()
    await service.poll()
    companion = re.compile(r"\d{4}-\d{2}-\d{2}-.+")
    slugs = [
        e.payload.market.event_slug or "" for e in bus.events if isinstance(e, MarketDiscovered)
    ]
    assert sum(1 for s in slugs if companion.search(s)) > 0
    assert {c.kind for c in source.calls} <= {"sports", "list_events"}


async def test_s12_c3_a_second_poll_with_the_same_responses_and_now_publishes_nothing() -> None:
    service, source, bus, _ = _make()
    await service.poll()
    first = len(bus.events)
    assert first > 0
    report = await service.poll()
    assert len(bus.events) == first
    assert report.events_published == 0
    assert len(source.of_kind("sports")) == 1


# --- criterion 4 and 10: /sports -----------------------------------------------------------------


async def test_s12_c4_a_configured_league_missing_from_sports_raises_and_publishes_nothing() -> (
    None
):
    cfg = DiscoveryConfig(
        leagues=(*CFG.leagues, LeagueConfig(code="zzz-not-a-league", sport=Sport.SOCCER))
    )
    service, source, bus, _ = _make(cfg=cfg)
    with pytest.raises(DiscoveryConfigError):
        await service.poll()
    assert bus.events == []
    assert source.of_kind("list_events") == []


async def test_s12_c10_a_gamma_error_on_sports_publishes_nothing_and_is_retried_next_poll() -> None:
    service, source, bus, _ = _make(sports_failures=1)
    report = await service.poll()
    assert bus.events == []
    assert len(report.errors) == 1
    assert len(source.of_kind("sports")) == 1
    report2 = await service.poll()
    assert len(source.of_kind("sports")) == 2
    assert len(report2.errors) == 0
    assert any(isinstance(e, MarketDiscovered) for e in bus.events)
    await service.poll()
    assert len(source.of_kind("sports")) == 2  # resolved once, then cached


async def test_s12_c10_with_sports_down_tracked_markets_still_get_their_clock_driven_events() -> (
    None
):
    due = synthetic_track("t-due", state=S.WATCHING, kickoff=NOW + timedelta(hours=6))
    quiet = synthetic_track("t-quiet", state=S.WATCHING, kickoff=NOW + timedelta(hours=30))
    service, source, bus, _ = _make(state=state_of(due, quiet), sports_failures=1)
    report = await service.poll()
    assert [signature(e) for e in bus.events] == [
        ("market.lifecycle_changed", "t-due", S.WATCHING, S.ENTRY_WINDOW)
    ]
    event = bus.events[0]
    assert isinstance(event, MarketLifecycleChanged) and event.payload.raw is None
    assert not any(isinstance(e, MarketDiscovered) for e in bus.events)
    assert len(report.errors) == 1
    assert [c.kind for c in source.calls] == ["sports"]  # no listing, no re-fetch
    assert report.events_published == 1
    assert service.state.tracks["t-due"].state is S.ENTRY_WINDOW


# --- criterion 5 and 6: pagination ----------------------------------------------------------------


async def test_s12_c5_two_page_listings_request_the_second_page_with_the_cursor() -> None:
    _, listings = fixture_listings(CFG)
    nfl_cursor = parse_page(read_fixture("events_nfl_p1.json")).next_cursor
    epl_cursor = parse_page(read_fixture("events_epl_p1.json")).next_cursor
    assert nfl_cursor and epl_cursor
    service, source, _, _ = _make()
    await service.poll()
    for tag, cursor in ((NFL_TAG, nfl_cursor), (EPL_TAG, epl_cursor)):
        cursors = [c.after_cursor for c in source.of_kind("list_events") if c.tag_id == tag]
        assert cursors == [None, cursor]
    # leagues with a single page are listed once
    nba = [c for c in source.of_kind("list_events") if c.tag_id == NBA_TAG]
    assert len(nba) == 1
    assert set(listings) >= {NBA_TAG, NFL_TAG, EPL_TAG}


async def test_s12_c5_epl_page_two_markets_are_discovered() -> None:
    service, _, bus, _ = _make()
    await service.poll()
    slugs = {e.payload.market.event_slug for e in bus.events if isinstance(e, MarketDiscovered)}
    assert "epl-tot-ful-2026-12-03" in slugs
    assert "epl-tot-ful-2026-12-03-more-markets" in slugs


async def test_s12_c5_nfl_page_two_is_read_and_all_its_markets_are_type_excluded() -> None:
    nfl_p2_markets = len(parse_page(read_fixture("events_nfl_p2.json")).items[0]["markets"])
    assert nfl_p2_markets > 0
    sports_text, listings = fixture_listings(CFG)
    exp = expected_poll(cfg=CFG, listings=listings, sports_text=sports_text, now=NOW)
    service, _, bus, _ = _make()
    report = await service.poll()
    assert report.rejected["market_type_excluded"] >= nfl_p2_markets
    assert dict(report.rejected) == dict(exp.rejected)
    discovered_slugs = {
        e.payload.market.event_slug for e in bus.events if isinstance(e, MarketDiscovered)
    }
    assert "nfl-car-tb-2026-12-01-first-td-scorer" not in discovered_slugs


def _epl_page_two_tracks() -> list[Track]:
    """Tracks (built with ``step``) for the in-scope markets that exist only on EPL page 2."""
    from polymake.discovery.lifecycle import step

    league = LeagueRef(code="epl", sport=Sport.SOCCER, tag_id=EPL_TAG)
    items = parse_page(read_fixture("events_epl_p2.json")).items
    obs_list = extract_observations(items, league=league, cfg=CFG).observations
    tracks: list[Track] = []
    for obs in obs_list:
        res = step(None, obs, now=NOW, cfg=CFG)
        if res.track is not None:
            tracks.append(res.track)
    return tracks


async def test_s12_c6_max_pages_truncation_is_reported_and_tracked_page_two_markets_are_refetched(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tracks = _epl_page_two_tracks()
    wanted = {
        t.info.market_id
        for t in tracks
        if (t.info.event_slug or "").startswith("epl-tot-ful-2026-12-03")
    }
    assert wanted
    cfg = DiscoveryConfig(max_pages=1)
    state = state_of(*tracks)
    service, source, bus, _ = _make(cfg=cfg, state=state)
    with caplog.at_level(logging.WARNING, logger="polymake.discovery"):
        report = await service.poll()
    assert report.truncated is True
    assert any(
        r.levelno == logging.WARNING and r.name.startswith("polymake.discovery")
        for r in caplog.records
    )
    epl_calls = [c for c in source.of_kind("list_events") if c.tag_id == EPL_TAG]
    assert len(epl_calls) == 1 and epl_calls[0].after_cursor is None
    refetched = {i for c in source.of_kind("get_markets") for i in c.market_ids}
    assert wanted <= refetched
    # not treated as missing: nothing is published for them
    assert not any(market_id_of(e) in wanted for e in bus.events)


async def test_s12_c6_a_full_listing_is_not_truncated() -> None:
    service, _, _, _ = _make()
    report = await service.poll()
    assert report.truncated is False


# --- criterion 7 and 8: tracked markets missing from the listing ----------------------------------


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="F-ID unsettled")
async def test_s12_c7_a_missing_tracked_market_closed_with_final_prices_is_resolved() -> None:
    league = LeagueRef(code="nba", sport=Sport.NBA, tag_id=NBA_TAG)
    items = parse_page(read_fixture("closed_nba.json")).items
    final_obs = [
        o
        for o in extract_observations(items, league=league, cfg=CFG).observations
        if isinstance(derive_resolution(o), Final)
    ]
    assert final_obs
    obs = final_obs[0]
    track = synthetic_track(
        obs.info.market_id, state=S.IN_PLAY, kickoff=obs.info.game_start_at
    ).model_copy(update={"info": obs.info})
    body = "[" + obs.raw + "]"  # by-id envelope: F-ID unsettled, a bare list is a guess
    service, _, bus, _ = _make(state=state_of(track), markets_text=body)
    await service.poll()
    resolved = [
        e
        for e in bus.events
        if isinstance(e, MarketLifecycleChanged) and e.payload.to_state is S.RESOLVED
    ]
    assert [e.payload.market_id for e in resolved] == [obs.info.market_id]
    assert resolved[0].payload.resolution_kind is ResolutionKind.NORMAL


async def test_s12_c8_150_missing_tracked_markets_are_refetched_in_batches_of_100_and_50() -> None:
    far = NOW + timedelta(days=3)
    tracks = [
        synthetic_track(
            f"tracked-{i:03d}", state=S.DISCOVERED, kickoff=far, league="nfl", sport=Sport.NFL
        )
        for i in range(150)
    ]
    service, source, bus, _ = _make(state=state_of(*tracks))
    await service.poll()
    calls = source.of_kind("get_markets")
    assert [len(c.market_ids) for c in calls] == [100, 50]
    ids = [i for c in calls for i in c.market_ids]
    assert sorted(ids) == sorted(t.info.market_id for t in tracks)
    assert len(set(ids)) == 150
    assert not any(market_id_of(e).startswith("tracked-") for e in bus.events)


async def test_s12_c8_resolved_tracks_are_never_refetched() -> None:
    far = NOW + timedelta(days=3)
    tracks = [
        synthetic_track("done-1", state=S.RESOLVED, kickoff=far),
        synthetic_track("live-1", state=S.DISCOVERED, kickoff=far),
    ]
    service, source, _, _ = _make(state=state_of(*tracks))
    await service.poll()
    ids = {i for c in source.of_kind("get_markets") for i in c.market_ids}
    assert ids == {"live-1"}


async def test_s12_c8_no_refetch_when_every_tracked_market_was_listed() -> None:
    service, source, _, _ = _make()
    await service.poll()
    await service.poll()
    assert source.of_kind("get_markets") == []


# --- criterion 9: league isolation ----------------------------------------------------------------


async def test_s12_c9_a_listing_error_on_one_league_does_not_stop_the_others() -> None:
    tracked = synthetic_track(
        "nba-tracked-1", state=S.WATCHING, kickoff=NOW + timedelta(hours=6), league="nba"
    )
    service, source, bus, _ = _make(state=state_of(tracked), failing_tags={NBA_TAG})
    report = await service.poll()
    assert len(report.errors) == 1
    leagues = {e.payload.market.league for e in bus.events if isinstance(e, MarketDiscovered)}
    assert "nfl" in leagues and "nba" not in leagues
    nba_events = [e for e in bus.events if market_id_of(e) == "nba-tracked-1"]
    assert [signature(e) for e in nba_events] == [
        ("market.lifecycle_changed", "nba-tracked-1", S.WATCHING, S.ENTRY_WINDOW)
    ]
    only = nba_events[0]
    assert isinstance(only, MarketLifecycleChanged) and only.payload.raw is None
    assert [c for c in source.of_kind("list_events") if c.tag_id == NBA_TAG]


async def test_s12_c9_two_failing_leagues_are_both_reported_and_the_rest_are_processed() -> None:
    service, _, bus, _ = _make(failing_tags={NBA_TAG, NFL_TAG})
    report = await service.poll()
    assert len(report.errors) == 2
    leagues = {e.payload.market.league for e in bus.events if isinstance(e, MarketDiscovered)}
    assert "epl" in leagues and not leagues & {"nba", "nfl"}


# --- criterion 11: bus closed mid-poll ------------------------------------------------------------


async def test_s12_c11_bus_closed_on_second_publish_then_a_later_poll_resumes() -> None:
    clean_service, _, clean_bus, _ = _make()
    await clean_service.poll()
    clean = [signature(e) for e in clean_bus.events]
    first_market = clean[0][1]

    bus = RecordingBus(fail_at=2)
    service, _, _, _ = _make(bus=bus)
    with pytest.raises(BusClosedError):
        await service.poll()
    assert [signature(e) for e in bus.events] == [clean[0]]

    bus.fail_at = None
    await service.poll()
    got = [signature(e) for e in bus.events]
    # the first market's MarketDiscovered is not repeated
    assert got.count(clean[0]) == 1
    assert sum(1 for s in got if s[0] == "market.discovered") == sum(
        1 for s in clean if s[0] == "market.discovered"
    )
    # every other market comes out exactly as in a clean run
    for mid in {s[1] for s in clean} - {first_market}:
        assert [s for s in got if s[1] == mid] == [s for s in clean if s[1] == mid]
    # the first market still reaches the same final state
    last = [s for s in got if s[1] == first_market][-1]
    assert last[3] == [s for s in clean if s[1] == first_market][-1][3]
    # OD16: the market was already discovered, so no first_seen is published for it later
    clean_first = [s for s in clean if s[1] == first_market]
    assert len(clean_first) >= 3, "the earliest fixture market must have a time-window event"
    later = [
        e
        for e in bus.events[1:]
        if isinstance(e, MarketLifecycleChanged) and e.payload.market_id == first_market
    ]
    assert later, "the market's remaining lifecycle events are published"
    assert all(e.payload.from_state is not None for e in later)
    assert later[0].payload.from_state is S.DISCOVERED
    # nothing already published is repeated
    assert len({e.event_id for e in bus.events}) == len(bus.events)
    assert sum(1 for s in got if s[1] == first_market) == len(clean_first) - 1


# --- criterion 12: ordering -----------------------------------------------------------------------


async def test_s12_c12_markets_come_out_in_kickoff_then_id_order_with_unknown_kickoffs_last() -> (
    None
):
    sports_text, listings = fixture_listings(CFG)
    exp = expected_poll(cfg=CFG, listings=listings, sports_text=sports_text, now=NOW)
    service, _, bus, _ = _make()
    await service.poll()
    order: list[str] = []
    for e in bus.events:
        mid = market_id_of(e)
        if not order or order[-1] != mid:
            order.append(mid)
    assert len(order) == len(set(order)), "a market's events must be contiguous"
    assert order == exp.order


async def test_s12_c12_a_tracked_market_without_a_kickoff_is_processed_last() -> None:
    stale = synthetic_track(
        "aaa-no-kickoff",
        state=S.WATCHING,
        kickoff=None,
        closed_since=NOW - timedelta(days=8),
        league="nfl",
        sport=Sport.NFL,
    )
    early = synthetic_track(
        "zzz-early",
        state=S.DISCOVERED,
        kickoff=NOW + timedelta(hours=6),
        league="nfl",
        sport=Sport.NFL,
    )
    late = synthetic_track(
        "bbb-late",
        state=S.DISCOVERED,
        kickoff=NOW + timedelta(hours=20),
        league="nfl",
        sport=Sport.NFL,
    )
    service, _, bus, _ = _make(state=state_of(stale, late, early))
    await service.poll()
    ours = {"aaa-no-kickoff", "zzz-early", "bbb-late"}
    ids = [market_id_of(e) for e in bus.events if market_id_of(e) in ours]
    assert ids == ["zzz-early", "bbb-late", "aaa-no-kickoff"]


# --- criterion 13: evaluate -----------------------------------------------------------------------


def _eval_state() -> DiscoveryState:
    return state_of(
        synthetic_track("a-entry-next", state=S.WATCHING, kickoff=NOW + timedelta(hours=13)),
        synthetic_track("b-stays", state=S.WATCHING, kickoff=NOW + timedelta(hours=30)),
        synthetic_track("c-resolved", state=S.RESOLVED, kickoff=NOW - timedelta(hours=5)),
        synthetic_track("d-far", state=S.DISCOVERED, kickoff=NOW + timedelta(hours=100)),
    )


async def test_s12_c13_evaluate_publishes_only_the_boundary_crossing_and_makes_no_gamma_calls() -> (
    None
):
    service, source, bus, clock = _make(state=_eval_state())
    clock.set(NOW + timedelta(hours=1))  # kickoff - E for "a-entry-next", inclusive
    report = await service.evaluate()
    assert [signature(e) for e in bus.events] == [
        ("market.lifecycle_changed", "a-entry-next", S.WATCHING, S.ENTRY_WINDOW)
    ]
    event = bus.events[0]
    assert isinstance(event, MarketLifecycleChanged)
    assert event.ts == NOW + timedelta(hours=1)
    assert event.payload.raw is None
    assert report.gamma_calls == 0
    assert report.events_published == 1
    assert source.calls == []


async def test_s12_c13_evaluate_one_microsecond_before_the_boundary_publishes_nothing() -> None:
    service, source, bus, clock = _make(state=_eval_state())
    clock.set(NOW + timedelta(hours=1) - timedelta(microseconds=1))
    await service.evaluate()
    assert bus.events == []
    assert source.calls == []


async def test_s12_c13_evaluate_is_idempotent_for_the_same_now() -> None:
    service, source, bus, clock = _make(state=_eval_state())
    clock.set(NOW + timedelta(hours=1))
    await service.evaluate()
    report = await service.evaluate()
    assert len(bus.events) == 1
    assert report.events_published == 0
    assert source.calls == []


async def test_s12_c13_evaluate_on_an_empty_service_does_nothing() -> None:
    service, source, bus, _ = _make()
    report = await service.evaluate()
    assert bus.events == [] and source.calls == []
    assert report.gamma_calls == 0 and report.events_published == 0


async def test_s12_c13_evaluate_after_a_poll_makes_no_gamma_calls_and_publishes_in_step_order() -> (
    None
):
    service, source, bus, clock = _make()
    await service.poll()
    calls_after_poll = len(source.calls)
    published = len(bus.events)
    clock.set(NOW + timedelta(hours=30))
    report = await service.evaluate()
    assert len(source.calls) == calls_after_poll
    assert report.gamma_calls == 0
    assert len(bus.events) > published
    new = bus.events[published:]
    assert all(isinstance(e, MarketLifecycleChanged) for e in new)
    assert all(cast("MarketLifecycleChanged", e).payload.raw is None for e in new)


# --- criterion 14: end_date_max -------------------------------------------------------------------


async def test_s12_c14_every_end_date_max_is_now_plus_horizon_plus_slack() -> None:
    service, source, _, clock = _make()
    await service.poll()
    clock.set(NOW + timedelta(hours=2))
    await service.poll()
    calls = source.of_kind("list_events")
    assert len(calls) > 8
    for call in calls:
        assert call.at is not None
        assert call.end_date_max == call.at + CFG.horizon + CFG.listing_end_slack
    assert {c.at for c in calls} == {NOW, NOW + timedelta(hours=2)}


# --- clock handling: one now() per tick, and causation across ticks ----------------------


@pytest.mark.parametrize("kind", ["poll", "evaluate"])
async def test_s12_one_now_per_tick_all_events_share_the_first_now(kind: str) -> None:
    clock = AdvancingClock(NOW)
    service, source, bus, _ = _make(clock=clock, stamp=False)
    n0 = len(clock.history)
    await service.poll()
    first_now = clock.history[n0]
    assert first_now == NOW
    assert bus.events
    assert {e.ts for e in bus.events} == {first_now}
    for call in source.of_kind("list_events"):
        assert call.end_date_max == first_now + CFG.horizon + CFG.listing_end_slack
    published = len(bus.events)

    clock.set(NOW + timedelta(hours=30))
    n1 = len(clock.history)
    await (service.poll() if kind == "poll" else service.evaluate())
    second_now = clock.history[n1]
    assert second_now == NOW + timedelta(hours=30)
    new = bus.events[published:]
    assert new
    assert {e.ts for e in new} == {second_now}


@pytest.mark.parametrize("kind", ["poll", "evaluate"])
async def test_s12_causation_chains_within_and_across_ticks(kind: str) -> None:
    clock = FixedClock(NOW)
    service, _, bus, _ = _make(clock=clock)
    await service.poll()
    tick1 = list(bus.events)
    clock.set(NOW + timedelta(hours=30))
    await (service.poll() if kind == "poll" else service.evaluate())
    tick2 = bus.events[len(tick1) :]
    assert tick2

    prev: dict[str, EventBase] = {}
    for e in tick1:
        mid = market_id_of(e)
        expected = prev[mid].event_id if mid in prev else None
        assert e.causation_id == expected
        prev[mid] = e
    for e in tick2:
        mid = market_id_of(e)
        assert mid in prev, "a tick-2 event for a market never published in tick 1"
        assert e.causation_id == prev[mid].event_id
        prev[mid] = e
