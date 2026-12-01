"""S4: Gamma parsing helpers (plan docs/plans/phase1-discovery.md, step S4).

Pure functions over the curated fixtures in ``tests/fixtures/gamma/`` (see its README for the
source and the settled facts F-K, F-PAGE, F-OUT). No network. Each test is named after its
acceptance criterion (``test_s4_cN_...``).

Interface under test (``polymake.discovery.gamma_parse``):

- ``parse_json_list(value: object) -> tuple[str, ...]``
- ``parse_kickoff(value: object) -> datetime | None``
- ``parse_decimal_str(value: object) -> Decimal | None``
- ``parse_page(text: str) -> Page`` with ``Page.items: tuple[Mapping[str, Any], ...]`` and
  ``Page.next_cursor: str | None``
- ``parse_sports(text: str) -> Mapping[str, int]``
- ``parse_markets_page(text: str) -> tuple[Mapping[str, Any], ...]``: the by-id body of
  ``GET /markets/keyset`` (F-ID, settled by spike run 2): ``{"markets": [...]}``, optionally with
  ``next_cursor`` (ignored). A body that is not an object with a ``markets`` list raises
  ``GammaParseError``.
- ``GammaParseError(ValueError)``
"""

from __future__ import annotations

import contextlib
import copy
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from polymake.discovery.gamma_parse import (
    GammaParseError,
    parse_decimal_str,
    parse_json_list,
    parse_kickoff,
    parse_markets_page,
    parse_page,
    parse_sports,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "gamma"

# The `after_cursor` the spike used for `events_nfl_p2.json` (README, file table). It is the
# `next_cursor` of `events_nfl_p1.json`.
NFL_P1_CURSOR = (
    "YJAmTbOFw_g_qVPL8ElbbSSXbf6cqgnwMcVDX9NfvnN7InYiOjEsImsiOiJldmVudHMiLCJvaCI6IjRmNTNjZGExOGMyYm"
    "FhMGMwMzU0YmI1ZjlhM2VjYmU1ZWQxMmFiNGQ4ZTExYmE4NzNjMmYxMTE2MTIwMmI5NDUiLCJrZXlzIjpbeyJ0Ijoic3Ry"
    "aW5nIiwidiI6IjE0NjEzNDEifV19"
)


def _text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _load(name: str) -> Any:
    return json.loads(_text(name))


def _events_of(data: Any) -> list[dict[str, Any]]:
    """Events of a fixture body: a keyset envelope, or a single event object (`event_*.json`)."""
    if isinstance(data, dict) and "events" in data:
        return cast("list[dict[str, Any]]", cast("dict[str, Any]", data)["events"])
    return [cast("dict[str, Any]", data)]


def _all_game_start_times() -> list[tuple[str, str]]:
    """(file, gameStartTime) for every market that carries one, in every curated fixture."""
    out: list[tuple[str, str]] = []
    for path in sorted(FIXTURES.glob("*.json")):
        if path.name.startswith("sports"):
            continue
        for event in _events_of(json.loads(path.read_text(encoding="utf-8"))):
            for market in cast("list[dict[str, Any]]", event.get("markets", [])):
                value = market.get("gameStartTime")
                if value is not None:
                    out.append((path.name, cast("str", value)))
    return out


# --- criterion 1: parse_json_list ---------------------------------------------------------------


def test_s4_c1_parse_json_list_yes_no() -> None:
    assert parse_json_list('["Yes", "No"]') == ("Yes", "No")


def test_s4_c1_parse_json_list_team_names() -> None:
    assert parse_json_list('["Saints", "Bengals"]') == ("Saints", "Bengals")


def test_s4_c1_parse_json_list_returns_a_tuple() -> None:
    assert isinstance(parse_json_list('["Yes", "No"]'), tuple)


def test_s4_c1_parse_json_list_empty_list() -> None:
    assert parse_json_list("[]") == ()


def test_s4_c1_parse_json_list_keeps_long_token_ids_as_exact_strings() -> None:
    # clobTokenIds from the first NFL moneyline in the fixture: 77-digit ids must not become ints.
    market = _load("events_nfl_p1.json")["events"][0]["markets"][0]
    tokens = parse_json_list(market["clobTokenIds"])
    assert len(tokens) == 2
    assert all(isinstance(t, str) and t.isdigit() and len(t) > 70 for t in tokens)
    assert json.dumps(list(tokens)) == market["clobTokenIds"]


def test_s4_c1_parse_json_list_price_strings_stay_strings() -> None:
    assert parse_json_list('["0.055", "0.945"]') == ("0.055", "0.945")


def test_s4_c1_parse_json_list_malformed_raises() -> None:
    with pytest.raises(GammaParseError):
        parse_json_list('["Yes",')


@pytest.mark.parametrize(
    "value",
    [None, ["Yes", "No"], ("Yes", "No"), 5, 0.5, b'["Yes", "No"]', {"a": "b"}],
    ids=["none", "list", "tuple", "int", "float", "bytes", "dict"],
)
def test_s4_c1_parse_json_list_non_string_raises(value: object) -> None:
    with pytest.raises(GammaParseError):
        parse_json_list(value)


@pytest.mark.parametrize(
    "text", ['{"a": 1}', '"Yes"', "null", "5"], ids=["obj", "str", "null", "int"]
)
def test_s4_c1_parse_json_list_valid_json_that_is_not_a_list_raises(text: str) -> None:
    # The return type promises tuple[str, ...], so valid JSON of another shape is an error.
    with pytest.raises(GammaParseError):
        parse_json_list(text)


def test_s4_c1_parse_json_list_empty_string_raises() -> None:
    with pytest.raises(GammaParseError):
        parse_json_list("")


def test_s4_c1_gamma_parse_error_is_a_value_error() -> None:
    assert issubclass(GammaParseError, ValueError)


# --- criteria 2 and 3: parse_kickoff happy path and empties -------------------------------------


def test_s4_c2_parse_kickoff_known_value() -> None:
    assert parse_kickoff("2026-11-29 16:15:00+00") == datetime(2026, 11, 29, 16, 15, 0, tzinfo=UTC)


def test_s4_c2_parse_kickoff_result_is_aware_with_zero_offset() -> None:
    result = parse_kickoff("2026-11-29 16:15:00+00")
    assert result is not None
    assert result.tzinfo is not None
    assert result.utcoffset() == timedelta(0)


def test_s4_c2_parse_kickoff_year_end_boundary() -> None:
    assert parse_kickoff("2026-12-31 23:59:59+00") == datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)


def test_s4_c2_parse_kickoff_midnight() -> None:
    assert parse_kickoff("2026-12-01 00:00:00+00") == datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)


def test_s4_c3_parse_kickoff_none_gives_none() -> None:
    assert parse_kickoff(None) is None


def test_s4_c3_parse_kickoff_empty_string_gives_none() -> None:
    assert parse_kickoff("") is None


# --- criterion 4: parse_kickoff rejects every other form ----------------------------------------

REJECTED_KICKOFFS = [
    "2026-11-29T16:15:00+00:00",
    "2026-11-29 16:15:00+00:00",
    "2026-11-29 16:15:00",
    "2026-11-29 16:15:00Z",
    "2026-11-29 16:15:00+01",
    "2026-11-29 16:15+00",
    "1795983220",
]


@pytest.mark.parametrize("value", REJECTED_KICKOFFS)
def test_s4_c4_parse_kickoff_rejects_non_observed_form(value: str) -> None:
    with pytest.raises(GammaParseError):
        parse_kickoff(value)


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-29T16:15:00Z",  # the form the S5 criterion 7 test uses
        "2026-11-29 16:15:00.5+00",  # fractional seconds
        " 2026-11-29 16:15:00+00",  # leading space
        "2026-11-29 16:15:00+00 ",  # trailing space
        "2026-11-29  16:15:00+00",  # two spaces
        "2026-11-29 16:15:00-00",  # sign
        "2026-11-29 16:15:00+0",  # short offset
        "2026-11-29 16:15:00+000",  # long offset
        "2026-13-45 99:00:00+00",  # right shape, not a real instant
        "2026-02-30 10:00:00+00",  # no 30 February
        "2026-11-29 24:00:00+00",  # hour 24 is not a valid time
        "not a date",
    ],
)
def test_s4_c4_parse_kickoff_rejects_near_misses_and_invalid_instants(value: str) -> None:
    with pytest.raises(GammaParseError):
        parse_kickoff(value)


@pytest.mark.parametrize(
    "value", [1795983220, 1795983220.0, datetime(2026, 11, 29, 16, 15, tzinfo=UTC)]
)
def test_s4_c4_parse_kickoff_rejects_non_string_input(value: object) -> None:
    # Only the F-K string form is accepted; epoch numbers and datetimes are not (O8).
    with pytest.raises(GammaParseError):
        parse_kickoff(value)


# --- criterion 5: sweep over every fixture ------------------------------------------------------


def test_s4_c5_sweep_has_a_meaningful_number_of_kickoffs() -> None:
    # Guards against the sweep passing vacuously if the fixtures move or the loader breaks.
    assert len(_all_game_start_times()) >= 400


def test_s4_c5_every_game_start_time_in_every_fixture_parses() -> None:
    failures: list[tuple[str, str]] = []
    for name, value in _all_game_start_times():
        try:
            parsed = parse_kickoff(value)
        except GammaParseError:
            failures.append((name, value))
            continue
        # Independent oracle: the documented fixed-width form, read without parse_kickoff.
        expected = datetime.strptime(value, "%Y-%m-%d %H:%M:%S+00").replace(tzinfo=UTC)
        if parsed is None or parsed != expected or parsed.utcoffset() != timedelta(0):
            failures.append((name, value))
    assert failures == []


def test_s4_c5_sweep_covers_open_closed_and_companion_fixtures() -> None:
    names = {name for name, _ in _all_game_start_times()}
    assert {"events_nfl_p1.json", "events_nba_p1.json", "events_epl_p1.json"} <= names
    assert {"closed_nba.json", "closed_nfl.json", "closed_epl.json"} <= names
    assert any(n.startswith("companions_") for n in names)
    assert any(n.startswith("event_") for n in names)


# --- criterion 6: parse_decimal_str -------------------------------------------------------------


def test_s4_c6_parse_decimal_str_exact_value() -> None:
    result = parse_decimal_str("186869.14618")
    assert result == Decimal("186869.14618")
    assert isinstance(result, Decimal)


def test_s4_c6_parse_decimal_str_is_not_float_rounded() -> None:
    result = parse_decimal_str("0.0405")
    assert result is not None
    assert result.as_tuple() == Decimal("0.0405").as_tuple()


def test_s4_c6_parse_decimal_str_keeps_trailing_zeros() -> None:
    result = parse_decimal_str("1.10")
    assert result is not None
    assert str(result) == "1.10"


def test_s4_c6_parse_decimal_str_fixture_liquidity() -> None:
    market = _load("events_nfl_p1.json")["events"][0]["markets"][0]
    assert parse_decimal_str(market["liquidity"]) == Decimal("515093.572")


@pytest.mark.parametrize("value", [0.1, 515093.572, 0.0])
def test_s4_c6_parse_decimal_str_float_gives_none(value: float) -> None:
    assert parse_decimal_str(value) is None


def test_s4_c6_parse_decimal_str_none_gives_none() -> None:
    assert parse_decimal_str(None) is None


@pytest.mark.parametrize("value", ["abc", "", " ", "1,5", "1.2.3", "0x10"])
def test_s4_c6_parse_decimal_str_non_numeric_string_gives_none(value: str) -> None:
    assert parse_decimal_str(value) is None


@pytest.mark.parametrize("value", ["NaN", "nan", "Infinity", "-Infinity", "sNaN"])
def test_s4_c6_parse_decimal_str_non_finite_gives_none(value: str) -> None:
    # Decimal() accepts these, but they are never a valid price or size.
    assert parse_decimal_str(value) is None


# --- criterion 7: parse_page --------------------------------------------------------------------


def test_s4_c7_parse_page_nfl_p1_items_and_cursor() -> None:
    page = parse_page(_text("events_nfl_p1.json"))
    assert list(page.items) == _load("events_nfl_p1.json")["events"]
    assert page.next_cursor == NFL_P1_CURSOR


def test_s4_c7_parse_page_items_is_a_tuple_of_mappings() -> None:
    page = parse_page(_text("events_nfl_p1.json"))
    assert isinstance(page.items, tuple)
    assert len(page.items) == 7


def test_s4_c7_parse_page_nfl_p2_cursor_key_absent_gives_none() -> None:
    assert "next_cursor" not in _load("events_nfl_p2.json")  # F-PAGE: the key is absent
    page = parse_page(_text("events_nfl_p2.json"))
    assert page.next_cursor is None
    assert list(page.items) == _load("events_nfl_p2.json")["events"]


@pytest.mark.parametrize("cursor", [None, ""], ids=["null", "empty"])
def test_s4_c7_parse_page_null_or_empty_cursor_gives_none(cursor: str | None) -> None:
    text = json.dumps({"events": [{"id": "1"}], "next_cursor": cursor})
    assert parse_page(text).next_cursor is None


def test_s4_c7_parse_page_opaque_cursor_is_returned_verbatim() -> None:
    text = json.dumps({"events": [], "next_cursor": "abc=="})
    assert parse_page(text).next_cursor == "abc=="


def test_s4_c7_parse_page_empty_listing() -> None:
    page = parse_page(_text("events_sea_p1.json"))
    assert page.items == ()
    assert page.next_cursor is None


def test_s4_c7_parse_page_companions_have_no_cursor() -> None:
    page = parse_page(_text("companions_nfl-no-cin-2026-11-29.json"))
    assert len(page.items) == 2
    assert page.next_cursor is None


@pytest.mark.parametrize(
    "name",
    sorted(
        p.name
        for pattern in ("events_*.json", "closed_*.json", "companions_*.json")
        for p in FIXTURES.glob(pattern)
    ),
)
def test_s4_c7_parse_page_every_listing_fixture(name: str) -> None:
    page = parse_page(_text(name))
    assert list(page.items) == _load(name)["events"]
    expected_cursor = _load(name).get("next_cursor") or None
    assert page.next_cursor == expected_cursor


def test_s4_c7_parse_page_without_events_key_raises() -> None:
    with pytest.raises(GammaParseError):
        parse_page('{"next_cursor": "abc"}')


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        '{"events": [',
        "[]",
        "null",
        '"events"',
        '{"events": null}',
        '{"events": {}}',
    ],
    ids=[
        "empty",
        "garbage",
        "truncated",
        "bare-list",
        "null",
        "string",
        "events-null",
        "events-dict",
    ],
)
def test_s4_c7_parse_page_bad_input_raises(text: str) -> None:
    with pytest.raises(GammaParseError):
        parse_page(text)


# --- criterion 8: parse_sports ------------------------------------------------------------------


def test_s4_c8_parse_sports_main_leagues() -> None:
    sports = parse_sports(_text("sports.json"))
    assert sports["nba"] == 745
    assert sports["nfl"] == 450
    assert sports["epl"] == 306


def test_s4_c8_parse_sports_every_row_maps_sport_to_primary_tag_id() -> None:
    rows = _load("sports.json")
    sports = parse_sports(_text("sports.json"))
    assert dict(sports) == {row["sport"]: row["primaryTagId"] for row in rows}
    assert {"nba", "nfl", "epl", "lal", "bun", "sea", "fl1", "ucl", "ufl"} == set(sports)
    assert all(type(v) is int for v in sports.values())


@pytest.mark.parametrize("text", ["", "not json", "{}", '{"sports": []}', "null"])
def test_s4_c8_parse_sports_bad_input_raises(text: str) -> None:
    with pytest.raises(GammaParseError):
        parse_sports(text)


# --- criterion 9: purity ------------------------------------------------------------------------


def test_s4_c9_functions_are_deterministic() -> None:
    nfl = _text("events_nfl_p1.json")
    assert parse_page(nfl) == parse_page(nfl)
    assert parse_sports(_text("sports.json")) == parse_sports(_text("sports.json"))
    assert parse_json_list('["Yes", "No"]') == parse_json_list('["Yes", "No"]')
    assert parse_kickoff("2026-11-29 16:15:00+00") == parse_kickoff("2026-11-29 16:15:00+00")
    assert parse_decimal_str("0.5") == parse_decimal_str("0.5")


def test_s4_c9_parse_page_result_does_not_alias_across_calls() -> None:
    nfl = _text("events_nfl_p1.json")
    first = parse_page(nfl)
    snapshot = copy.deepcopy([dict(item) for item in first.items])
    # Mutating the first result's item (if the type allows it) must not leak into a second parse.
    with contextlib.suppress(TypeError):  # a read-only mapping is fine too
        cast("dict[str, Any]", first.items[0])["__probe__"] = 1
    second = parse_page(nfl)
    assert [dict(item) for item in second.items] == snapshot


def test_s4_c9_inputs_are_not_mutated() -> None:
    # Strings are immutable; the check is that fixture dicts handed to the helpers are untouched.
    market = copy.deepcopy(_load("events_nfl_p1.json")["events"][0]["markets"][0])
    before = copy.deepcopy(market)
    parse_json_list(market["outcomes"])
    parse_json_list(market["outcomePrices"])
    parse_json_list(market["clobTokenIds"])
    parse_kickoff(market["gameStartTime"])
    parse_decimal_str(market["liquidity"])
    assert market == before


# --- review follow-up: parse_sports is not all-or-nothing --------------------------------------


def _sports_text(rows: list[Any]) -> str:
    return json.dumps(rows)


GOOD_ROW: dict[str, Any] = {"sport": "nba", "primaryTagId": 745}


@pytest.mark.parametrize(
    "bad_row",
    [
        {"primaryTagId": 1},
        {"sport": "", "primaryTagId": 1},
        {"sport": None, "primaryTagId": 1},
        {"sport": 5, "primaryTagId": 1},
        {"sport": "x"},
        {"sport": "x", "primaryTagId": None},
        {"sport": "x", "primaryTagId": "745"},
        {"sport": "x", "primaryTagId": 745.0},
        {"sport": "x", "primaryTagId": True},
        {"sport": "x", "primaryTagId": False},
        5,
        "nba",
        None,
        [],
        [GOOD_ROW],
    ],
    ids=[
        "no-sport",
        "empty-sport",
        "null-sport",
        "int-sport",
        "no-tag",
        "null-tag",
        "str-tag",
        "float-tag",
        "true-tag",
        "false-tag",
        "int-row",
        "str-row",
        "null-row",
        "empty-list-row",
        "list-row",
    ],
)
def test_s4_c8_parse_sports_skips_a_malformed_row_and_keeps_the_rest(bad_row: object) -> None:
    text = _sports_text([bad_row, {"sport": "nfl", "primaryTagId": 450}, GOOD_ROW])
    assert dict(parse_sports(text)) == {"nfl": 450, "nba": 745}


def test_s4_c8_parse_sports_duplicate_code_keeps_the_first() -> None:
    text = _sports_text(
        [GOOD_ROW, {"sport": "nba", "primaryTagId": 999}, {"sport": "nfl", "primaryTagId": 450}]
    )
    assert dict(parse_sports(text)) == {"nba": 745, "nfl": 450}


def test_s4_c8_parse_sports_all_rows_bad_gives_empty_mapping() -> None:
    assert dict(parse_sports(_sports_text([5, {"sport": ""}]))) == {}


def test_s4_c8_parse_sports_empty_array_gives_empty_mapping() -> None:
    assert dict(parse_sports("[]")) == {}


@pytest.mark.parametrize("text", ["", "not json", "[", '{"sport": "nba"}', '"nba"', "5"])
def test_s4_c8_parse_sports_non_json_or_non_list_body_still_raises(text: str) -> None:
    with pytest.raises(GammaParseError):
        parse_sports(text)


# --- review follow-up: parse_page skips bad items and counts them ------------------------------


def test_s4_c7_parse_page_skips_non_object_items_and_counts_them() -> None:
    good = {"id": "1", "slug": "a"}
    text = json.dumps({"events": [good, 5, None, "x", [], {"id": "2"}], "next_cursor": "abc"})
    page = parse_page(text)
    assert list(page.items) == [good, {"id": "2"}]
    assert page.skipped == 4
    assert page.next_cursor == "abc"  # one bad event does not lose the page or its cursor


def test_s4_c7_parse_page_skipped_defaults_to_zero() -> None:
    assert parse_page(_text("events_nfl_p1.json")).skipped == 0
    assert parse_page('{"events": []}').skipped == 0


@pytest.mark.parametrize("name", ["events_nfl_p1.json", "events_epl_p2.json", "closed_nba.json"])
def test_s4_c7_parse_page_real_fixtures_skip_nothing(name: str) -> None:
    page = parse_page(_text(name))
    assert page.skipped == 0
    assert len(page.items) == len(_load(name)["events"])


def test_s4_c7_parse_page_all_items_bad_gives_empty_items() -> None:
    page = parse_page('{"events": [1, 2, 3]}')
    assert page.items == ()
    assert page.skipped == 3


def test_s4_c7_parse_page_events_missing_or_not_a_list_still_raises() -> None:
    for text in (
        '{"next_cursor": "a"}',
        '{"events": 5}',
        '{"events": {"a": 1}}',
        '{"events": "x"}',
    ):
        with pytest.raises(GammaParseError):
            parse_page(text)


# --- review follow-up: parse_decimal_str rejects underscores and padding -----------------------


@pytest.mark.parametrize("value", ["1_000", "1_0.5", " 1", "1 ", "\t1", "1\n"])
def test_s4_c6_parse_decimal_str_rejects_underscores_and_whitespace(value: str) -> None:
    assert parse_decimal_str(value) is None


# --- F-ID: parse_markets_page ---------------------------------------------------------------------


def test_fid_parse_markets_page_returns_the_market_dicts() -> None:
    items = parse_markets_page(_text("markets_by_id.json"))
    assert isinstance(items, tuple)
    assert list(items) == _load("markets_by_id.json")["markets"]
    assert [m["id"] for m in items] == [
        "7008995",
        "7086116",
        "7375146",
        "7375152",
        "7466321",
        "7466323",
    ]


def test_fid_parse_markets_page_ignores_next_cursor() -> None:
    items = parse_markets_page(_text("markets_by_id_paged.json"))
    assert [m["id"] for m in items] == ["7008995", "7086116"]


def test_fid_parse_markets_page_empty_list() -> None:
    assert parse_markets_page('{"markets": []}') == ()


@pytest.mark.parametrize(
    "body",
    [
        "[]",
        "[{}]",
        "{}",
        '{"events": []}',
        '{"markets": null}',
        '{"markets": {}}',
        '{"markets": "[]"}',
        '{"error": "bad id", "type": "validation"}',
        "null",
        "",
        "not json",
    ],
)
def test_fid_parse_markets_page_rejects_other_bodies(body: str) -> None:
    with pytest.raises(GammaParseError):
        parse_markets_page(body)
