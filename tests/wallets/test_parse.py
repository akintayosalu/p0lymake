"""Plan: docs/plans/phase2-wallets.md step S4 (pure Data API parsing and slug tags).

Fixtures: tests/fixtures/data_api/ (recorded; see its README). Terminal pages, the 1970
``end_date`` row and the ``last_event_at`` 0 row are synthetic, built from recorded rows.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from polymake.events.primitives import Side
from polymake.wallets.parse import (
    DataApiParseError,
    game_of,
    is_lost,
    league_of,
    parse_leaderboard,
    parse_page,
    parse_position,
    parse_trade,
)

FIXTURES = Path(__file__).parents[1] / "fixtures"
DATA_API = FIXTURES / "data_api"


def _text(name: str) -> str:
    return (DATA_API / name).read_text()


def _raw(name: str) -> dict[str, Any]:
    out = json.loads(_text(name), parse_float=Decimal)
    assert isinstance(out, dict)
    return cast("dict[str, Any]", out)


def _row(name: str, i: int = 0) -> dict[str, Any]:
    return _raw(name)["data"][i]


def test_closed_sample_row_parses_exactly() -> None:
    p = parse_position(_row("v2_positions_closed_sample.json"), run="CLOSED")
    assert p.run == "CLOSED"
    assert p.avg_price == Decimal("0.47")
    assert p.total_size == Decimal("184204.98")
    assert p.realized_pnl == Decimal("34998.8368")
    assert p.last_event_at == datetime.fromtimestamp(1783372636, UTC)
    assert p.last_event_at.tzinfo is not None
    assert p.end_date == date(2026, 7, 6)
    assert p.event_slug == "fifwc-prt-esp-2026-07-06-more-markets"
    assert not is_lost(p)


def test_closed_cost_basis_is_avg_price_times_size() -> None:
    # Exact to 4 dp on the sample row. The API truncates avg_price and the percentage to 4 dp,
    # so on other rows pin the formula in price space: the avg_price implied by
    # realized_pnl / (pct / 100 * total_size) is within 0.0001 of the reported avg_price.
    sample = _row("v2_positions_closed_sample.json")
    sp = parse_position(sample, run="CLOSED")
    pct = sp.realized_pnl / (sp.avg_price * sp.total_size) * 100
    assert pct.quantize(Decimal("0.0001")) == sample["percent_realized_pnl"]

    for row in _raw("v2_positions_closed_p1.json")["data"]:
        p = parse_position(row, run="CLOSED")
        implied = p.realized_pnl / (row["percent_realized_pnl"] / 100 * p.total_size)
        assert abs(implied - p.avg_price) <= Decimal("0.0001")


def test_unredeemed_lost_row_takes_run_from_caller_not_status() -> None:
    row = _row("v2_positions_redeemable_lost.json")
    assert row["status"] == "REDEEMABLE"
    p = parse_position(row, run="REDEEMABLE_LOST")
    assert p.run == "REDEEMABLE_LOST"
    assert p.current_price == 0
    assert is_lost(p)
    assert p.total_pnl < 0
    expected = -(row["entry_cost_usdc"] + row["entry_fees_usdc"])
    assert abs(p.total_pnl - expected) < Decimal("0.005")

    same = [r for r in _raw("v2_positions_redeemable.json")["data"] if r["token_id"] == p.token_id]
    assert len(same) == 1
    assert is_lost(parse_position(same[0], run="REDEEMABLE"))


def test_end_date_sentinel_becomes_none() -> None:
    row = dict(_row("v2_positions_closed_sample.json"))
    row["end_date"] = "1970-01-01"
    assert parse_position(row, run="CLOSED").end_date is None


def test_row_without_native_state_is_rejected_not_mapped_to_1970() -> None:
    # Plan is silent on last_event_at == 0 ("no native state"); decided here: parse_position
    # refuses it with DataApiParseError so it can never become a 1970 timestamp. The caller
    # (S6) skips and counts such rows.
    row = dict(_row("v2_positions_closed_sample.json"))
    row["last_event_at"] = 0
    with pytest.raises(DataApiParseError):
        parse_position(row, run="CLOSED")


@pytest.mark.parametrize("epoch", [1797393917000, 10**30])
def test_implausible_epoch_is_rejected(epoch: int) -> None:
    row = dict(_row("v2_positions_closed_sample.json"))
    row["last_event_at"] = epoch
    with pytest.raises(DataApiParseError):
        parse_position(row, run="CLOSED")


def test_paging_yields_both_pages_and_their_cursors() -> None:
    raw1, raw2 = _raw("v2_positions_closed_p1.json"), _raw("v2_positions_closed_p2.json")
    p1 = parse_page(_text("v2_positions_closed_p1.json"))
    p2 = parse_page(_text("v2_positions_closed_p2.json"))
    assert [r["token_id"] for r in p1.rows + p2.rows] == [
        r["token_id"] for r in raw1["data"] + raw2["data"]
    ]
    assert p1.next_cursor == raw1["pagination"]["next_cursor"] is not None
    assert p2.next_cursor == raw2["pagination"]["next_cursor"] is not None


@pytest.mark.parametrize(
    "pagination",
    [
        {"has_more": False, "next_cursor": "stale"},
        {"has_more": True, "next_cursor": ""},
        {"has_more": True, "next_cursor": None},
    ],
)
def test_synthetic_terminal_page_has_no_cursor(pagination: dict[str, Any]) -> None:
    page = parse_page(json.dumps({"data": [], "pagination": pagination}))
    assert page.rows == []
    assert page.next_cursor is None


def test_cursor_without_has_more_is_followed() -> None:
    page = parse_page(json.dumps({"data": [], "pagination": {"next_cursor": "x"}}))
    assert page.next_cursor == "x"


@pytest.mark.parametrize("pagination", [None, "x", [1]])
def test_missing_or_malformed_pagination_raises(pagination: Any) -> None:
    body: dict[str, Any] = {"data": []}
    if pagination is not None:
        body["pagination"] = pagination
    with pytest.raises(DataApiParseError):
        parse_page(json.dumps(body))


def test_leaderboard_lowercases_wallets_in_rank_order() -> None:
    raw = _raw("v2_leaderboard_sports_p1.json")
    wallets, cursor = parse_leaderboard(_text("v2_leaderboard_sports_p1.json"))
    assert wallets == [r["user_id"].lower() for r in sorted(raw["data"], key=lambda r: r["rank"])]
    assert cursor == raw["pagination"]["next_cursor"]

    upper = json.dumps(
        {"data": [{"rank": 1, "user_id": "0x" + "AB" * 20}], "pagination": {"has_more": False}}
    )
    assert parse_leaderboard(upper) == (["0x" + "ab" * 20], None)


@pytest.mark.parametrize("user_id", ["0xnope", "0x" + "ab" * 19, "ab" * 20])
def test_leaderboard_rejects_malformed_wallet(user_id: str) -> None:
    body = {"data": [{"rank": 1, "user_id": user_id}], "pagination": {"has_more": False}}
    with pytest.raises(DataApiParseError):
        parse_leaderboard(json.dumps(body))


@pytest.mark.parametrize("text", ['{"error": "rate_limited"}', "<html>502</html>", "", "[1, 2]"])
def test_bad_envelope_raises(text: str) -> None:
    with pytest.raises(DataApiParseError):
        parse_page(text)


def test_position_row_missing_token_id_raises() -> None:
    row = dict(_row("v2_positions_closed_sample.json"))
    del row["token_id"]
    with pytest.raises(DataApiParseError):
        parse_position(row, run="CLOSED")


def test_trade_row_parses_exactly() -> None:
    row = _row("v2_trades_sample.json")
    t = parse_trade(row)
    assert t.price == row["price"] == Decimal("0.999")
    assert t.size == Decimal("183.38")
    assert t.at == datetime.fromtimestamp(1797393917, UTC)
    assert t.side == Side.SELL
    assert t.outcome_index == 0
    assert t.event_slug == "nba-sas-cle-2026-12-15"
    assert t.tx_hash == row["transaction_hash"]


@pytest.mark.parametrize(
    ("slug", "league", "game"),
    [
        ("nba-sas-cle-2026-12-15", "nba", "nba-sas-cle-2026-12-15"),
        ("nfl-ne-sea-2026-12-14", "nfl", "nfl-ne-sea-2026-12-14"),
        ("bun-dor-b04-2026-11-29", "bun", "bun-dor-b04-2026-11-29"),
        ("uslc-bro-bir-08-08", "uslc", "uslc-bro-bir-08-08"),
        ("epl-ars-che-2026-09-06-player-props", "epl", "epl-ars-che-2026-09-06"),
        (
            "fifwc-prt-esp-2026-07-06-more-markets",
            "fifwc",
            "fifwc-prt-esp-2026-07-06",
        ),
        (
            "bun-dor-b04-2026-11-29-total-corners",
            "bun",
            "bun-dor-b04-2026-11-29",
        ),
        ("la-liga-winner-114", None, None),
        ("will-x-win-2026", None, None),
        ("next-ceo-of-nvidia", None, None),
        ("", None, None),
    ],
)
def test_league_and_game_tags(slug: str, league: str | None, game: str | None) -> None:
    assert league_of(slug) == league
    assert game_of(slug) == game


def test_recorded_position_slugs_tag_to_their_league() -> None:
    rows = _raw("v2_positions_closed_nongame.json")["data"]
    assert league_of(rows[0]["event_slug"]) is None
    assert game_of(rows[0]["event_slug"]) is None
    for r in rows[1:]:
        assert league_of(r["event_slug"]) == "nba"
        assert game_of(r["event_slug"]) == "nba-dal-uta-2026-11-22"


@pytest.mark.parametrize("code", ["bun", "epl", "fl1", "lal", "nba", "nfl"])
def test_gamma_game_slugs_tag_to_their_league(code: str) -> None:
    events = json.loads((FIXTURES / "gamma" / f"events_{code}_p1.json").read_text())["events"]
    games = [e["slug"] for e in events if e["slug"].startswith(f"{code}-")]
    assert games
    for slug in games:
        assert league_of(slug) == code
        assert (game_of(slug) or "").startswith(f"{code}-")


# --- market and outcome names ------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "i", "title", "outcome"),
    [
        ("v2_positions_closed_p1.json", 2, "Spurs vs. Cavaliers: O/U 226.5", "Over"),
        ("v2_trades_user_p1.json", 0, "Nuggets vs. Trail Blazers: O/U 235.5", "Over"),
    ],
)
def test_recorded_rows_carry_title_and_outcome(name: str, i: int, title: str, outcome: str) -> None:
    row = _row(name, i)
    got = parse_trade(row) if "trades" in name else parse_position(row, run="CLOSED")
    assert (got.title, got.outcome) == (title, outcome)


@pytest.mark.parametrize("blank", ["", "  ", None, "missing", 0, []])
@pytest.mark.parametrize("name", ["v2_positions_closed_p1.json", "v2_trades_user_p1.json"])
def test_blank_missing_or_non_string_names_map_to_none(name: str, blank: object) -> None:
    row = dict(_row(name))
    for key in ("title", "outcome"):
        if blank == "missing":
            del row[key]
        else:
            row[key] = blank
    got = parse_trade(row) if "trades" in name else parse_position(row, run="CLOSED")
    assert (got.title, got.outcome) == (None, None)
