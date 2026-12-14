"""S2: curated Gamma fixtures (plan S2 and sections 4.1, 4.2).

Offline checks over `tests/fixtures/gamma/` and its README, which is the fixture manifest.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "gamma"
README = FIXTURES / "README.md"
RUN_ID = "20261129T201328Z"
RUN2_ID = "run2-gamma-id-20261201T015841Z"
RUN2_FILES = {"markets_by_id.json", "markets_by_id_paged.json"}
SIZE_CAP = 300 * 1000
MAIN_TYPES = {"moneyline", "spreads", "totals"}
LEAGUES = ["nba", "nfl", "epl", "lal", "bun", "sea", "fl1", "ucl"]
FACT_IDS = [
    "F-K",
    "F-PAGE",
    "F-TYPE",
    "F-GID",
    "F-OUT",
    "F-COMP",
    "F-V2",
    "F-VOL",
    "F-LIQ",
    "F-RES",
    "F-ENDDATE",
    "F-50",
    "F-PP",
    "F-AO",
    "F-ID",
]
FORBIDDEN_KEYS = (
    "authorization",
    "cookie",
    "set-cookie",
    "api_key",
    "apikey",
    "secret",
    "passphrase",
)
GST_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\+00$")
SUFFIX_RE = re.compile(r"^[a-z0-9]+-[a-z0-9]+-[a-z0-9]+-\d{4}-\d{2}-\d{2}-.+$")


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def json_files() -> list[str]:
    return sorted(p.name for p in FIXTURES.glob("*.json"))


def readme_sections() -> tuple[str, str]:
    text = README.read_text(encoding="utf-8")
    head, _, facts = text.partition("## Settled facts")
    return head, facts


def file_entries() -> dict[str, list[str]]:
    """File name -> table cells (request, run, captured, trimming)."""
    head, _ = readme_sections()
    out: dict[str, list[str]] = {}
    for line in head.splitlines():
        m = re.match(r"^\| `([^`]+\.json)` \|(.*)\|\s*$", line)
        if m:
            out[m.group(1)] = [c.strip() for c in m.group(2).split("|")]
    return out


def fact_rows() -> dict[str, str]:
    _, facts = readme_sections()
    out: dict[str, str] = {}
    for line in facts.splitlines():
        m = re.match(r"^\| (F-[A-Z0-9]+) \|(.*)\|\s*$", line)
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def events_of(name: str) -> list[dict[str, Any]]:
    data = load(name)
    if isinstance(data, dict) and "events" in data:
        return cast("list[dict[str, Any]]", data["events"])
    return [cast("dict[str, Any]", data)]


def all_markets(name: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [(e, m) for e in events_of(name) for m in e["markets"]]


def listing_files() -> list[str]:
    return [n for n in json_files() if re.match(r"^events_[a-z0-9]+_p\d\.json$", n)]


# 1. README lists every file, and every listed file exists and parses


def test_every_listed_file_exists_and_parses() -> None:
    entries = file_entries()
    assert entries
    for name in entries:
        path = FIXTURES / name
        assert path.is_file(), name
        json.loads(path.read_text(encoding="utf-8"))


def test_every_json_file_is_listed() -> None:
    assert set(json_files()) == set(file_entries())


def test_mls_and_uel_are_excluded() -> None:
    for name in json_files():
        assert not re.search(r"(^|[_-])(mls|uel)([_.-]|$)", name), name


def test_planned_files_are_present() -> None:
    expected = {
        "sports.json",
        "sports_market_types.json",
        "events_nba_p1.json",
        "events_nfl_p1.json",
        "events_nfl_p2.json",
        "events_epl_p1.json",
        "events_epl_p2.json",
        "events_lal_p1.json",
        "events_bun_p1.json",
        "events_sea_p1.json",
        "events_fl1_p1.json",
        "events_ucl_p1.json",
        "closed_nba.json",
    }
    assert expected <= set(json_files())
    assert any(n.startswith("event_") for n in json_files())
    assert any(n.startswith("companions_") for n in json_files())


# 2. Each README entry carries request, run id, capture time and a trimming note


def test_readme_entries_have_provenance() -> None:
    for name, cells in file_entries().items():
        assert len(cells) == 4, name
        request, run, captured, trimming = cells
        assert re.match(r"^`GET /[a-z0-9/_.-]+(\?[^`]*)?`$", request), (name, request)
        if name in RUN2_FILES:
            assert run == RUN2_ID, name
            assert re.match(r"^2026-12-01T\d\d:\d\d:\d\dZ$", captured), (name, captured)
        else:
            assert run == RUN_ID, name
            assert re.match(r"^2026-11-29T\d\d:\d\d:\d\dZ$", captured), (name, captured)
        assert trimming, name


def test_request_params_match_file_kind() -> None:
    entries = file_entries()
    assert entries["sports.json"][0] == "`GET /sports`"
    assert entries["sports_market_types.json"][0] == "`GET /sports/market-types`"
    for name, cells in entries.items():
        request = cells[0]
        if name.startswith("events_") or name.startswith("closed_"):
            assert "/events/keyset?tag_id=" in request, name
            assert "limit=" in request, name
            expect = "closed=true" if name.startswith("closed_") else "closed=false"
            assert expect in request, name
        elif name.startswith("event_"):
            assert f"/events/slug/{name[len('event_') : -len('.json')]}" in request, name
        elif name.startswith("companions_"):
            assert "/events/keyset?game_id=" in request, name


# 3. sports.json


def test_sports_has_a_row_per_configured_league() -> None:
    rows = cast("list[dict[str, Any]]", load("sports.json"))
    assert isinstance(rows, list)
    sports = {r["sport"] for r in rows}
    assert set(LEAGUES) <= sports
    assert len(rows) >= len(LEAGUES) + 1  # plus at least one unconfigured row
    assert all(isinstance(r["primaryTagId"], int) for r in rows)


def test_sports_market_types_lists_main_lines() -> None:
    types = load("sports_market_types.json")["marketTypes"]
    assert set(types) >= MAIN_TYPES


# 4. league listings


@pytest.mark.parametrize("league", ["nba", "nfl", "epl", "lal", "bun", "fl1"])
def test_league_listing_has_game_markets(league: str) -> None:
    events = events_of(f"events_{league}_p1.json")
    assert events
    found = False
    for e in events:
        for m in e["markets"]:
            if (
                m.get("gameStartTime") is not None
                and isinstance(e.get("gameId"), int)
                and not isinstance(e.get("gameId"), bool)
                and m.get("sportsMarketType") in MAIN_TYPES
            ):
                found = True
    assert found, league


@pytest.mark.parametrize("league", ["sea", "ucl"])
def test_empty_league_listing_is_an_empty_envelope(league: str) -> None:
    assert load(f"events_{league}_p1.json") == {"events": []}


def test_listing_has_companion_event_and_null_typed_market() -> None:
    companion = False
    null_typed = False
    for name in listing_files():
        for e in events_of(name):
            if SUFFIX_RE.match(e["slug"]):
                companion = True
            for m in e["markets"]:
                if m.get("sportsMarketType") is None:
                    null_typed = True
    assert companion
    assert null_typed


def test_game_id_lives_on_the_event_as_an_integer() -> None:
    for name in listing_files():
        for e in events_of(name):
            gid = e.get("gameId")
            assert gid is None or (isinstance(gid, int) and not isinstance(gid, bool)), e["slug"]
            for m in e["markets"]:
                assert m.get("gameId") is None, (name, e["slug"])


def test_main_and_companion_events_share_game_id() -> None:
    events = {e["slug"]: e for e in events_of("events_epl_p1.json")}
    main = events["epl-cov-ips-2026-12-01"]
    companion = events["epl-cov-ips-2026-12-01-more-markets"]
    assert isinstance(main["gameId"], int)
    assert main["gameId"] == companion["gameId"]


def test_soccer_moneyline_is_three_yes_no_markets() -> None:
    main = {e["slug"]: e for e in events_of("events_epl_p1.json")}["epl-cov-ips-2026-12-01"]
    assert [m["sportsMarketType"] for m in main["markets"]] == ["moneyline"] * 3
    for m in main["markets"]:
        assert json.loads(m["outcomes"]) == ["Yes", "No"]


def test_nfl_moneyline_has_team_outcomes() -> None:
    main = {e["slug"]: e for e in events_of("events_nfl_p1.json")}["nfl-no-cin-2026-11-29"]
    ml = [m for m in main["markets"] if m["sportsMarketType"] == "moneyline"]
    assert len(ml) == 1
    assert json.loads(ml[0]["outcomes"]) == ["Saints", "Bengals"]


def test_game_start_time_format_is_space_and_plus_00() -> None:
    seen = 0
    for name in [*listing_files(), "closed_nba.json"]:
        for _, m in all_markets(name):
            gst = m.get("gameStartTime")
            if gst is not None:
                seen += 1
                assert GST_RE.match(gst), gst
            if m.get("sportsMarketType") in MAIN_TYPES:
                assert gst is not None, (name, m["id"])
    assert seen > 0


def test_market_liquidity_is_string_or_null() -> None:
    kinds: set[type] = set()
    for name in listing_files():
        for _, m in all_markets(name):
            liq = m.get("liquidity")
            assert liq is None or isinstance(liq, str), (name, m["id"])
            kinds.add(type(liq))
    assert str in kinds


# 5. pagination


def readme_after_cursor(name: str) -> str:
    request = file_entries()[name][0]
    m = re.search(r"after_cursor=([^&`\s]+)", request)
    assert m, name
    return m.group(1)


@pytest.mark.parametrize("league", ["nfl", "epl"])
def test_two_page_listing_cursors_chain(league: str) -> None:
    p1 = load(f"events_{league}_p1.json")
    p2 = load(f"events_{league}_p2.json")
    cursor = p1["next_cursor"]
    assert isinstance(cursor, str)
    assert cursor
    assert cursor == readme_after_cursor(f"events_{league}_p2.json")
    # F-PAGE (S2): the last page has no cursor; the key is absent rather than null.
    assert "next_cursor" not in p2
    assert "after_cursor=" not in file_entries()[f"events_{league}_p1.json"][0]


def test_single_page_listings_have_no_cursor() -> None:
    for league in ("nba", "lal", "bun", "fl1"):
        assert "next_cursor" not in load(f"events_{league}_p1.json")


# 6. closed listing


def test_closed_nba_has_closed_markets() -> None:
    markets = [m for _, m in all_markets("closed_nba.json")]
    assert any(m["closed"] is True for m in markets)


@pytest.mark.parametrize("name", ["closed_nba.json", "closed_nfl.json", "closed_epl.json"])
def test_closed_listings_are_settled(name: str) -> None:
    for e, m in all_markets(name):
        assert m["closed"] is True
        assert m["acceptingOrders"] is False
        assert m["umaResolutionStatus"] == "resolved"
        prices = json.loads(m["outcomePrices"])
        assert sorted(prices) in (["0", "1"], ["0.5", "0.5"]), (e["slug"], prices)


def test_closed_nba_keeps_its_next_page_cursor() -> None:
    data = load("closed_nba.json")
    assert isinstance(data["next_cursor"], str)
    assert data["next_cursor"]


def test_settled_fifty_fifty_market_is_present() -> None:
    prices = [m["outcomePrices"] for _, m in all_markets("closed_nfl.json")]
    assert '["0.5", "0.5"]' in prices


# 7. no credentials as JSON keys


def keys_of(node: Any) -> list[str]:
    out: list[str] = []
    if isinstance(node, dict):
        for k, v in cast("dict[Any, Any]", node).items():
            out.append(str(k))
            out.extend(keys_of(v))
    elif isinstance(node, list):
        for v in cast("list[Any]", node):
            out.extend(keys_of(v))
    return out


@pytest.mark.parametrize("name", json_files())
def test_no_credential_keys(name: str) -> None:
    for key in keys_of(load(name)):
        low = key.lower()
        assert not any(bad in low for bad in FORBIDDEN_KEYS), (name, key)


# 8. size cap


@pytest.mark.parametrize("name", json_files())
def test_file_is_under_size_cap(name: str) -> None:
    assert (FIXTURES / name).stat().st_size <= SIZE_CAP


# Curation integrity


@pytest.mark.parametrize("name", [n for n in json_files() if n.startswith("event")])
def test_kept_events_keep_at_least_one_market(name: str) -> None:
    for e in events_of(name):
        assert e["markets"], (name, e["slug"])


def test_per_slug_bodies_match_listing_events() -> None:
    by_slug: dict[str, dict[str, Any]] = {}
    for name in listing_files() + [n for n in json_files() if n.startswith("companions_")]:
        for e in events_of(name):
            by_slug[e["slug"]] = e
    checked = 0
    for name in json_files():
        if not name.startswith("event_"):
            continue
        single = load(name)
        other = by_slug.get(single["slug"])
        if other is None:
            continue
        checked += 1
        assert single["id"] == other["id"]
        assert single.get("gameId") == other.get("gameId")
        assert single["endDate"] == other["endDate"]
        theirs = {m["id"]: m for m in other["markets"]}
        for m in single["markets"]:
            if m["id"] in theirs:
                assert m["conditionId"] == theirs[m["id"]]["conditionId"]
                assert m.get("sportsMarketType") == theirs[m["id"]]["sportsMarketType"]
                assert m.get("gameStartTime") == theirs[m["id"]]["gameStartTime"]
    assert checked >= 3


def test_companion_responses_group_by_game_id() -> None:
    for name in json_files():
        if not name.startswith("companions_"):
            continue
        data = load(name)
        assert "next_cursor" not in data
        ids = {e["gameId"] for e in data["events"] if e.get("gameId") is not None}
        assert len(ids) == 1, name
        assert len(data["events"]) >= 2, name


def test_event_end_date_can_precede_kickoff() -> None:
    """F-ENDDATE: an event endDate can be hours before the kickoff of its markets."""
    gaps: list[float] = []
    for e, m in all_markets("events_nfl_p1.json"):
        gst = m.get("gameStartTime")
        if gst is None:
            continue
        start = datetime.strptime(gst, "%Y-%m-%d %H:%M:%S+00").replace(tzinfo=UTC)
        end = datetime.fromisoformat(e["endDate"].replace("Z", "+00:00"))
        gaps.append((end - start).total_seconds() / 3600)
    assert min(gaps) < -7
    assert max(gaps) > 4


# 9. README facts table


def test_every_fact_has_a_value_or_unsettled() -> None:
    rows = fact_rows()
    for fid in FACT_IDS:
        assert fid in rows, fid
        cells = [c.strip() for c in rows[fid].split("|")]
        assert len(cells) >= 2, fid
        assert cells[0], fid
        assert cells[-1], fid


@pytest.mark.parametrize("fid", ["F-V2", "F-50", "F-PP", "F-AO"])
def test_run_two_facts_are_marked_unsettled(fid: str) -> None:
    assert "UNSETTLED" in fact_rows()[fid]


def test_f_id_is_settled_by_run_two() -> None:
    row = fact_rows()["F-ID"]
    assert "UNSETTLED" not in row
    assert row.rstrip().endswith("| settled")


@pytest.mark.parametrize("fid", ["F-K", "F-LIQ", "F-RES", "F-ENDDATE"])
def test_s2_facts_are_filled_from_the_files(fid: str) -> None:
    row = fact_rows()[fid]
    assert "S2" in row


@pytest.mark.parametrize(
    "name",
    [*[f"events_{lg}_p1.json" for lg in LEAGUES], "events_nfl_p2.json", "events_epl_p2.json"],
)
def test_listing_envelope_keys(name: str) -> None:
    assert set(load(name)) <= {"events", "next_cursor"}


def test_epl_page_two_has_in_scope_market() -> None:
    types = {m.get("sportsMarketType") for _, m in all_markets("events_epl_p2.json")}
    assert types & MAIN_TYPES


# 12. event-level negRisk (book storage D1)


def test_every_kept_event_carries_a_boolean_neg_risk() -> None:
    seen: set[bool] = set()
    for name in json_files():
        if not re.match(r"^(event|events|closed|companions)_", name):
            continue
        for event in events_of(name):
            assert isinstance(event.get("negRisk"), bool), (name, event.get("slug"))
            seen.add(event["negRisk"])
    assert seen == {True, False}


def test_by_id_fixture_parent_events_carry_neg_risk() -> None:
    for name in ("markets_by_id.json", "markets_by_id_paged.json"):
        for market in load(name)["markets"]:
            assert isinstance(market["events"][0].get("negRisk"), bool), (name, market["id"])


def test_known_events_neg_risk_values() -> None:
    expected = {
        "event_nba-mia-cle-2026-11-29.json": False,
        "event_nfl-no-cin-2026-11-29.json": False,
        "event_epl-cov-ips-2026-12-01.json": True,
        "event_lal-rso-sev-2026-11-29.json": True,
        "event_bun-dor-b04-2026-11-29.json": True,
    }
    for name, value in expected.items():
        assert events_of(name)[0]["negRisk"] is value, name


def test_readme_documents_neg_risk() -> None:
    assert "negRisk" in (FIXTURES / "README.md").read_text(encoding="utf-8")
