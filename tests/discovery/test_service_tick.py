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

import copy
import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from polymake.contracts.bus import BusClosedError
from polymake.discovery.config import LISTING_END_SLACK, DiscoveryConfig, LeagueConfig
from polymake.discovery.gamma_client import GammaError
from polymake.discovery.gamma_parse import parse_markets_body, parse_page
from polymake.discovery.lifecycle import KICKOFF_CHANGED
from polymake.discovery.mapping import UNPARSEABLE_KICKOFF, extract_observations, map_market
from polymake.discovery.model import DiscoveryState, LeagueRef, MarketObservation, Track
from polymake.discovery.rehydrate import rehydrate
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
    EMPTY_MARKETS,
    NOW,
    AdvancingClock,
    Listings,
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
"""Defaults: moneylines only (book storage D1)."""
MAIN_CFG = DiscoveryConfig(market_types=frozenset({"moneyline", "spreads", "totals"}))
"""Explicit config for tests that need spreads and totals, which the defaults exclude."""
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
    markets_text: str = EMPTY_MARKETS,
    markets_error: GammaError | None = None,
    listings_edit: Callable[[Listings], Listings] | None = None,
    sports_failures: int = 0,
    failing_tags: set[int] | None = None,
) -> tuple[DiscoveryService, ScriptedGammaSource, RecordingBus, FixedClock]:
    sports_text, listings = fixture_listings(cfg)
    if listings_edit is not None:
        listings = listings_edit(listings)
    fixed = clock if isinstance(clock, FixedClock) else FixedClock(NOW)
    the_clock = clock if clock is not None else fixed
    source = ScriptedGammaSource(
        sports_text=sports_text,
        listings=listings,
        markets_text=markets_text,
        markets_error=markets_error,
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
    service, source, bus, _ = _make(cfg=MAIN_CFG)
    await service.poll()
    companion = re.compile(r"\d{4}-\d{2}-\d{2}-.+")
    slugs = [
        e.payload.market.event_slug or "" for e in bus.events if isinstance(e, MarketDiscovered)
    ]
    assert sum(1 for s in slugs if companion.search(s)) > 0
    assert {c.kind for c in source.calls} <= {"sports", "list_events"}


async def test_d1_default_config_discovers_moneylines_and_no_companion_lines() -> None:
    service, _, bus, _ = _make()
    report = await service.poll()
    discovered = [e for e in bus.events if isinstance(e, MarketDiscovered)]
    assert discovered
    assert {e.payload.market.sports_market_type for e in discovered} == {"moneyline"}
    assert report.rejected["market_type_excluded"] > 0  # the spreads and totals
    companion = re.compile(r"\d{4}-\d{2}-\d{2}-more-markets$")
    assert not [e for e in discovered if companion.search(e.payload.market.event_slug or "")]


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
    service, _, bus, _ = _make(cfg=MAIN_CFG)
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


def _by_id_text() -> str:
    return read_fixture("markets_by_id.json")


def _by_id_market(market_id: str) -> dict[str, Any]:
    markets = cast("list[dict[str, Any]]", json.loads(_by_id_text())["markets"])
    return dict(next(m for m in markets if m["id"] == market_id))


def _by_id_obs(market_id: str) -> MarketObservation:
    """The observation of a market of ``markets_by_id.json``, mapped with ``events[0]``."""
    market = _by_id_market(market_id)
    result = map_market(
        market,
        event=market["events"][0],
        league=LeagueRef(code="nba", sport=Sport.NBA, tag_id=NBA_TAG),
        cfg=MAIN_CFG,
    )
    assert isinstance(result, MarketObservation), result
    return result


def _lifecycle_of(bus: RecordingBus, market_id: str) -> list[MarketLifecycleChanged]:
    return [
        e
        for e in bus.events
        if isinstance(e, MarketLifecycleChanged) and e.payload.market_id == market_id
    ]


def test_fid_scripted_source_default_by_id_body_is_a_realistic_envelope() -> None:
    sports_text, listings = fixture_listings(CFG)
    source = ScriptedGammaSource(sports_text=sports_text, listings=listings)
    assert source.markets_text != "[]"
    assert parse_markets_body(source.markets_text).items == ()


async def test_s12_c7_a_missing_tracked_market_closed_with_final_prices_is_resolved() -> None:
    # 7008995 (nba-dal-phx-2026-11-27, a finished game) is not in the open listing; the by-id
    # body (F-ID, spike run 2) returns it closed with outcomePrices ["1","0"] and "resolved".
    obs = _by_id_obs("7008995")
    track = synthetic_track(
        obs.info.market_id, state=S.IN_PLAY, kickoff=obs.info.game_start_at
    ).model_copy(update={"info": obs.info})
    service, source, bus, _ = _make(state=state_of(track), markets_text=_by_id_text())
    report = await service.poll()
    assert len(report.errors) == 0
    assert any("7008995" in c.market_ids for c in source.of_kind("get_markets"))
    resolved = [e for e in _lifecycle_of(bus, "7008995") if e.payload.to_state is S.RESOLVED]
    assert len(resolved) == 1
    payload = resolved[0].payload
    assert payload.resolution_kind is ResolutionKind.NORMAL
    assert payload.winning_outcome == "Mavericks"
    assert payload.winning_token_id == obs.info.outcomes[0].token_id
    assert payload.from_state is S.IN_PLAY


async def test_s12_c7_the_winner_is_read_by_index_for_a_reversed_outcome_order() -> None:
    # 7375146 lists ["Suns","Mavericks"] with prices ["0","1"]: Mavericks won.
    obs = _by_id_obs("7375146")
    track = synthetic_track(
        obs.info.market_id, state=S.IN_PLAY, kickoff=obs.info.game_start_at
    ).model_copy(update={"info": obs.info})
    service, _, bus, _ = _make(cfg=MAIN_CFG, state=state_of(track), markets_text=_by_id_text())
    await service.poll()
    resolved = [e for e in _lifecycle_of(bus, "7375146") if e.payload.to_state is S.RESOLVED]
    assert [e.payload.winning_outcome for e in resolved] == ["Mavericks"]
    assert resolved[0].payload.winning_token_id == obs.info.outcomes[1].token_id


async def test_fid_a_refetched_market_that_is_still_open_gets_an_observation_driven_step() -> None:
    # 7086116 is in the open listing, so use a copy of it under a fresh id that the listing does
    # not have; the by-id body returns it with closed: false. Its kickoff moved against the track,
    # which only an observation can reveal (a clock-only step has no raw and no kickoff change).
    twin_id = "7086116-twin"
    market = _by_id_market("7086116")
    market["id"] = twin_id
    assert market["closed"] is False
    obs = map_market(
        market,
        event=market["events"][0],
        league=LeagueRef(code="nba", sport=Sport.NBA, tag_id=NBA_TAG),
        cfg=CFG,
    )
    assert isinstance(obs, MarketObservation)
    assert obs.info.game_start_at is not None
    old_kickoff = obs.info.game_start_at + timedelta(hours=1)
    track = synthetic_track(twin_id, state=S.WATCHING, kickoff=old_kickoff).model_copy(
        update={"info": obs.info}
    )
    body = json.dumps({"markets": [market]})
    service, source, bus, _ = _make(state=state_of(track), markets_text=body)
    report = await service.poll()
    assert len(report.errors) == 0
    assert any(twin_id in c.market_ids for c in source.of_kind("get_markets"))
    events = _lifecycle_of(bus, twin_id)
    assert [(e.payload.reason, e.payload.to_state) for e in events] == [
        (KICKOFF_CHANGED, S.WATCHING)
    ]
    only = events[0].payload
    assert only.raw is not None
    assert only.previous_game_start_at == old_kickoff
    assert only.new_game_start_at == obs.info.game_start_at
    assert only.resolution_kind is None


async def test_fid_an_id_omitted_from_the_by_id_response_still_gets_a_clock_only_step() -> None:
    ghost = synthetic_track(
        "nba-ghost-1", state=S.WATCHING, kickoff=NOW + timedelta(hours=6), league="nba"
    )
    # EMPTY_MARKETS: the id is unknown to Gamma, which omits it silently (no error).
    service, source, bus, _ = _make(state=state_of(ghost))
    report = await service.poll()
    assert len(report.errors) == 0
    assert any("nba-ghost-1" in c.market_ids for c in source.of_kind("get_markets"))
    events = _lifecycle_of(bus, "nba-ghost-1")
    assert [(e.payload.from_state, e.payload.to_state) for e in events] == [
        (S.WATCHING, S.ENTRY_WINDOW)
    ]
    assert events[0].payload.raw is None


async def test_fid_omitted_and_returned_ids_in_one_batch_are_handled_independently() -> None:
    obs = _by_id_obs("7008995")
    final = synthetic_track("7008995", state=S.IN_PLAY, kickoff=obs.info.game_start_at).model_copy(
        update={"info": obs.info}
    )
    ghost = synthetic_track(
        "nba-ghost-1", state=S.WATCHING, kickoff=NOW + timedelta(hours=6), league="nba"
    )
    service, source, bus, _ = _make(state=state_of(final, ghost), markets_text=_by_id_text())
    report = await service.poll()
    assert len(report.errors) == 0
    batches = [c.market_ids for c in source.of_kind("get_markets")]
    assert len(batches) == 1 and set(batches[0]) >= {"7008995", "nba-ghost-1"}
    assert [e.payload.to_state for e in _lifecycle_of(bus, "7008995")] == [S.RESOLVED]
    assert [e.payload.to_state for e in _lifecycle_of(bus, "nba-ghost-1")] == [S.ENTRY_WINDOW]


# --- F-ID review round: truncation, league scoping, listed-but-rejected, failure paths ----------

NBA_REF = LeagueRef(code="nba", sport=Sport.NBA, tag_id=NBA_TAG)


def _twin(market_id: str, **changes: Any) -> dict[str, Any]:
    """The open market 7086116 under another id (the listing does not have it), with edits."""
    market = _by_id_market("7086116")
    market["id"] = market_id
    market.update(changes)
    return market


def _final(market_id: str) -> dict[str, Any]:
    return _twin(
        market_id,
        closed=True,
        outcomePrices='["1","0"]',
        umaResolutionStatus="resolved",
        acceptingOrders=False,
    )


def _body(*markets: dict[str, Any], next_cursor: str | None = None) -> str:
    data: dict[str, Any] = {"markets": list(markets)}
    if next_cursor is not None:
        data["next_cursor"] = next_cursor
    return json.dumps(data)


def _twin_track(market_id: str, market: dict[str, Any], *, state: LifecycleState, shift: int = 0):
    obs = map_market(market, event=market["events"][0], league=NBA_REF, cfg=CFG)
    assert isinstance(obs, MarketObservation)
    assert obs.info.game_start_at is not None
    return synthetic_track(
        market_id, state=state, kickoff=obs.info.game_start_at + timedelta(hours=shift)
    ).model_copy(update={"info": obs.info})


def _ghost(market_id: str = "nba-ghost-1") -> Track:
    return synthetic_track(market_id, state=S.WATCHING, kickoff=NOW + timedelta(hours=6))


def _clock_only(bus: RecordingBus, market_id: str) -> bool:
    events = _lifecycle_of(bus, market_id)
    return (
        len(events) == 1
        and events[0].payload.raw is None
        and events[0].payload.to_state is S.ENTRY_WINDOW
    )


async def test_fid_a_truncated_by_id_page_is_one_error_and_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The page for 3 asked ids holds 2 markets and a next_cursor: 7008995 (final) and a twin
    # (open, kickoff moved). The third id (the ghost) is not returned.
    paged = cast("dict[str, Any]", json.loads(read_fixture("markets_by_id_paged.json")))
    assert paged["next_cursor"]
    final = copy.deepcopy(paged["markets"][0])
    twin = _twin("7086116-twin")
    body = _body(final, twin, next_cursor=paged["next_cursor"])
    tracks = [
        _twin_track("7008995", final, state=S.IN_PLAY),
        _twin_track("7086116-twin", twin, state=S.WATCHING, shift=1),
        _ghost(),
    ]
    service, source, bus, _ = _make(state=state_of(*tracks), markets_text=body)
    with caplog.at_level(logging.WARNING, logger="polymake.discovery"):
        report = await service.poll()
    assert [len(c.market_ids) for c in source.of_kind("get_markets")] == [3]
    assert len(report.errors) == 1
    assert any(
        r.levelno == logging.WARNING and r.name.startswith("polymake.discovery")
        for r in caplog.records
    )
    assert [e.payload.to_state for e in _lifecycle_of(bus, "7008995")] == [S.RESOLVED]
    twin_events = _lifecycle_of(bus, "7086116-twin")
    assert [e.payload.reason for e in twin_events] == [KICKOFF_CHANGED]
    assert twin_events[0].payload.raw is not None
    assert _clock_only(bus, "nba-ghost-1")


@pytest.mark.parametrize("league", [None, "xyz"], ids=["no-league", "league-not-configured"])
async def test_fid_a_tracked_market_of_an_unconfigured_league_is_not_refetched(
    league: str | None,
) -> None:
    odd = _ghost("odd-1")
    odd = odd.model_copy(update={"info": odd.info.model_copy(update={"league": league})})
    service, source, bus, _ = _make(state=state_of(odd, _ghost()))
    report = await service.poll()
    asked = {i for c in source.of_kind("get_markets") for i in c.market_ids}
    assert asked == {"nba-ghost-1"}
    assert report.warnings["refetch_league_unconfigured"] == 1
    assert _clock_only(bus, "odd-1")
    assert len(report.errors) == 0


async def test_fid_a_market_listed_but_rejected_is_not_refetched() -> None:
    def break_listed(listings: Listings) -> Listings:
        pages = {k: dict(v) for k, v in listings.items()}
        text = pages[NBA_TAG][None]
        data = cast("dict[str, Any]", json.loads(text))
        hits = 0
        for event in data["events"]:
            for market in event["markets"]:
                if market["id"] == "7086116":
                    del market["conditionId"]
                    hits += 1
        assert hits == 1
        pages[NBA_TAG][None] = json.dumps(data)
        return pages

    baseline, _, _, _ = _make()
    base_report = await baseline.poll()
    obs = _by_id_obs("7086116")
    track = synthetic_track("7086116", state=S.WATCHING, kickoff=obs.info.game_start_at).model_copy(
        update={"info": obs.info}
    )
    service, source, _, _ = _make(
        state=state_of(track), markets_text=_by_id_text(), listings_edit=break_listed
    )
    report = await service.poll()
    assert report.rejected["missing_field"] == base_report.rejected["missing_field"] + 1
    asked = {i for c in source.of_kind("get_markets") for i in c.market_ids}
    assert "7086116" not in asked
    assert len(report.errors) == 0


async def test_fid_a_get_markets_gamma_error_is_one_error_per_batch_with_clock_only_steps() -> None:
    service, _, bus, _ = _make(
        state=state_of(_ghost("nba-ghost-1"), _ghost("nba-ghost-2")),
        markets_error=GammaError("scripted by-id failure"),
    )
    report = await service.poll()
    assert len(report.errors) == 1
    assert _clock_only(bus, "nba-ghost-1") and _clock_only(bus, "nba-ghost-2")


async def test_fid_get_markets_errors_are_counted_per_batch() -> None:
    far = NOW + timedelta(days=3)
    tracks = [
        synthetic_track(f"tracked-{i:03d}", state=S.DISCOVERED, kickoff=far) for i in range(150)
    ]
    service, _, _, _ = _make(
        state=state_of(*tracks), markets_error=GammaError("scripted by-id failure")
    )
    report = await service.poll()
    assert len(report.errors) == 2


@pytest.mark.parametrize(
    "body",
    ["[]", '{"error":"bad id","type":"validation"}', "not json", '{"markets": null}'],
)
async def test_fid_an_unparseable_by_id_body_is_one_error_and_clock_only_steps(body: str) -> None:
    service, _, bus, _ = _make(state=state_of(_ghost()), markets_text=body)
    report = await service.poll()
    assert len(report.errors) == 1
    assert _clock_only(bus, "nba-ghost-1")


async def test_fid_an_id_that_was_not_asked_for_is_ignored() -> None:
    # 7008995 is neither tracked nor asked for, so it creates no track and no discovery.
    service, _, bus, _ = _make(state=state_of(_ghost()), markets_text=_by_id_text())
    report = await service.poll()
    assert len(report.errors) == 0
    assert not [e for e in bus.events if market_id_of(e) == "7008995"]
    assert _clock_only(bus, "nba-ghost-1")


async def test_fid_an_id_that_was_not_asked_for_is_ignored_even_if_tracked_as_resolved() -> None:
    done = synthetic_track("7008995", state=S.RESOLVED, kickoff=NOW - timedelta(days=3))
    service, _, bus, _ = _make(state=state_of(done, _ghost()), markets_text=_by_id_text())
    await service.poll()
    assert not [e for e in bus.events if market_id_of(e) == "7008995"]


@pytest.mark.parametrize("final_first", [True, False], ids=["final-first", "open-first"])
async def test_fid_a_duplicate_id_in_the_response_first_one_wins(final_first: bool) -> None:
    final, open_ = _final("dup-1"), _twin("dup-1")
    markets = (final, open_) if final_first else (open_, final)
    track = _twin_track("dup-1", open_, state=S.WATCHING if not final_first else S.IN_PLAY, shift=1)
    service, _, bus, _ = _make(state=state_of(track), markets_text=_body(*markets))
    await service.poll()
    events = _lifecycle_of(bus, "dup-1")
    if final_first:
        assert [e.payload.to_state for e in events] == [S.RESOLVED]
    else:
        assert [e.payload.reason for e in events] == [KICKOFF_CHANGED]
        assert not [e for e in events if e.payload.to_state is S.RESOLVED]


async def test_fid_a_by_id_market_the_mapper_rejects_is_counted_and_clock_only() -> None:
    good = _twin("rej-1")
    track = _twin_track("rej-1", good, state=S.WATCHING)
    track = track.model_copy(update={"game_start_at": NOW + timedelta(hours=6)})
    broken = dict(good)
    del broken["conditionId"]
    base, _, _, _ = _make(state=state_of(track))
    base_report = await base.poll()
    service, _, bus, _ = _make(state=state_of(track), markets_text=_body(broken))
    report = await service.poll()
    assert report.rejected["missing_field"] == base_report.rejected["missing_field"] + 1
    assert len(report.errors) == 0
    assert _clock_only(bus, "rej-1")


async def test_fid_an_unparseable_kickoff_of_a_refetched_market_is_counted() -> None:
    bad = _twin("kick-1", gameStartTime="tomorrow evening")
    track = _twin_track("kick-1", _twin("kick-1"), state=S.WATCHING)
    base, _, _, _ = _make(state=state_of(track))
    base_report = await base.poll()
    service, _, _, _ = _make(state=state_of(track), markets_text=_body(bad))
    report = await service.poll()
    assert report.warnings[UNPARSEABLE_KICKOFF] == base_report.warnings[UNPARSEABLE_KICKOFF] + 1


async def test_fid_markets_seen_excludes_refetched_markets() -> None:
    base, _, _, _ = _make()
    base_report = await base.poll()
    final = _final("seen-1")
    track = _twin_track("seen-1", final, state=S.IN_PLAY)
    service, _, bus, _ = _make(state=state_of(track), markets_text=_body(final))
    report = await service.poll()
    assert [e.payload.to_state for e in _lifecycle_of(bus, "seen-1")] == [S.RESOLVED]
    assert report.markets_seen == base_report.markets_seen


# --- OD18: staleness timeout (poll only) ------------------------------------------------------
# Interface: ``lifecycle.STALE_UNOBSERVED``; ``DiscoveryConfig.stale_after`` (24h); the service
# tells ``step`` a market is unobservable (``step(..., unobservable=True)``) when it was missing
# from the listing and its re-fetch omitted it, rejected it or skipped it (league unconfigured).

STALE = timedelta(hours=24)
KICK = NOW
STALE_UNOBSERVED = "stale_unobserved"  # literal on purpose: a missing constant fails one test


def _stale_track(
    market_id: str = "nba-stale-1",
    *,
    state: LifecycleState = S.IN_PLAY,
    kickoff: datetime | None = KICK,
) -> Track:
    return synthetic_track(market_id, state=state, kickoff=kickoff)


def _resolved_events(bus: RecordingBus, market_id: str) -> list[MarketLifecycleChanged]:
    return [e for e in _lifecycle_of(bus, market_id) if e.payload.to_state is S.RESOLVED]


def _assert_stale_resolved(bus: RecordingBus, market_id: str) -> None:
    resolved = _resolved_events(bus, market_id)
    assert len(resolved) == 1
    p = resolved[0].payload
    assert p.from_state is S.IN_PLAY
    assert p.resolution_kind is ResolutionKind.UNKNOWN
    assert p.reason == STALE_UNOBSERVED
    assert p.accepting_orders is False
    assert p.winning_token_id is None and p.winning_outcome is None
    assert p.raw is None


async def test_od18_an_in_play_track_omitted_by_the_refetch_is_stale_resolved_at_24h() -> None:
    service, _, bus, clock = _make(state=state_of(_stale_track()))
    clock.set(KICK + STALE)
    report = await service.poll()
    assert len(report.errors) == 0
    _assert_stale_resolved(bus, "nba-stale-1")


async def test_od18_one_minute_before_24h_there_is_no_resolution() -> None:
    service, _, bus, clock = _make(state=state_of(_stale_track()))
    clock.set(KICK + STALE - timedelta(minutes=1))
    await service.poll()
    assert _resolved_events(bus, "nba-stale-1") == []
    assert all(e.payload.raw is None for e in _lifecycle_of(bus, "nba-stale-1"))


async def test_od18_a_mapper_rejected_refetch_past_24h_is_stale_resolved() -> None:
    good = _twin("rej-stale-1")
    track = _twin_track("rej-stale-1", good, state=S.IN_PLAY)
    broken = dict(good)
    del broken["conditionId"]
    service, _, bus, clock = _make(state=state_of(track), markets_text=_body(broken))
    clock.set(cast("Any", track.game_start_at) + STALE)
    report = await service.poll()
    assert report.rejected["missing_field"] >= 1
    _assert_stale_resolved(bus, "rej-stale-1")


@pytest.mark.parametrize("league", [None, "xyz"], ids=["no-league", "league-not-configured"])
async def test_od18_an_unconfigured_league_market_past_24h_is_stale_resolved(
    league: str | None,
) -> None:
    odd = _stale_track("odd-stale-1")
    odd = odd.model_copy(update={"info": odd.info.model_copy(update={"league": league})})
    service, source, bus, clock = _make(state=state_of(odd))
    clock.set(KICK + STALE)
    await service.poll()
    assert "odd-stale-1" not in {i for c in source.of_kind("get_markets") for i in c.market_ids}
    _assert_stale_resolved(bus, "odd-stale-1")


@pytest.mark.parametrize(
    "kind", ["gamma-error", "unparseable-list", "unparseable-error-body", "truncated"]
)
async def test_od18_a_failed_unparseable_or_truncated_refetch_never_stale_resolves(
    kind: str,
) -> None:
    kwargs: dict[str, Any] = {}
    if kind == "gamma-error":
        kwargs["markets_error"] = GammaError("scripted by-id failure")
    elif kind == "unparseable-list":
        kwargs["markets_text"] = "[]"
    elif kind == "unparseable-error-body":
        kwargs["markets_text"] = '{"error":"bad","type":"validation"}'
    else:
        kwargs["markets_text"] = _body(next_cursor="more")
    service, _, bus, clock = _make(state=state_of(_stale_track()), **kwargs)
    clock.set(KICK + 5 * STALE)
    report = await service.poll()
    assert len(report.errors) == 1
    assert _resolved_events(bus, "nba-stale-1") == []


async def test_od18_a_market_present_in_the_refetch_past_24h_is_never_stale_resolved() -> None:
    open_ = _twin("present-1")
    track = _twin_track("present-1", open_, state=S.IN_PLAY)
    service, _, bus, clock = _make(state=state_of(track), markets_text=_body(open_))
    clock.set(cast("Any", track.game_start_at) + 5 * STALE)
    await service.poll()
    assert _resolved_events(bus, "present-1") == []


async def test_od18_a_market_present_in_the_listing_past_24h_is_never_stale_resolved() -> None:
    obs = _by_id_obs("7086116")  # 7086116 is in the open NBA listing
    track = synthetic_track("7086116", state=S.IN_PLAY, kickoff=obs.info.game_start_at).model_copy(
        update={"info": obs.info}
    )
    service, source, bus, clock = _make(state=state_of(track))
    assert obs.info.game_start_at is not None
    clock.set(obs.info.game_start_at + 5 * STALE)
    await service.poll()
    assert _resolved_events(bus, "7086116") == []
    assert "7086116" not in {i for c in source.of_kind("get_markets") for i in c.market_ids}


async def test_od18_a_track_without_a_kickoff_is_never_stale_resolved() -> None:
    service, _, bus, clock = _make(state=state_of(_stale_track(kickoff=None)))
    clock.set(KICK + 30 * STALE)
    await service.poll()
    assert _resolved_events(bus, "nba-stale-1") == []


@pytest.mark.parametrize("state", [S.WATCHING, S.ENTRY_WINDOW])
async def test_od18_a_track_that_is_not_in_play_is_never_stale_resolved(state: S) -> None:
    service, _, bus, clock = _make(state=state_of(_stale_track(state=state)))
    clock.set(KICK + STALE)
    await service.poll()
    assert _resolved_events(bus, "nba-stale-1") == []


async def test_od18_evaluate_never_stale_resolves() -> None:
    service, source, bus, clock = _make(state=state_of(_stale_track()))
    clock.set(KICK + 2 * STALE)
    await service.evaluate()
    assert _resolved_events(bus, "nba-stale-1") == []
    assert source.calls == []


async def test_od18_after_a_stale_resolution_a_restart_and_a_later_poll_publish_nothing() -> None:
    def drop_listed(listings: Listings) -> Listings:
        pages = {k: dict(v) for k, v in listings.items()}
        data = cast("dict[str, Any]", json.loads(pages[NBA_TAG][None]))
        for event in data["events"]:
            event["markets"] = [m for m in event["markets"] if m["id"] != "7086116"]
        pages[NBA_TAG][None] = json.dumps(data)
        return pages

    kickoff = datetime(2026, 12, 1, tzinfo=UTC)  # gameStartTime of 7086116
    first, _, bus1, _ = _make()
    await first.poll()
    assert [
        e
        for e in bus1.events
        if isinstance(e, MarketDiscovered) and e.payload.market.market_id == "7086116"
    ]
    state1 = rehydrate(bus1.events)

    bus2 = RecordingBus()
    second, _, _, clock2 = _make(state=state1, bus=bus2, listings_edit=drop_listed)
    clock2.set(kickoff + timedelta(hours=1))
    await second.poll()  # clock-only: now in play
    clock2.set(kickoff + STALE)
    await second.poll()
    _assert_stale_resolved(bus2, "7086116")

    state2 = rehydrate([*bus1.events, *bus2.events])
    bus3 = RecordingBus()
    third, source3, _, clock3 = _make(state=state2, bus=bus3, listings_edit=drop_listed)
    clock3.set(kickoff + 2 * STALE)
    await third.poll()
    assert [e for e in bus3.events if market_id_of(e) == "7086116"] == []
    assert "7086116" not in {i for c in source3.of_kind("get_markets") for i in c.market_ids}


# --- OD18b and OD18c ----------------------------------------------------------------------------

NARROWED = DiscoveryConfig(market_types=frozenset({"moneyline", "totals"}))  # no spreads
LISTED_SPREADS_ID = "7429582"  # nba-lal-mem-2026-11-29, in events_nba_p1.json, kickoff 21:00Z


def _listed_spreads_track() -> Track:
    event, market = next(
        (e, m)
        for e in cast(
            "list[dict[str, Any]]", json.loads(read_fixture("events_nba_p1.json"))["events"]
        )
        for m in e["markets"]
        if m["id"] == LISTED_SPREADS_ID
    )
    obs = map_market(market, event=event, league=NBA_REF, cfg=MAIN_CFG)
    assert isinstance(obs, MarketObservation)
    return synthetic_track(
        LISTED_SPREADS_ID, state=S.IN_PLAY, kickoff=obs.info.game_start_at
    ).model_copy(update={"info": obs.info})


async def test_od18b_a_listed_market_rejected_as_type_excluded_is_stale_resolved_at_24h() -> None:
    track = _listed_spreads_track()
    assert track.game_start_at is not None
    service, source, bus, clock = _make(cfg=NARROWED, state=state_of(track))
    clock.set(track.game_start_at + STALE - timedelta(microseconds=1))
    report = await service.poll()
    assert report.rejected["market_type_excluded"] >= 1
    assert _resolved_events(bus, LISTED_SPREADS_ID) == []  # one microsecond early
    clock.set(track.game_start_at + STALE)
    await service.poll()
    _assert_stale_resolved(bus, LISTED_SPREADS_ID)
    assert LISTED_SPREADS_ID not in {i for c in source.of_kind("get_markets") for i in c.market_ids}


async def test_od18b_only_market_type_excluded_counts_a_missing_field_rejection_does_not() -> None:
    def break_listed(listings: Listings) -> Listings:
        pages = {k: dict(v) for k, v in listings.items()}
        data = cast("dict[str, Any]", json.loads(pages[NBA_TAG][None]))
        for event in data["events"]:
            for market in event["markets"]:
                if market["id"] == "7086116":
                    del market["conditionId"]
        pages[NBA_TAG][None] = json.dumps(data)
        return pages

    obs = _by_id_obs("7086116")
    track = synthetic_track("7086116", state=S.IN_PLAY, kickoff=obs.info.game_start_at).model_copy(
        update={"info": obs.info}
    )
    assert obs.info.game_start_at is not None
    service, _, bus, clock = _make(state=state_of(track), listings_edit=break_listed)
    clock.set(obs.info.game_start_at + 5 * STALE)
    report = await service.poll()
    assert report.rejected["missing_field"] >= 1
    assert _resolved_events(bus, "7086116") == []


async def test_od18c_a_closed_pending_market_omitted_by_the_refetch_is_not_stale_resolved() -> None:
    closed_at = KICK + timedelta(hours=1)
    pending = _stale_track().model_copy(
        update={"closed_since": closed_at, "accepting_orders": False}
    )
    service, _, bus, clock = _make(state=state_of(pending))
    clock.set(KICK + STALE + timedelta(minutes=30))  # past kickoff + 24h, before closed + 24h
    await service.poll()
    assert _resolved_events(bus, "nba-stale-1") == []
    clock.set(closed_at + timedelta(hours=24))  # default resolution_timeout is 24h
    await service.poll()
    resolved = _resolved_events(bus, "nba-stale-1")
    assert len(resolved) == 1
    assert resolved[0].payload.reason == "resolution_timeout"
    assert resolved[0].payload.resolution_kind is ResolutionKind.UNKNOWN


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
        assert call.end_date_max == call.at + CFG.horizon + LISTING_END_SLACK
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
        assert call.end_date_max == first_now + CFG.horizon + LISTING_END_SLACK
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


# --- TR15: a by-id page is truncated only if it has a cursor AND an asked id is missing ---------


def _tr15_tracks() -> tuple[Track, Track, dict[str, Any]]:
    """An in-play track whose market the page returns, and an in-play track the page omits."""
    present = _twin("tr15-present")
    return (
        _twin_track("tr15-present", present, state=S.IN_PLAY),
        _stale_track("nba-stale-1"),
        present,
    )


async def test_tr15_c1_a_full_one_id_page_with_a_cursor_is_not_truncated(
    caplog: pytest.LogCaptureFixture,
) -> None:
    track, _, present = _tr15_tracks()
    service, source, bus, clock = _make(
        state=state_of(track), markets_text=_body(present, next_cursor="more")
    )
    clock.set(cast("Any", track.game_start_at) + 5 * STALE)
    with caplog.at_level(logging.WARNING, logger="polymake.discovery"):
        report = await service.poll()
    assert [len(c.market_ids) for c in source.of_kind("get_markets")] == [1]
    assert len(report.errors) == 0
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert _resolved_events(bus, "tr15-present") == []  # observed, so not unobservable


async def test_tr15_c2_a_cursor_with_an_asked_id_missing_is_one_truncated_error() -> None:
    track, stale, present = _tr15_tracks()
    service, source, bus, clock = _make(
        state=state_of(track, stale), markets_text=_body(present, next_cursor="more")
    )
    clock.set(KICK + 5 * STALE)
    report = await service.poll()
    assert [len(c.market_ids) for c in source.of_kind("get_markets")] == [2]
    assert len(report.errors) == 1
    assert "truncated" in str(report.errors[0])
    assert _resolved_events(bus, "nba-stale-1") == []  # not marked unobservable
    assert _resolved_events(bus, "tr15-present") == []


async def test_tr15_c3_no_cursor_with_an_asked_id_missing_is_unobservable() -> None:
    track, stale, present = _tr15_tracks()
    service, _, bus, clock = _make(state=state_of(track, stale), markets_text=_body(present))
    clock.set(KICK + 5 * STALE)
    report = await service.poll()
    assert len(report.errors) == 0
    _assert_stale_resolved(bus, "nba-stale-1")
    assert _resolved_events(bus, "tr15-present") == []
