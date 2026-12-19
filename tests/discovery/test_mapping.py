"""S5: Gamma market mapper (plan docs/plans/phase1-discovery.md, step S5).

Pure functions over the curated fixtures in ``tests/fixtures/gamma/`` (see its README for the
source and the settled facts F-K, F-GID, F-COMP, F-OUT, F-LIQ, F-TYPE). No network. Each test
is named after its acceptance criterion (``test_s5_cN_...``).

Interface under test (``polymake.discovery.mapping``):

- ``map_market(market, *, event, league, cfg) -> MarketObservation | Rejected``
  with ``market`` and ``event`` plain dicts, ``league: LeagueRef``, ``cfg: DiscoveryConfig``
  (all keyword-only except ``market``)
- ``extract_observations(event_items, *, league, cfg) -> ExtractResult`` with
  ``ExtractResult.observations`` (a sequence of ``MarketObservation``),
  ``ExtractResult.rejected: Counter[str]`` (keyed by ``Rejected.reason``) and
  ``ExtractResult.warnings: Counter[str]`` (e.g. ``"unparseable_kickoff"``)

Check order the tests assume for one market: not a game market, then type excluded, then
missing field (``conditionId``, ``clobTokenIds`` absent or empty), then token/outcome mismatch.

No test here depends on a run-2 fact (F-V2, F-AO, F-ID, F-50, F-PP): every behaviour under
test is settled. Criterion 1 reads ``version`` verbatim, which does not need F-V2.
"""

from __future__ import annotations

import copy
import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.mapping import extract_observations, map_by_id_market, map_market
from polymake.discovery.model import LeagueRef, MarketObservation, Rejected
from polymake.events.market import OutcomeToken
from polymake.events.primitives import Sport

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "gamma"
CFG = DiscoveryConfig()
"""Defaults: moneylines only (book storage D1, RA5)."""
MAIN_TYPES = {"moneyline", "spreads", "totals"}
MAIN_CFG = DiscoveryConfig(market_types=frozenset(MAIN_TYPES))
"""Explicit config for tests of spreads and totals, which the defaults exclude."""

NFL = LeagueRef(code="nfl", sport=Sport.NFL, tag_id=450)
NBA = LeagueRef(code="nba", sport=Sport.NBA, tag_id=745)
EPL = LeagueRef(code="epl", sport=Sport.SOCCER, tag_id=306)
LEAGUE_OF_FILE: dict[str, LeagueRef] = {
    "nba": NBA,
    "nfl": NFL,
    "epl": EPL,
    "lal": LeagueRef(code="lal", sport=Sport.SOCCER, tag_id=780),
    "bun": LeagueRef(code="bun", sport=Sport.SOCCER, tag_id=1494),
    "sea": LeagueRef(code="sea", sport=Sport.SOCCER, tag_id=100618),
    "fl1": LeagueRef(code="fl1", sport=Sport.SOCCER, tag_id=102070),
    "ucl": LeagueRef(code="ucl", sport=Sport.SOCCER, tag_id=1234),
}
LISTING_FILES = sorted(p.name for p in FIXTURES.glob("events_*_p*.json"))

Json = dict[str, Any]


def _events(name: str) -> list[Json]:
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return cast("list[Json]", data["events"])


def _markets(event: Json) -> list[Json]:
    return cast("list[Json]", event["markets"])


def _league_of(name: str) -> LeagueRef:
    return LEAGUE_OF_FILE[name.split("_")[1]]


def _find(events: list[Json], market_type: str, *, slug: str | None = None) -> tuple[Json, Json]:
    """First (event, market) in the listing with that `sportsMarketType`."""
    for event in events:
        if slug is not None and event["slug"] != slug:
            continue
        for market in _markets(event):
            if market.get("sportsMarketType") == market_type:
                return event, market
    raise AssertionError(f"no {market_type} market in fixture")


def _mapped(
    market: Json, event: Json, league: LeagueRef = NFL, cfg: DiscoveryConfig = CFG
) -> MarketObservation:
    result = map_market(market, event=event, league=league, cfg=cfg)
    assert isinstance(result, MarketObservation), result
    return result


def _rejected(market: Json, event: Json, league: LeagueRef = NFL) -> Rejected:
    result = map_market(market, event=event, league=league, cfg=CFG)
    assert isinstance(result, Rejected), result
    return result


def _nfl_moneyline() -> tuple[Json, Json]:
    return _find(_events("events_nfl_p1.json"), "moneyline")


def _strptime_kickoff(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S+00").replace(tzinfo=UTC)


# --- criterion 1: field-by-field mapping against the raw fixture dict ---------------------------


def test_s5_c1_nfl_moneyline_info_matches_the_raw_fixture_field_by_field() -> None:
    event, market = _nfl_moneyline()
    info = _mapped(market, event).info

    tokens = json.loads(market["clobTokenIds"])
    names = json.loads(market["outcomes"])
    assert info.market_id == market["id"] == "6902902"
    assert info.condition_id == market["conditionId"]
    assert info.slug == market["slug"]
    assert info.question == market["question"]
    assert info.event_slug == event["slug"]
    assert info.sport is Sport.NFL
    assert info.league == "nfl"
    assert info.outcomes == tuple(
        OutcomeToken(token_id=t, outcome=n) for n, t in zip(names, tokens, strict=True)
    )
    assert info.game_start_at == _strptime_kickoff(market["gameStartTime"])
    assert info.game_start_at == datetime(2026, 11, 29, 18, 0, tzinfo=UTC)
    assert info.liquidity == Decimal(market["liquidity"]) == Decimal("515093.572")
    assert info.accepting_orders is market["acceptingOrders"]
    assert info.game_id == str(event["gameId"]) == "19623"
    assert info.sports_market_type == market["sportsMarketType"] == "moneyline"
    assert info.protocol_version == market["version"] == "v1"


def test_s5_c1_nfl_moneyline_outcomes_are_the_two_team_names_in_fixture_order() -> None:
    event, market = _nfl_moneyline()
    info = _mapped(market, event).info
    assert [o.outcome for o in info.outcomes] == ["Saints", "Bengals"]
    assert info.outcomes[0].token_id != info.outcomes[1].token_id


def test_s5_c1_token_ids_stay_exact_strings() -> None:
    event, market = _nfl_moneyline()
    tokens = [o.token_id for o in _mapped(market, event).info.outcomes]
    assert tokens == json.loads(market["clobTokenIds"])
    assert all(isinstance(t, str) and len(t) > 70 for t in tokens)


def test_s5_c1_game_id_comes_from_the_event_as_a_decimal_string() -> None:
    event, market = _nfl_moneyline()
    assert isinstance(event["gameId"], int)  # F-GID: a JSON integer on the event
    assert market.get("gameId") is None  # market-level gameId is null
    assert _mapped(market, event).info.game_id == "19623"


def test_s5_c1_game_id_is_none_when_the_event_has_none() -> None:
    event, market = _nfl_moneyline()
    without_key = {k: v for k, v in event.items() if k != "gameId"}
    with_null = {**event, "gameId": None}
    assert _mapped(market, without_key).info.game_id is None
    assert _mapped(market, with_null).info.game_id is None


def test_s5_c1_market_level_game_id_is_not_used() -> None:
    event, market = _nfl_moneyline()
    other = {**copy.deepcopy(market), "gameId": "999"}
    assert _mapped(other, event).info.game_id == "19623"


def test_s5_c1_nba_moneyline_uses_nba_sport_and_league() -> None:
    event, market = _find(_events("events_nba_p1.json"), "moneyline", slug="nba-lal-mem-2026-11-29")
    info = _mapped(market, event, NBA).info
    assert info.sport is Sport.NBA
    assert info.league == "nba"
    assert [o.outcome for o in info.outcomes] == ["Lakers", "Grizzlies"]
    assert info.game_id == str(event["gameId"]) == "20024179"


def test_s5_c1_sport_and_league_come_from_the_listing_not_the_market() -> None:
    event, market = _nfl_moneyline()
    info = _mapped(market, event, EPL).info
    assert info.sport is Sport.SOCCER
    assert info.league == "epl"


def test_s5_c1_protocol_version_is_copied_verbatim() -> None:
    event, market = _nfl_moneyline()
    market_v2 = {**copy.deepcopy(market), "version": "v2"}
    assert _mapped(market_v2, event).info.protocol_version == "v2"


def test_s5_c1_liquidity_null_gives_none() -> None:
    event, market = _nfl_moneyline()
    nulled = {**copy.deepcopy(market), "liquidity": None}
    assert nulled["liquidity"] is None
    assert _mapped(nulled, event).info.liquidity is None


def test_s5_c1_liquidity_missing_gives_none() -> None:
    event, market = _nfl_moneyline()
    without = {k: v for k, v in copy.deepcopy(market).items() if k != "liquidity"}
    assert _mapped(without, event).info.liquidity is None


def test_s5_c1_liquidity_is_read_from_the_string_not_the_float_companion() -> None:
    # F-LIQ: `liquidity` is a string, `liquidityNum` a float. Only the string is exact.
    event, market = _nfl_moneyline()
    tweaked = {**copy.deepcopy(market), "liquidity": "0.1", "liquidityNum": 0.30000000000000004}
    liquidity = _mapped(tweaked, event).info.liquidity
    assert liquidity == Decimal("0.1")
    assert isinstance(liquidity, Decimal)


def test_s5_c1_accepting_orders_false_and_missing() -> None:
    event, market = _nfl_moneyline()
    off = {**copy.deepcopy(market), "acceptingOrders": False}
    assert _mapped(off, event).info.accepting_orders is False
    missing = {k: v for k, v in copy.deepcopy(market).items() if k != "acceptingOrders"}
    assert _mapped(missing, event).info.accepting_orders is None


def test_s5_c1_missing_kickoff_is_none_and_not_flagged_unparseable() -> None:
    event, market = _nfl_moneyline()
    for variant in (
        {k: v for k, v in copy.deepcopy(market).items() if k != "gameStartTime"},
        {**copy.deepcopy(market), "gameStartTime": None},
    ):
        obs = _mapped(variant, event)
        assert obs.info.game_start_at is None
        assert obs.kickoff_unparseable is False


def test_s5_c1_missing_slug_gives_none() -> None:
    event, market = _nfl_moneyline()
    without = {k: v for k, v in copy.deepcopy(market).items() if k != "slug"}
    assert _mapped(without, event).info.slug is None


# --- criterion 2: soccer moneyline is three Yes/No markets --------------------------------------


def _soccer_moneyline_groups(name: str) -> dict[str, list[MarketObservation]]:
    result = extract_observations(_events(name), league=_league_of(name), cfg=CFG)
    groups: dict[str, list[MarketObservation]] = {}
    for obs in result.observations:
        if obs.info.sports_market_type == "moneyline":
            assert obs.info.game_id is not None
            groups.setdefault(obs.info.game_id, []).append(obs)
    return groups


def test_s5_c2_epl_game_has_exactly_three_yes_no_moneyline_observations() -> None:
    groups = _soccer_moneyline_groups("events_epl_p1.json")
    game = groups["90114196"]  # Coventry vs Ipswich
    assert len(game) == 3
    assert len({o.info.market_id for o in game}) == 3
    for obs in game:
        assert tuple(o.outcome for o in obs.info.outcomes) == ("Yes", "No")
        assert len({o.token_id for o in obs.info.outcomes}) == 2


@pytest.mark.parametrize("name", ["events_epl_p1.json", "events_epl_p2.json", "events_lal_p1.json"])
def test_s5_c2_every_soccer_game_in_the_listing_has_exactly_three_moneylines(name: str) -> None:
    groups = _soccer_moneyline_groups(name)
    assert groups
    assert {gid: len(obs) for gid, obs in groups.items()} == dict.fromkeys(groups, 3)


def test_s5_c2_the_three_moneylines_have_distinct_tokens_across_markets() -> None:
    game = _soccer_moneyline_groups("events_epl_p1.json")["90114196"]
    tokens = [o.token_id for obs in game for o in obs.info.outcomes]
    assert len(tokens) == 6
    assert len(set(tokens)) == 6


# --- criterion 3: null-typed markets ------------------------------------------------------------


def _null_typed() -> tuple[Json, Json]:
    events = _events("events_nfl_p1.json")
    event = next(e for e in events if e["slug"].startswith("fantasy-football-"))
    return event, _markets(event)[0]


def test_s5_c3_null_typed_market_is_rejected_as_not_game_market() -> None:
    event, market = _null_typed()
    assert event["slug"] == "fantasy-football-2026-27-week-12-te-points-leader-ppr"
    assert market.get("sportsMarketType") is None
    rejected = _rejected(market, event)
    assert rejected.reason == "not_game_market"
    assert rejected.market_id == market["id"]


def test_s5_c3_null_type_key_present_and_null_is_also_not_game_market() -> None:
    event, market = _null_typed()
    explicit = {**copy.deepcopy(market), "sportsMarketType": None}
    assert _rejected(explicit, event).reason == "not_game_market"


@pytest.mark.parametrize("value", ["", 5, ["moneyline"]], ids=["empty", "int", "list"])
def test_s5_c3_type_that_is_not_a_non_empty_string_is_not_game_market(value: object) -> None:
    event, market = _nfl_moneyline()
    variant = {**copy.deepcopy(market), "sportsMarketType": value}
    assert _rejected(variant, event).reason == "not_game_market"


def test_s5_c3_null_typed_markets_only_appear_in_events_without_a_game_id() -> None:
    seen = 0
    for name in LISTING_FILES:
        for event in _events(name):
            for market in _markets(event):
                if not market.get("sportsMarketType"):
                    seen += 1
                    assert event.get("gameId") is None, (name, event["slug"])
    assert seen >= 3


def test_s5_c3_extract_counts_the_null_typed_markets_as_not_game_market() -> None:
    events = _events("events_nfl_p1.json")
    expected = sum(1 for e in events for m in _markets(e) if not m.get("sportsMarketType"))
    result = extract_observations(events, league=NFL, cfg=CFG)
    assert expected == 3
    assert result.rejected["not_game_market"] == expected


def test_s5_c3_null_type_with_otherwise_valid_fields_is_still_rejected() -> None:
    # Type is checked first, so even an out-of-config check cannot let a null-typed market in.
    event, market = _nfl_moneyline()
    variant = {k: v for k, v in copy.deepcopy(market).items() if k != "sportsMarketType"}
    wide = DiscoveryConfig(market_types=frozenset({"moneyline", "spreads", "totals", "x"}))
    result = map_market(variant, event=event, league=NFL, cfg=wide)
    assert isinstance(result, Rejected)
    assert result.reason == "not_game_market"


# --- criterion 4: types outside the configured main lines ---------------------------------------


def test_s5_c4_first_half_spreads_is_excluded_by_default() -> None:
    event, market = _find(_events("events_nfl_p1.json"), "first_half_spreads")
    rejected = _rejected(market, event)
    assert rejected.reason == "market_type_excluded"
    assert rejected.market_id == market["id"]


def test_extract_seen_ids_lists_mapped_and_rejected_markets_once() -> None:
    """TR14: the service reads listed ids from here instead of re-walking the listing."""
    event, market = _nfl_moneyline()
    _, excluded = _find(_events("events_nfl_p1.json"), "first_half_spreads")
    items = [{**event, "markets": [market, excluded, market]}, {"markets": "not a list"}]
    result = extract_observations(items, league=NFL, cfg=CFG)
    assert len(result.observations) == 1
    assert result.seen_ids == frozenset({market["id"], excluded["id"]})


def test_s5_c4_player_prop_is_excluded_by_default() -> None:
    event, market = _find(_events("events_nfl_p1.json"), "passing_touchdowns")
    assert _rejected(market, event).reason == "market_type_excluded"


def test_s5_c4_first_touchdown_scorer_is_excluded_by_default() -> None:
    event, market = _find(_events("events_nfl_p1.json"), "first_touchdowns")
    assert _rejected(market, event).reason == "market_type_excluded"


def test_s5_c4_soccer_props_are_excluded_by_default() -> None:
    events = _events("events_epl_p1.json")
    for market_type in ("soccer_exact_score", "soccer_halftime_result", "total_corners"):
        event, market = _find(events, market_type)
        assert _rejected(market, event, EPL).reason == "market_type_excluded"


def test_s5_c4_market_types_config_is_honoured() -> None:
    event, market = _find(_events("events_nfl_p1.json"), "first_half_spreads")
    cfg = DiscoveryConfig(market_types=frozenset({"first_half_spreads"}))
    result = map_market(market, event=event, league=NFL, cfg=cfg)
    assert isinstance(result, MarketObservation)
    assert result.info.sports_market_type == "first_half_spreads"
    moneyline_event, moneyline = _nfl_moneyline()
    excluded = map_market(moneyline, event=moneyline_event, league=NFL, cfg=cfg)
    assert isinstance(excluded, Rejected)
    assert excluded.reason == "market_type_excluded"


def test_s5_c4_type_match_is_exact_not_a_prefix() -> None:
    event, market = _nfl_moneyline()
    near = {**copy.deepcopy(market), "sportsMarketType": "moneyline_extra"}
    assert _rejected(near, event).reason == "market_type_excluded"
    upper = {**copy.deepcopy(market), "sportsMarketType": "Moneyline"}
    assert _rejected(upper, event).reason == "market_type_excluded"


def test_s5_c4_extract_rejects_every_non_main_type_in_the_nfl_page() -> None:
    events = _events("events_nfl_p1.json")
    typed = [m for e in events for m in _markets(e) if m.get("sportsMarketType")]
    excluded = [m for m in typed if m["sportsMarketType"] not in MAIN_TYPES]
    result = extract_observations(events, league=NFL, cfg=MAIN_CFG)
    assert excluded
    assert result.rejected["market_type_excluded"] == len(excluded)
    assert all(o.info.sports_market_type in MAIN_TYPES for o in result.observations)


# --- criterion 5: companion spreads and totals are accepted -------------------------------------


def _epl_page() -> list[Json]:
    return _events("events_epl_p1.json")


def test_s5_c5_companion_spreads_and_totals_are_accepted_with_the_main_game_id() -> None:
    events = _epl_page()
    main_slug = "epl-cov-ips-2026-12-01"
    companion_slug = "epl-cov-ips-2026-12-01-more-markets"
    result = extract_observations(events, league=EPL, cfg=MAIN_CFG)

    main_game_ids = {o.info.game_id for o in result.observations if o.info.event_slug == main_slug}
    assert main_game_ids == {"90114196"}

    companion = [o for o in result.observations if o.info.event_slug == companion_slug]
    assert {o.info.sports_market_type for o in companion} == {"spreads", "totals"}
    assert len(companion) == 4  # 2 spreads + 2 totals in the fixture
    for obs in companion:
        assert obs.info.game_id == "90114196"
        assert obs.info.event_slug == companion_slug


def test_s5_c5_companion_market_is_accepted_by_map_market_alone() -> None:
    events = _epl_page()
    event, market = _find(events, "spreads", slug="epl-cov-ips-2026-12-01-more-markets")
    obs = _mapped(market, event, EPL, MAIN_CFG)
    assert obs.info.event_slug == "epl-cov-ips-2026-12-01-more-markets"
    assert obs.info.game_id == str(event["gameId"]) == "90114196"
    assert obs.info.market_id == market["id"]


def test_s5_c5_lal_companion_main_lines_share_the_main_events_game_id() -> None:
    events = _events("events_lal_p1.json")
    result = extract_observations(events, league=LEAGUE_OF_FILE["lal"], cfg=MAIN_CFG)
    main = [o for o in result.observations if o.info.event_slug == "lal-rso-sev-2026-11-29"]
    companion = [
        o for o in result.observations if o.info.event_slug == "lal-rso-sev-2026-11-29-more-markets"
    ]
    assert main
    assert companion
    assert {o.info.game_id for o in main} == {o.info.game_id for o in companion} == {"90117255"}


def test_s5_c5_companion_events_are_mapped_like_main_events() -> None:
    events = _epl_page()
    event, market = _find(events, "totals", slug="epl-cov-ips-2026-12-01-more-markets")
    as_main = {**event, "slug": "epl-cov-ips-2026-12-01"}
    assert _mapped(market, event, EPL, MAIN_CFG).info.model_copy(
        update={"event_slug": None}
    ) == _mapped(market, as_main, EPL, MAIN_CFG).info.model_copy(update={"event_slug": None})


# --- criterion 6: token and field problems -----------------------------------------------------


def test_s5_c6_one_token_removed_is_outcome_token_mismatch() -> None:
    event, market = _nfl_moneyline()
    broken = copy.deepcopy(market)
    broken["clobTokenIds"] = json.dumps(json.loads(market["clobTokenIds"])[:1])
    rejected = _rejected(broken, event)
    assert rejected.reason == "outcome_token_mismatch"
    assert rejected.market_id == market["id"]


def test_s5_c6_an_extra_token_is_also_outcome_token_mismatch() -> None:
    event, market = _nfl_moneyline()
    broken = copy.deepcopy(market)
    broken["clobTokenIds"] = json.dumps([*json.loads(market["clobTokenIds"]), "12345"])
    assert _rejected(broken, event).reason == "outcome_token_mismatch"


def test_s5_c6_conditionid_removed_is_missing_field() -> None:
    event, market = _nfl_moneyline()
    broken = {k: v for k, v in copy.deepcopy(market).items() if k != "conditionId"}
    rejected = _rejected(broken, event)
    assert rejected.reason == "missing_field"
    assert rejected.market_id == market["id"]


def test_s5_c6_empty_clob_token_ids_is_missing_field() -> None:
    event, market = _nfl_moneyline()
    broken = {**copy.deepcopy(market), "clobTokenIds": "[]"}
    assert _rejected(broken, event).reason == "missing_field"


def test_s5_c6_absent_clob_token_ids_is_missing_field() -> None:
    event, market = _nfl_moneyline()
    broken = {k: v for k, v in copy.deepcopy(market).items() if k != "clobTokenIds"}
    assert _rejected(broken, event).reason == "missing_field"


def test_s5_c6_extract_counts_each_reason() -> None:
    event, market = _nfl_moneyline()
    mismatch = copy.deepcopy(market)
    mismatch["id"] = "m-mismatch"
    mismatch["clobTokenIds"] = json.dumps(json.loads(market["clobTokenIds"])[:1])
    no_condition = {k: v for k, v in copy.deepcopy(market).items() if k != "conditionId"}
    no_condition["id"] = "m-nocond"
    empty_tokens = {**copy.deepcopy(market), "id": "m-empty", "clobTokenIds": "[]"}
    page = [{**event, "markets": [market, mismatch, no_condition, empty_tokens]}]

    result = extract_observations(page, league=NFL, cfg=CFG)

    assert [o.info.market_id for o in result.observations] == [market["id"]]
    assert result.rejected["outcome_token_mismatch"] == 1
    assert result.rejected["missing_field"] == 2


# --- criterion 7: unparseable kickoff is a warning, not a rejection -----------------------------


def test_s5_c7_unparseable_kickoff_is_accepted_with_no_start_and_a_flag() -> None:
    event, market = _nfl_moneyline()
    variant = {**copy.deepcopy(market), "gameStartTime": "2026-11-29T16:15:00Z"}
    obs = _mapped(variant, event)
    assert obs.info.game_start_at is None
    assert obs.kickoff_unparseable is True


def test_s5_c7_extract_counts_one_unparseable_kickoff_warning() -> None:
    event, market = _nfl_moneyline()
    variant = {**copy.deepcopy(market), "gameStartTime": "2026-11-29T16:15:00Z"}
    result = extract_observations([{**event, "markets": [variant]}], league=NFL, cfg=CFG)
    assert len(result.observations) == 1
    assert result.warnings["unparseable_kickoff"] == 1
    assert sum(result.rejected.values()) == 0


def test_s5_c7_parseable_kickoff_is_not_flagged() -> None:
    event, market = _nfl_moneyline()
    obs = _mapped(market, event)
    assert obs.kickoff_unparseable is False
    assert obs.info.game_start_at is not None


@pytest.mark.parametrize(
    "value",
    ["2026-11-29 16:15:00+00:00", "2026-11-29 16:15:00", "1795983220", 1795983220],
)
def test_s5_c7_other_odd_kickoff_forms_are_flagged_too(value: object) -> None:
    event, market = _nfl_moneyline()
    variant = {**copy.deepcopy(market), "gameStartTime": value}
    obs = _mapped(variant, event)
    assert obs.info.game_start_at is None
    assert obs.kickoff_unparseable is True


def test_s5_c7_real_fixtures_produce_no_kickoff_warnings() -> None:
    for name in LISTING_FILES:
        result = extract_observations(_events(name), league=_league_of(name), cfg=CFG)
        assert result.warnings["unparseable_kickoff"] == 0, name


# --- criterion 8: raw ---------------------------------------------------------------------------


def test_s5_c8_raw_round_trips_to_the_original_market_dict() -> None:
    event, market = _nfl_moneyline()
    obs = _mapped(market, event)
    assert json.loads(obs.raw) == market


def test_s5_c8_raw_keeps_the_original_key_order() -> None:
    event, market = _nfl_moneyline()
    obs = _mapped(market, event)
    assert list(json.loads(obs.raw)) == list(market)


def test_s5_c8_raw_is_compact_and_not_ascii_escaped() -> None:
    event, market = _find(_events("events_lal_p1.json"), "moneyline")
    obs = _mapped(market, event, LEAGUE_OF_FILE["lal"])
    expected = json.dumps(market, ensure_ascii=False, separators=(",", ":"))
    assert obs.raw == expected
    assert any(ord(c) > 127 for c in obs.raw)  # the fixture does carry non-ASCII text
    assert "\\u" not in obs.raw


def test_s5_c8_raw_is_the_market_object_alone_not_the_event() -> None:
    event, market = _nfl_moneyline()
    raw = json.loads(_mapped(market, event).raw)
    assert "markets" not in raw
    assert raw["id"] == market["id"]


def test_s5_c8_raw_of_every_accepted_market_in_every_listing_matches_dumps() -> None:
    checked = 0
    for name in LISTING_FILES:
        events = _events(name)
        by_id = {m["id"]: m for e in events for m in _markets(e)}
        result = extract_observations(events, league=_league_of(name), cfg=MAIN_CFG)
        for obs in result.observations:
            original = by_id[obs.info.market_id]
            assert obs.raw == json.dumps(original, ensure_ascii=False, separators=(",", ":"))
            assert list(json.loads(obs.raw)) == list(original)
            checked += 1
    assert checked >= 80


# --- criterion 9: closed, archived, active, uma status, prices ---------------------------------


def _closed_nba_moneyline() -> tuple[Json, Json]:
    return _find(_events("closed_nba.json"), "moneyline")


def test_s5_c9_open_market_flags_are_copied() -> None:
    event, market = _nfl_moneyline()
    obs = _mapped(market, event)
    assert obs.closed is False
    assert obs.archived is False
    assert obs.active is True
    assert obs.uma_resolution_status == market.get("umaResolutionStatus")


def test_s5_c9_settled_market_is_copied() -> None:
    event, market = _closed_nba_moneyline()
    obs = _mapped(market, event, NBA)
    assert obs.closed is True
    assert obs.archived is market["archived"]
    assert obs.active is market["active"]
    assert obs.uma_resolution_status == "resolved"
    assert obs.outcome_prices == (Decimal("1"), Decimal("0"))
    assert obs.info.accepting_orders is False
    assert obs.info.liquidity is None  # F-LIQ: closed main lines are mostly null


def test_s5_c9_settled_markets_prices_are_a_decimal_win_pair() -> None:
    checked = 0
    for event in _events("closed_nba.json"):
        for market in _markets(event):
            if market.get("sportsMarketType") != "moneyline":
                continue
            obs = _mapped(market, event, NBA)
            assert obs.outcome_prices is not None
            assert sorted(obs.outcome_prices) == [Decimal(0), Decimal(1)]
            assert all(isinstance(p, Decimal) for p in obs.outcome_prices)
            checked += 1
    assert checked == 4


def test_s5_c9_fifty_fifty_settled_prices_are_exact() -> None:
    # nfl-kc-buf-2026-11-27 q1_moneyline settled at ["0.5","0.5"] (F-RES); allow its type here.
    events = _events("closed_nfl.json")
    event, market = _find(events, "q1_moneyline")
    cfg = DiscoveryConfig(market_types=frozenset({"q1_moneyline"}))
    result = map_market(market, event=event, league=NFL, cfg=cfg)
    assert isinstance(result, MarketObservation)
    assert result.outcome_prices == (Decimal("0.5"), Decimal("0.5"))
    assert result.closed is True


def test_s5_c9_outcome_prices_keep_exact_decimals() -> None:
    event, market = _nfl_moneyline()
    obs = _mapped(market, event)
    assert market["outcomePrices"] == '["0.055", "0.945"]'
    assert obs.outcome_prices == (Decimal("0.055"), Decimal("0.945"))
    assert obs.outcome_prices is not None
    assert obs.outcome_prices[0].as_tuple() == Decimal("0.055").as_tuple()


def test_s5_c9_archived_and_inactive_are_copied() -> None:
    event, market = _nfl_moneyline()
    variant = {**copy.deepcopy(market), "archived": True, "active": False, "closed": True}
    obs = _mapped(variant, event)
    assert obs.archived is True
    assert obs.active is False
    assert obs.closed is True


def test_s5_c9_missing_active_is_none() -> None:
    event, market = _nfl_moneyline()
    variant = {k: v for k, v in copy.deepcopy(market).items() if k != "active"}
    assert _mapped(variant, event).active is None


def test_s5_c9_uma_resolution_status_is_the_singular_field_verbatim() -> None:
    event, market = _nfl_moneyline()
    variant = {
        **copy.deepcopy(market),
        "umaResolutionStatus": "proposed",
        "umaResolutionStatuses": '["proposed", "proposed"]',
    }
    assert _mapped(variant, event).uma_resolution_status == "proposed"
    absent = {k: v for k, v in copy.deepcopy(market).items() if k != "umaResolutionStatus"}
    assert _mapped(absent, event).uma_resolution_status is None


def test_s5_c9_outcome_prices_missing_gives_none() -> None:
    event, market = _nfl_moneyline()
    variant = {k: v for k, v in copy.deepcopy(market).items() if k != "outcomePrices"}
    assert _mapped(variant, event).outcome_prices is None


@pytest.mark.parametrize(
    "value",
    ['["0.5",', "not json", '["abc", "0.5"]', '{"a": "0.5"}', None, ""],
    ids=["truncated", "garbage", "non-numeric", "object", "null", "empty"],
)
def test_s5_c9_outcome_prices_malformed_gives_none_and_does_not_reject(value: object) -> None:
    event, market = _nfl_moneyline()
    variant = {**copy.deepcopy(market), "outcomePrices": value}
    obs = _mapped(variant, event)
    assert obs.outcome_prices is None


# --- criterion 10: duplicate market ids ---------------------------------------------------------


def test_s5_c10_same_market_id_in_two_events_gives_one_observation_the_first() -> None:
    event, market = _nfl_moneyline()
    first = {**event, "markets": [market]}
    duplicate = {**copy.deepcopy(market), "question": "DUPLICATE"}
    second = {**event, "slug": "nfl-no-cin-2026-11-29-more-markets", "markets": [duplicate]}

    result = extract_observations([first, second], league=NFL, cfg=CFG)

    assert len(result.observations) == 1
    obs = result.observations[0]
    assert obs.info.event_slug == "nfl-no-cin-2026-11-29"
    assert obs.info.question == market["question"]
    assert sum(result.rejected.values()) == 0


def test_s5_c10_first_wins_whichever_order_the_events_come_in() -> None:
    event, market = _nfl_moneyline()
    first = {**event, "slug": "a", "markets": [market]}
    second = {**event, "slug": "b", "markets": [copy.deepcopy(market)]}
    forward = extract_observations([first, second], league=NFL, cfg=CFG)
    backward = extract_observations([second, first], league=NFL, cfg=CFG)
    assert [o.info.event_slug for o in forward.observations] == ["a"]
    assert [o.info.event_slug for o in backward.observations] == ["b"]


def test_s5_c10_duplicate_rejected_market_is_counted_once() -> None:
    event, market = _find(_events("events_nfl_p1.json"), "first_half_spreads")
    twin = copy.deepcopy(market)
    page = [{**event, "slug": "a", "markets": [market]}, {**event, "slug": "b", "markets": [twin]}]
    result = extract_observations(page, league=NFL, cfg=CFG)
    assert result.rejected["market_type_excluded"] == 1


def test_s5_c10_same_market_twice_in_one_event_gives_one_observation() -> None:
    event, market = _nfl_moneyline()
    page = [{**event, "markets": [market, copy.deepcopy(market)]}]
    assert len(extract_observations(page, league=NFL, cfg=CFG).observations) == 1


# --- criterion 11: accepted plus rejected equals distinct markets -------------------------------


@pytest.mark.parametrize("name", LISTING_FILES)
def test_s5_c11_accepted_plus_rejected_equals_distinct_markets(name: str) -> None:
    events = _events(name)
    distinct = {m["id"] for e in events for m in _markets(e)}
    result = extract_observations(events, league=_league_of(name), cfg=CFG)
    assert len(result.observations) + sum(result.rejected.values()) == len(distinct)


@pytest.mark.parametrize("name", LISTING_FILES)
def test_s5_c11_real_listings_reject_only_for_type_reasons(name: str) -> None:
    result = extract_observations(_events(name), league=_league_of(name), cfg=CFG)
    assert set(result.rejected) <= {"not_game_market", "market_type_excluded"}


@pytest.mark.parametrize("name", LISTING_FILES)
def test_s5_c11_accepted_ids_are_exactly_the_main_line_ids_of_the_fixture(name: str) -> None:
    events = _events(name)
    expected = [
        m["id"] for e in events for m in _markets(e) if m.get("sportsMarketType") in MAIN_TYPES
    ]
    result = extract_observations(events, league=_league_of(name), cfg=MAIN_CFG)
    assert [o.info.market_id for o in result.observations] == expected


def test_s5_c11_totals_with_duplicates_in_the_input() -> None:
    events = _events("events_nfl_p1.json")
    doubled = [*events, *copy.deepcopy(events)]
    once = extract_observations(events, league=NFL, cfg=CFG)
    twice = extract_observations(doubled, league=NFL, cfg=CFG)
    distinct = {m["id"] for e in events for m in _markets(e)}
    assert len(twice.observations) + sum(twice.rejected.values()) == len(distinct)
    assert twice.observations == once.observations
    assert twice.rejected == once.rejected


def test_s5_c11_empty_input_gives_empty_result() -> None:
    result = extract_observations([], league=NFL, cfg=CFG)
    assert len(result.observations) == 0
    assert result.rejected == Counter()
    assert result.warnings == Counter()


def test_s5_c11_event_with_no_markets_gives_empty_result() -> None:
    event, _ = _nfl_moneyline()
    result = extract_observations([{**event, "markets": []}], league=NFL, cfg=CFG)
    assert len(result.observations) == 0
    assert sum(result.rejected.values()) == 0


def test_s5_c11_empty_league_listing_fixtures_map_to_nothing() -> None:
    for name in ("events_sea_p1.json", "events_ucl_p1.json"):
        result = extract_observations(_events(name), league=_league_of(name), cfg=CFG)
        assert len(result.observations) == 0
        assert sum(result.rejected.values()) == 0


# --- criterion 12: purity -----------------------------------------------------------------------


def test_s5_c12_map_market_is_deterministic() -> None:
    event, market = _nfl_moneyline()
    assert _mapped(market, event) == _mapped(market, event)


def test_s5_c12_map_market_does_not_mutate_its_inputs() -> None:
    event, market = _nfl_moneyline()
    event_before, market_before = copy.deepcopy(event), copy.deepcopy(market)
    map_market(market, event=event, league=NFL, cfg=CFG)
    assert event == event_before
    assert market == market_before
    assert list(market) == list(market_before)  # key order too (OD11)


def test_s5_c12_map_market_does_not_mutate_inputs_when_rejecting() -> None:
    event, market = _find(_events("events_nfl_p1.json"), "first_half_spreads")
    event_before, market_before = copy.deepcopy(event), copy.deepcopy(market)
    map_market(market, event=event, league=NFL, cfg=CFG)
    assert event == event_before
    assert market == market_before


@pytest.mark.parametrize("name", ["events_nfl_p1.json", "events_epl_p1.json", "events_nba_p1.json"])
def test_s5_c12_extract_is_deterministic_and_does_not_mutate(name: str) -> None:
    events = _events(name)
    before = copy.deepcopy(events)
    league = _league_of(name)
    first = extract_observations(events, league=league, cfg=CFG)
    second = extract_observations(events, league=league, cfg=CFG)
    assert events == before
    assert list(first.observations) == list(second.observations)
    assert first.rejected == second.rejected
    assert first.warnings == second.warnings


# --- review follow-up: outcomePrices length must match the tokens -------------------------------


@pytest.mark.parametrize("prices", ['["0","0","1"]', '["1"]', "[]"], ids=["three", "one", "empty"])
def test_s5_c9_outcome_prices_length_mismatch_gives_none_and_keeps_the_market(prices: str) -> None:
    event, market = _nfl_moneyline()
    assert len(json.loads(market["clobTokenIds"])) == 2
    variant = {**copy.deepcopy(market), "outcomePrices": prices}
    obs = _mapped(variant, event)
    assert obs.outcome_prices is None
    assert obs.info.market_id == market["id"]


def test_s5_c9_outcome_prices_of_matching_length_are_still_kept() -> None:
    event, market = _nfl_moneyline()
    variant = {**copy.deepcopy(market), "outcomePrices": '["0","1"]'}
    assert _mapped(variant, event).outcome_prices == (Decimal(0), Decimal(1))


# --- review follow-up: events without a usable `markets` list -----------------------------------
# Choice: counted as warnings["event_without_markets"], one per such event. They are NOT counted
# in `rejected`, so criterion 11 (accepted + rejected == distinct markets) still holds.


@pytest.mark.parametrize(
    "markets",
    [None, "x", 5, {"a": 1}, "ABSENT"],
    ids=["null", "string", "int", "dict", "absent"],
)
def test_s5_events_without_a_markets_list_contribute_nothing_and_are_counted(
    markets: object,
) -> None:
    event, market = _nfl_moneyline()
    broken = {k: v for k, v in event.items() if k != "markets"}
    if markets != "ABSENT":
        broken["markets"] = markets
    good = {**event, "markets": [market]}
    result = extract_observations([broken, good, copy.deepcopy(broken)], league=NFL, cfg=CFG)
    assert [o.info.market_id for o in result.observations] == [market["id"]]
    assert result.warnings["event_without_markets"] == 2
    assert sum(result.rejected.values()) == 0


def test_s5_event_with_an_empty_markets_list_is_not_a_warning() -> None:
    event, _ = _nfl_moneyline()
    result = extract_observations([{**event, "markets": []}], league=NFL, cfg=CFG)
    assert result.warnings["event_without_markets"] == 0


def test_s5_real_fixtures_have_no_events_without_markets() -> None:
    for name in LISTING_FILES:
        result = extract_observations(_events(name), league=_league_of(name), cfg=CFG)
        assert result.warnings["event_without_markets"] == 0, name


# --- review follow-up: choices that were already implemented -----------------------------------


@pytest.mark.parametrize("field", ["outcomes", "clobTokenIds"])
@pytest.mark.parametrize(
    "bad", ['["a",', "not json", '{"a": 1}', 5], ids=["trunc", "text", "obj", "int"]
)
def test_s5_malformed_outcomes_or_tokens_json_is_unparseable(field: str, bad: object) -> None:
    event, market = _nfl_moneyline()
    variant = {**copy.deepcopy(market), field: bad}
    rejected = _rejected(variant, event)
    assert rejected.reason == "unparseable"
    assert rejected.market_id == market["id"]


def test_s5_market_entry_that_is_not_an_object_is_counted_unparseable() -> None:
    event, market = _nfl_moneyline()
    entries: list[object] = [5, None, "x", [], market]
    page: list[Json] = [{**event, "markets": entries}]
    result = extract_observations(page, league=NFL, cfg=CFG)
    assert [o.info.market_id for o in result.observations] == [market["id"]]
    assert result.rejected["unparseable"] == 4


@pytest.mark.parametrize("field", ["closed", "archived"])
@pytest.mark.parametrize(
    "bad", ["false", 0, 1, None, "ABSENT"], ids=["str", "zero", "one", "null", "absent"]
)
def test_s5_non_bool_closed_or_archived_is_missing_field(field: str, bad: object) -> None:
    event, market = _nfl_moneyline()
    variant = {k: v for k, v in copy.deepcopy(market).items() if k != field}
    if bad != "ABSENT":
        variant[field] = bad
    assert _rejected(variant, event).reason == "missing_field"


@pytest.mark.parametrize("value", ["-1", "-0.5"])
def test_s5_negative_liquidity_gives_none_and_the_market_is_accepted(value: str) -> None:
    event, market = _nfl_moneyline()
    variant = {**copy.deepcopy(market), "liquidity": value}
    obs = _mapped(variant, event)
    assert obs.info.liquidity is None


# --- F-ID: a market from the by-id endpoint (events[0] is its parent event) ---------------------
# Interface: ``map_by_id_market(market, *, league, cfg) -> MarketObservation | Rejected`` in
# ``polymake.discovery.mapping``. It is ``map_market`` with ``event=market["events"][0]``; a market
# whose ``events`` is missing, empty or not a list of objects is ``Rejected("missing_field")``.


def _by_id_markets() -> list[Json]:
    data = json.loads((FIXTURES / "markets_by_id.json").read_text(encoding="utf-8"))
    return cast("list[Json]", data["markets"])


def _by_id(market_id: str) -> Json:
    return next(m for m in _by_id_markets() if m["id"] == market_id)


def _mapped_by_id(market: Json, league: LeagueRef = NBA) -> MarketObservation:
    result = map_by_id_market(market, league=league, cfg=MAIN_CFG)
    assert isinstance(result, MarketObservation), result
    return result


def test_fid_by_id_market_maps_with_events_zero_as_parent() -> None:
    obs = _mapped_by_id(_by_id("7086116"))
    assert obs.info.market_id == "7086116"
    assert obs.info.event_slug == "nba-was-cha-2026-11-30"
    assert obs.info.game_id == "20024189"
    assert obs.info.sports_market_type == "moneyline"
    assert obs.info.league == "nba"
    assert obs.closed is False


def test_fid_by_id_market_equals_map_market_with_events_zero() -> None:
    market = _by_id("7086116")
    parent = cast("list[Json]", market["events"])[0]
    assert _mapped_by_id(market) == _mapped(market, parent, NBA)


def test_fid_by_id_market_matches_the_listing_where_the_listing_has_it() -> None:
    by_id = _mapped_by_id(_by_id("7086116"))
    event, listed = next(
        (e, m) for e in _events("events_nba_p1.json") for m in _markets(e) if m["id"] == "7086116"
    )
    from_listing = _mapped(listed, event, NBA)
    assert by_id.info.game_id == from_listing.info.game_id
    assert by_id.info.event_slug == from_listing.info.event_slug
    assert by_id.info.sports_market_type == from_listing.info.sports_market_type
    assert by_id.info.condition_id == from_listing.info.condition_id
    assert by_id.info.game_start_at == from_listing.info.game_start_at


def test_fid_by_id_closed_market_carries_final_prices() -> None:
    obs = _mapped_by_id(_by_id("7008995"))
    assert obs.closed is True
    assert obs.uma_resolution_status == "resolved"
    assert obs.outcome_prices == (Decimal("1"), Decimal("0"))
    assert obs.info.event_slug == "nba-dal-phx-2026-11-27"
    assert obs.info.game_id == "20023949"


def test_fid_every_fixture_market_maps() -> None:
    for market in _by_id_markets():
        _mapped_by_id(market)


@pytest.mark.parametrize("events", ["absent", "empty", "null", "not_objects"])
def test_fid_by_id_market_without_a_parent_event_is_missing_field(events: str) -> None:
    market = copy.deepcopy(_by_id("7086116"))
    if events == "absent":
        del market["events"]
    elif events == "empty":
        market["events"] = []
    elif events == "null":
        market["events"] = None
    else:
        market["events"] = ["nba-was-cha-2026-11-30"]
    result = map_by_id_market(market, league=NBA, cfg=CFG)
    assert isinstance(result, Rejected)
    assert result.reason == "missing_field"
    assert result.market_id == "7086116"


def test_fid_by_id_map_does_not_mutate_its_input() -> None:
    market = _by_id("7086116")
    before = copy.deepcopy(market)
    map_by_id_market(market, league=NBA, cfg=CFG)
    assert market == before


# --- book storage D1: moneyline default and negRisk ---------------------------------------------
# Criterion 2: under the defaults a real spread is excluded and a moneyline maps.
# Criterion 3: ``MarketInfo.neg_risk`` is the event's ``negRisk`` (True/False), otherwise None.


def test_d1_c2_under_defaults_a_real_spread_is_excluded_and_a_moneyline_maps() -> None:
    assert DiscoveryConfig().market_types == {"moneyline"}
    event, spread = _find(_events("events_nfl_p1.json"), "spreads")
    rejected = _rejected(spread, event)
    assert rejected.reason == "market_type_excluded"
    assert rejected.market_id == spread["id"]
    event, moneyline = _nfl_moneyline()
    assert _mapped(moneyline, event).info.sports_market_type == "moneyline"


def test_d1_c2_defaults_reject_totals_and_accept_them_with_an_explicit_config() -> None:
    event, total = _find(_events("events_nfl_p1.json"), "totals")
    assert _rejected(total, event).reason == "market_type_excluded"
    assert _mapped(total, event, NFL, MAIN_CFG).info.sports_market_type == "totals"


def test_d1_c2_extract_under_defaults_keeps_only_moneylines() -> None:
    events = _events("events_nfl_p1.json")
    moneylines = [
        m["id"] for e in events for m in _markets(e) if m.get("sportsMarketType") == "moneyline"
    ]
    result = extract_observations(events, league=NFL, cfg=CFG)
    assert moneylines
    assert [o.info.market_id for o in result.observations] == moneylines
    assert {o.info.sports_market_type for o in result.observations} == {"moneyline"}


def test_d1_c3_nba_fixture_event_with_neg_risk_false_gives_false() -> None:
    data = json.loads((FIXTURES / "event_nba-mia-cle-2026-11-29.json").read_text(encoding="utf-8"))
    assert data["negRisk"] is False
    market = next(m for m in data["markets"] if m.get("sportsMarketType") == "moneyline")
    assert _mapped(market, data, NBA).info.neg_risk is False


def test_d1_c3_soccer_fixture_events_with_neg_risk_true_give_true() -> None:
    for name, league in (
        ("event_epl-cov-ips-2026-12-01.json", EPL),
        ("event_lal-rso-sev-2026-11-29.json", LEAGUE_OF_FILE["lal"]),
        ("event_bun-dor-b04-2026-11-29.json", LEAGUE_OF_FILE["bun"]),
    ):
        data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        assert data["negRisk"] is True, name
        market = next(m for m in data["markets"] if m.get("sportsMarketType") == "moneyline")
        assert _mapped(market, data, league).info.neg_risk is True, name


@pytest.mark.parametrize(
    "name", [n for n in LISTING_FILES if "_sea_" not in n and "_ucl_" not in n]
)
def test_d1_c3_every_listing_market_takes_its_events_neg_risk(name: str) -> None:
    checked = 0
    for event in _events(name):
        assert isinstance(event["negRisk"], bool)
        for market in _markets(event):
            if market.get("sportsMarketType") not in MAIN_TYPES:
                continue
            info = _mapped(market, event, _league_of(name), MAIN_CFG).info
            assert info.neg_risk is event["negRisk"]
            checked += 1
    if "_nfl_p2" not in name:  # NFL page 2 holds only excluded prop markets
        assert checked > 0


def test_d1_c3_listings_contain_both_neg_risk_values() -> None:
    seen = {
        _mapped(m, e, _league_of(n), MAIN_CFG).info.neg_risk
        for n in LISTING_FILES
        for e in _events(n)
        for m in _markets(e)
        if m.get("sportsMarketType") in MAIN_TYPES
    }
    assert seen == {True, False}


_ABSENT: Any = object()
"""Marks a ``negRisk`` key that is deleted rather than set."""
_NEG_RISK_VALUES: list[Any] = [True, False, _ABSENT, None, "true", 1]
"""Boolean true/false, missing, and non-boolean values (``1`` must not count as true)."""


def _neg_risk_id(value: object) -> str:
    return "absent" if value is _ABSENT else repr(value)


def _neg_risk_expected(event_value: object, market_value: object) -> bool | None:
    """Operator rule (2026-12-13): true if either is boolean true, else false if either is
    boolean false, else None."""
    values = [v for v in (event_value, market_value) if isinstance(v, bool)]
    if any(v is True for v in values):
        return True
    return False if values else None


def _set_neg_risk(obj: Json, value: Any) -> Json:
    out = copy.deepcopy(obj)
    out.pop("negRisk", None)
    if value is not _ABSENT:
        out["negRisk"] = value
    return out


def test_d1_c3_fixture_event_and_market_neg_risk_agree() -> None:
    # The truth-table tests below rely on real markets carrying their own negRisk.
    event, market = _nfl_moneyline()
    assert isinstance(event["negRisk"], bool)
    assert market["negRisk"] is event["negRisk"]


@pytest.mark.parametrize("market_value", _NEG_RISK_VALUES, ids=_neg_risk_id)
@pytest.mark.parametrize("event_value", _NEG_RISK_VALUES, ids=_neg_risk_id)
def test_d1_c3_neg_risk_truth_table_map_market(event_value: Any, market_value: Any) -> None:
    event, market = _nfl_moneyline()
    info = _mapped(_set_neg_risk(market, market_value), _set_neg_risk(event, event_value)).info
    assert info.neg_risk is _neg_risk_expected(event_value, market_value)


def test_d1_c3_neg_risk_named_rows() -> None:
    event, market = _nfl_moneyline()

    def of(e: Any, m: Any) -> bool | None:
        return _mapped(_set_neg_risk(market, m), _set_neg_risk(event, e)).info.neg_risk

    assert of(False, True) is True  # the market's own true wins over an event false
    assert of(True, False) is True
    assert of(_ABSENT, False) is False
    assert of(False, _ABSENT) is False
    assert of(_ABSENT, _ABSENT) is None
    assert of("true", 1) is None


@pytest.mark.parametrize("market_value", _NEG_RISK_VALUES, ids=_neg_risk_id)
@pytest.mark.parametrize("event_value", _NEG_RISK_VALUES, ids=_neg_risk_id)
def test_d1_c3_neg_risk_truth_table_by_id_path(event_value: Any, market_value: Any) -> None:
    market = _set_neg_risk(_by_id("7086116"), market_value)
    market["events"] = [_set_neg_risk(market["events"][0], event_value)]
    assert _mapped_by_id(market).info.neg_risk is _neg_risk_expected(event_value, market_value)


def test_d1_c3_missing_neg_risk_everywhere_gives_none_and_the_market_still_maps() -> None:
    event, market = _nfl_moneyline()
    info = _mapped(_set_neg_risk(market, _ABSENT), _set_neg_risk(event, _ABSENT)).info
    assert info.neg_risk is None
    assert info.market_id == market["id"]


def test_d1_c3_neg_risk_does_not_change_the_raw_or_other_fields() -> None:
    event, market = _nfl_moneyline()
    a = _mapped(market, event)
    b = _mapped(_set_neg_risk(market, _ABSENT), _set_neg_risk(event, _ABSENT))
    assert a.info.neg_risk is not None and b.info.neg_risk is None
    assert a.info.model_copy(update={"neg_risk": None}) == b.info.model_copy(
        update={"neg_risk": None}
    )
    assert a.raw == json.dumps(market, ensure_ascii=False, separators=(",", ":"))


def test_d1_c3_by_id_market_neg_risk_from_fixtures() -> None:
    checked = 0
    for market in _by_id_markets():
        info = _mapped_by_id(market).info
        assert info.neg_risk is _neg_risk_expected(
            market["events"][0].get("negRisk"), market.get("negRisk")
        )
        assert info.neg_risk is not None
        checked += 1
    assert checked >= 4


def test_d1_c3_closed_listing_events_carry_neg_risk() -> None:
    checked = 0
    for name in ("closed_nba.json", "closed_nfl.json", "closed_epl.json"):
        for event in _events(name):
            for market in _markets(event):
                if market.get("sportsMarketType") != "moneyline":
                    continue
                result = map_market(market, event=event, league=NBA, cfg=CFG)
                if isinstance(result, MarketObservation):
                    assert result.info.neg_risk == (
                        event["negRisk"] if isinstance(event.get("negRisk"), bool) else None
                    )
                    checked += 1
    assert checked > 0
