"""S6: TokenBook, check, diff_levels and DriftBackstop (plan S6, MD6/MD7, W-ABS, W-SENTINEL).

Assumed interface (the plan leaves it open; see the tester report):
- ``TokenBook()``; ``apply_snapshot(bids, asks)`` takes sequences of ``PriceLevel``
  (``polymake.events``); ``diff_levels`` likewise.
- ``apply_changes(changes)`` takes ``LevelChange`` events (side, price, size); it returns ``NoBase``
  (an instance of the ``NoBase`` class) before any snapshot.
- ``levels()`` returns ``(bids_ascending, asks_descending)``, each a tuple of ``(price, size)``.
- ``check`` results are the classes ``Match``, ``Mismatch(ours, theirs)``, ``Crossed``, ``NoBase``;
  ``ours`` and ``theirs`` are ``(best_bid | None, best_ask | None)``.
- ``DriftBackstop(drift_backstop: timedelta)`` with ``observe``, ``on_snapshot``, ``due``,
  ``clear``, ``last_kind`` (the result class), ``mismatch_count`` and ``crossed_count``.
Fixtures are parsed here with ``json`` because the S4 parser does not exist yet.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from polymake.events import LevelChange, PriceLevel, Side
from polymake.marketdata import book as book_module
from polymake.marketdata.book import (
    Crossed,
    DriftBackstop,
    Match,
    Mismatch,
    NoBase,
    TokenBook,
    check,
    diff_levels,
)

D = Decimal
T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
FIX = Path(__file__).parent.parent / "fixtures" / "clob_ws"

HEAT = "59490342765540652472651479540315795977047738195355152963363673935979337300804"
CAVS = "63086340633867374166296916716767345159121388286341018941116828465599669741959"
GIANTS = "85707502932316665257926047250475908015436839213639451335445166874059567321653"
LEVERKUSEN_YES = "28905955248207361532527910514886409095587733021941745027636953076679914830607"
TEXANS_SPREAD = "98183207993075299737182540018638042710800649111854536341520948993430932399078"
SAINTS = "33678801969154878003190296564319238736095593651188085158434507652744413459026"
TOULOUSE_OVER = "6270573028079045942054954077592444362976286307206176856205152355119320230059"
TOULOUSE_UNDER = "95948528752652559674013055290035455600465120034590562505246042926051993810166"


def lv(*pairs: tuple[str, str]) -> list[PriceLevel]:
    return [PriceLevel(price=D(p), size=D(s)) for p, s in pairs]


def chg(side: Side, price: str, size: str) -> LevelChange:
    return LevelChange(side=side, price=D(price), size=D(size))


def snap(bids: Sequence[tuple[str, str]] = (), asks: Sequence[tuple[str, str]] = ()) -> TokenBook:
    b = TokenBook()
    b.apply_snapshot(lv(*bids), lv(*asks))
    return b


# --- fixture replay helpers --------------------------------------------------------------


def _levels(raw: list[dict[str, str]]) -> list[PriceLevel]:
    return [PriceLevel(price=D(x["price"]), size=D(x["size"])) for x in raw]


def _opt(v: str | None) -> Decimal | None:
    return None if v is None else D(v)


def events(name: str) -> Iterator[tuple[str, Any]]:
    """Yield ('snap', (token, bids, asks)) and ('delta', (token, change, best_bid, best_ask))."""
    for line in (FIX / name).read_text().splitlines():
        row = json.loads(line)
        if row["dir"] != "recv" or row["data"] in ("PONG", "PING"):
            continue
        data: Any = json.loads(row["data"])
        msgs: list[Any] = cast("list[Any]", data) if isinstance(data, list) else [data]
        for msg in msgs:
            et = msg.get("event_type")
            if "bids" in msg and "asks" in msg and msg.get("event_type", "book") == "book":
                yield "snap", (msg["asset_id"], _levels(msg["bids"]), _levels(msg["asks"]))
            elif et == "price_change":
                entries: list[Any] = msg["price_changes"]
                for e in entries:
                    c = chg(Side(e["side"]), e["price"], e["size"])
                    yield (
                        "delta",
                        (e["asset_id"], c, _opt(e.get("best_bid")), _opt(e.get("best_ask"))),
                    )


def replay(name: str) -> tuple[dict[str, TokenBook], list[tuple[str, Any]]]:
    """Replay a fixture; return the books and (token, check result) for each delta with a base."""
    books: dict[str, TokenBook] = {}
    results: list[tuple[str, Any]] = []
    for kind, v in events(name):
        if kind == "snap":
            books.setdefault(v[0], TokenBook()).apply_snapshot(v[1], v[2])
        else:
            token, change, bb, ba = v
            b = books.get(token)
            if b is None:
                continue
            b.apply_changes([change])
            results.append((token, check(b, bb, ba)))
    return books, results


# --- 1, 2: snapshot ----------------------------------------------------------------------


def test_snapshot_best_levels() -> None:
    b = snap(bids=[("0.08", "100"), ("0.09", "250")], asks=[("0.99", "80"), ("0.98", "40")])
    assert b.best_bid() == D("0.09")
    assert b.best_ask() == D("0.98")


def test_bids_only_snapshot_has_no_ask() -> None:
    b = snap(bids=[("0.40", "10")])
    assert b.best_bid() == D("0.40")
    assert b.best_ask() is None


def test_empty_snapshot_has_no_best_either_side() -> None:
    b = snap()
    assert b.best_bid() is None
    assert b.best_ask() is None


def test_best_is_by_value_not_by_input_order() -> None:
    b = snap(
        bids=[("0.30", "1"), ("0.10", "1"), ("0.20", "1")], asks=[("0.50", "1"), ("0.70", "1")]
    )
    assert b.best_bid() == D("0.30")
    assert b.best_ask() == D("0.50")


# --- 3: absolute sizes --------------------------------------------------------------------


def test_change_sets_absolute_size_not_added() -> None:
    b = snap(bids=[("0.50", "100")])
    b.apply_changes([chg(Side.BUY, "0.50", "30")])
    assert b.levels()[0] == ((D("0.50"), D("30")),)


def test_change_to_zero_removes_level() -> None:
    b = snap(bids=[("0.50", "100"), ("0.40", "5")])
    b.apply_changes([chg(Side.BUY, "0.50", "0")])
    assert b.best_bid() == D("0.40")


def test_removing_missing_level_is_a_noop() -> None:
    b = snap(bids=[("0.50", "100")], asks=[("0.80", "10")])
    before = b.levels()
    b.apply_changes([chg(Side.SELL, "0.70", "0")])
    assert b.levels() == before


def test_change_creates_new_level() -> None:
    b = snap(bids=[("0.50", "100")])
    b.apply_changes([chg(Side.BUY, "0.55", "7"), chg(Side.SELL, "0.60", "9")])
    assert b.best_bid() == D("0.55")
    assert b.best_ask() == D("0.60")


def test_changes_apply_in_order_within_one_call() -> None:
    b = snap(bids=[("0.50", "100")])
    b.apply_changes([chg(Side.BUY, "0.50", "0"), chg(Side.BUY, "0.50", "12")])
    assert b.levels()[0] == ((D("0.50"), D("12")),)


def test_same_change_twice_is_idempotent() -> None:
    b = snap(bids=[("0.50", "100")])
    b.apply_changes([chg(Side.BUY, "0.50", "30")])
    b.apply_changes([chg(Side.BUY, "0.50", "30")])
    assert b.levels()[0] == ((D("0.50"), D("30")),)


def test_price_with_different_exponent_is_the_same_level() -> None:
    b = snap(bids=[("0.5", "100")])
    b.apply_changes([chg(Side.BUY, "0.50", "30")])
    bids, _ = b.levels()
    assert len(bids) == 1
    assert bids[0][1] == D("30")


def test_buy_and_sell_at_same_price_are_separate_sides() -> None:
    b = snap(bids=[("0.40", "1")], asks=[("0.60", "2")])
    b.apply_changes([chg(Side.SELL, "0.40", "5")])
    assert b.best_bid() == D("0.40")
    assert b.best_ask() == D("0.40")


# --- 4: second snapshot replaces ----------------------------------------------------------


def test_second_snapshot_drops_levels_not_in_it() -> None:
    b = snap(bids=[("0.10", "1"), ("0.20", "2")], asks=[("0.80", "1"), ("0.90", "1")])
    b.apply_snapshot(lv(("0.20", "3")), [])
    bids, asks = b.levels()
    assert bids == ((D("0.20"), D("3")),)
    assert asks == ()
    assert b.best_ask() is None


# --- 5: no base ---------------------------------------------------------------------------


def test_changes_before_snapshot_return_nobase_and_keep_book_empty() -> None:
    b = TokenBook()
    r = b.apply_changes([chg(Side.BUY, "0.50", "30")])
    assert isinstance(r, NoBase)
    assert b.best_bid() is None
    assert b.best_ask() is None
    assert b.levels() == ((), ())


def test_check_without_base_is_nobase() -> None:
    assert isinstance(check(TokenBook(), D("0.5"), D("0.6")), NoBase)


def test_changes_before_snapshot_do_not_leak_into_later_snapshot() -> None:
    b = TokenBook()
    b.apply_changes([chg(Side.BUY, "0.50", "30")])
    b.apply_snapshot(lv(("0.10", "1")), [])
    assert b.levels() == (((D("0.10"), D("1")),), ())


def test_empty_snapshot_is_a_base() -> None:
    b = snap()
    r = b.apply_changes([chg(Side.BUY, "0.50", "30")])
    assert not isinstance(r, NoBase)
    assert b.best_bid() == D("0.50")
    assert not isinstance(check(b, D("0.50"), None), NoBase)


# --- 6: check -----------------------------------------------------------------------------


def test_check_match() -> None:
    b = snap(bids=[("0.24", "1"), ("0.25", "1")], asks=[("0.26", "1"), ("0.30", "1")])
    assert isinstance(check(b, D("0.25"), D("0.26")), Match)


def test_check_match_ignores_decimal_exponent() -> None:
    b = snap(bids=[("0.25", "1")], asks=[("0.3", "1")])
    assert isinstance(check(b, D("0.250"), D("0.30")), Match)


def test_check_mismatch_report_example() -> None:
    b = snap(bids=[("0.24", "10"), ("0.25", "10")], asks=[("0.26", "10")])
    # The report's case: BUY 0.24 x 60 leaves the model at 0.25 while the exchange says 0.24.
    r = check(b, D("0.24"), D("0.26"))
    assert r == Mismatch(ours=(D("0.25"), D("0.26")), theirs=(D("0.24"), D("0.26")))


def test_check_mismatch_on_ask_only() -> None:
    b = snap(bids=[("0.26", "1")], asks=[("0.28", "1")])
    r = check(b, D("0.26"), D("0.30"))
    assert r == Mismatch(ours=(D("0.26"), D("0.28")), theirs=(D("0.26"), D("0.30")))


def test_check_crossed() -> None:
    b = snap(bids=[("0.60", "1")], asks=[("0.55", "1")])
    assert isinstance(check(b, D("0.60"), D("0.55")), Crossed)


def test_check_locked_book_is_crossed() -> None:
    b = snap(bids=[("0.014", "1")], asks=[("0.014", "1")])
    assert isinstance(check(b, D("0.014"), D("0.014")), Crossed)


def test_check_crossed_wins_even_if_reported_differs() -> None:
    b = snap(bids=[("0.60", "1")], asks=[("0.55", "1")])
    assert isinstance(check(b, D("0.50"), D("0.55")), Crossed)


def test_one_sided_book_is_not_crossed() -> None:
    b = snap(bids=[("0.99", "1")])
    assert isinstance(check(b, D("0.99"), None), Match)


# --- 17: sentinels ------------------------------------------------------------------------


def test_sentinel_ask_one_matches_empty_ask() -> None:
    b = snap(bids=[("0.60", "1")])
    assert isinstance(check(b, D("0.60"), D("1")), Match)


def test_sentinel_bid_zero_matches_empty_bid() -> None:
    b = snap(asks=[("0.40", "1")])
    assert isinstance(check(b, D("0"), D("0.40")), Match)


def test_none_matches_empty_side_too() -> None:
    assert isinstance(check(snap(bids=[("0.6", "1")]), D("0.6"), None), Match)
    assert isinstance(check(snap(asks=[("0.4", "1")]), None, D("0.4")), Match)


def test_sentinel_with_exponent_variants_matches() -> None:
    assert isinstance(check(snap(bids=[("0.6", "1")]), D("0.6"), D("1.000")), Match)
    assert isinstance(check(snap(asks=[("0.4", "1")]), D("0.00"), D("0.4")), Match)


def test_both_sides_empty_with_both_sentinels_matches() -> None:
    assert isinstance(check(snap(), D("0"), D("1")), Match)


def test_reported_bid_zero_against_model_with_bid_is_mismatch() -> None:
    b = snap(bids=[("0.004", "5")], asks=[("0.01", "5")])
    r = check(b, D("0"), D("0.01"))
    assert r == Mismatch(ours=(D("0.004"), D("0.01")), theirs=(None, D("0.01")))


def test_reported_ask_one_against_model_with_ask_is_mismatch() -> None:
    b = snap(bids=[("0.99", "5")], asks=[("0.999", "5")])
    assert isinstance(check(b, D("0.99"), D("1")), Mismatch)


def test_real_empty_side_reported_with_a_price_is_mismatch() -> None:
    b = snap(bids=[("0.6", "1")])
    assert isinstance(check(b, D("0.6"), D("0.7")), Mismatch)


# --- diff_levels --------------------------------------------------------------------------


def test_diff_levels_identical_is_zero() -> None:
    b = snap(bids=[("0.1", "5")], asks=[("0.9", "7")])
    assert diff_levels(b, lv(("0.1", "5")), lv(("0.9", "7"))) == 0


def test_diff_levels_counts_size_difference() -> None:
    b = snap(bids=[("0.1", "5")], asks=[("0.9", "7")])
    assert diff_levels(b, lv(("0.1", "6")), lv(("0.9", "7"))) == 1


def test_diff_levels_missing_on_either_side_counts() -> None:
    b = snap(bids=[("0.1", "5"), ("0.2", "1")], asks=[("0.9", "7")])
    # 0.2 bid missing in the snapshot, 0.8 ask missing in the book, 0.9 ask differs.
    assert diff_levels(b, lv(("0.1", "5")), lv(("0.8", "1"), ("0.9", "8"))) == 3


def test_diff_levels_same_price_on_both_sides_counted_separately() -> None:
    b = snap(bids=[("0.5", "1")], asks=[("0.5", "1")])
    assert diff_levels(b, lv(("0.5", "2")), lv(("0.5", "2"))) == 2


def test_diff_levels_ignores_exponent_and_order() -> None:
    b = snap(bids=[("0.1", "5"), ("0.2", "6")])
    assert diff_levels(b, lv(("0.20", "6.0"), ("0.10", "5.00")), []) == 0


def test_diff_levels_against_empty_book() -> None:
    assert diff_levels(snap(), lv(("0.1", "5")), lv(("0.9", "7"))) == 2


# --- 7: snapshot_check.jsonl --------------------------------------------------------------


def _snapshot_pair_diff(token: str) -> tuple[int, int]:
    """Apply snap 1 and the token's deltas; return (diff vs snap 2, deltas applied)."""
    b = TokenBook()
    based = False
    applied = 0
    for kind, v in events("snapshot_check.jsonl"):
        if kind == "snap" and v[0] == token:
            if based:
                diff = diff_levels(b, v[1], v[2])
                assert isinstance(diff, int)  # the book has a base here
                return diff, applied
            b.apply_snapshot(v[1], v[2])
            based = True
        elif kind == "delta" and v[0] == token and based:
            b.apply_changes([v[1]])
            applied += 1
    raise AssertionError("second snapshot not found")


def test_snapshot_check_exact_case_has_zero_diff() -> None:
    diff, applied = _snapshot_pair_diff(GIANTS)
    assert applied > 0
    assert diff == 0


def test_snapshot_check_non_exact_case_has_one_level_diff() -> None:
    diff, applied = _snapshot_pair_diff(LEVERKUSEN_YES)
    assert applied > 0
    assert diff == 1


# --- 8: session replay --------------------------------------------------------------------


def test_session_replay_match_share_is_at_least_99_percent() -> None:
    books, results = replay("session_nba_ml.jsonl")
    assert set(books) == {HEAT, CAVS}
    assert len(results) > 1000
    matches = sum(isinstance(r, Match) for _, r in results)
    assert matches / len(results) >= 0.99
    assert not any(isinstance(r, NoBase) for _, r in results)


# --- 9: mirrored books --------------------------------------------------------------------


def test_nfl_dump_books_mirror_each_other() -> None:
    snaps = {
        t: (bids, asks)
        for kind, (t, bids, asks) in events("game_nfl_car_tb_initial_dump.jsonl")
        if kind == "snap"
    }
    assert len(snaps) == 2
    (ta, (a_bids, a_asks)), (tb, (b_bids, b_asks)) = snaps.items()
    assert ta != tb
    assert a_bids and a_asks and b_bids and b_asks
    assert {(D(1) - x.price, x.size) for x in a_bids} == {(x.price, x.size) for x in b_asks}
    assert {(D(1) - x.price, x.size) for x in b_bids} == {(x.price, x.size) for x in a_asks}


def test_replayed_books_mirror_whenever_both_tokens_match() -> None:
    books: dict[str, TokenBook] = {}
    latest: dict[str, Any] = {}
    deltas = 0
    checked = 0
    for kind, v in events("session_nba_ml.jsonl"):
        if kind == "snap":
            books.setdefault(v[0], TokenBook()).apply_snapshot(v[1], v[2])
            latest.pop(v[0], None)
            continue
        token, change, bb, ba = v
        if token not in books:
            continue
        books[token].apply_changes([change])
        latest[token] = check(books[token], bb, ba)
        deltas += 1
        if deltas % 2:  # a price_change frame has exactly one entry per token (W-PAIR)
            continue
        if not all(isinstance(latest.get(t), Match) for t in (HEAT, CAVS)):
            continue
        h, c = books[HEAT], books[CAVS]
        hb, ha, cb, ca = h.best_bid(), h.best_ask(), c.best_bid(), c.best_ask()
        assert hb == (None if ca is None else 1 - ca)
        assert ha == (None if cb is None else 1 - cb)
        checked += 1
    assert checked > 100


# --- 10: level order ----------------------------------------------------------------------


def test_levels_bids_ascending_asks_descending_after_deltas() -> None:
    b = snap(bids=[("0.30", "1"), ("0.10", "1")], asks=[("0.70", "1"), ("0.90", "1")])
    b.apply_changes(
        [
            chg(Side.BUY, "0.20", "5"),
            chg(Side.BUY, "0.40", "5"),
            chg(Side.SELL, "0.80", "5"),
            chg(Side.SELL, "0.60", "5"),
        ]
    )
    bids, asks = b.levels()
    assert [p for p, _ in bids] == [D("0.10"), D("0.20"), D("0.30"), D("0.40")]
    assert [p for p, _ in asks] == [D("0.90"), D("0.80"), D("0.70"), D("0.60")]
    assert b.best_bid() == bids[-1][0]
    assert b.best_ask() == asks[-1][0]


# --- drift replay on drift_cases.jsonl (README drift episodes, W-SENTINEL negatives) ------


def test_drift_cases_report_example_is_a_mismatch() -> None:
    _, results = replay("drift_cases.jsonl")
    want = Mismatch(ours=(D("0.25"), D("0.26")), theirs=(D("0.24"), D("0.26")))
    assert any(t == TEXANS_SPREAD and r == want for t, r in results)


def test_drift_cases_crossed_episode_is_detected() -> None:
    _, results = replay("drift_cases.jsonl")
    assert any(t == SAINTS and isinstance(r, Crossed) for t, r in results)


def test_drift_cases_replay_flags_at_least_three_distinct_tokens() -> None:
    _, results = replay("drift_cases.jsonl")
    bad = [(t, r) for t, r in results if isinstance(r, (Mismatch, Crossed))]
    assert len({t for t, _ in bad}) >= 3


def test_toulouse_sentinel_entries_give_no_mismatch() -> None:
    toulouse = {TOULOUSE_OVER, TOULOUSE_UNDER}
    _, results = replay("drift_cases.jsonl")
    mine = [(t, r) for t, r in results if t in toulouse]
    assert len(mine) > 0
    assert not [1 for _, r in mine if isinstance(r, (Mismatch, Crossed))]


def test_toulouse_sentinel_entries_actually_use_sentinels() -> None:
    # Guards the fixture: the negative test above is only meaningful if "0"/"1" are present.
    seen: set[str] = set()
    for kind, v in events("drift_cases.jsonl"):
        if kind == "delta" and v[0] in (TOULOUSE_OVER, TOULOUSE_UNDER):
            if v[2] == D(0):
                seen.add("bid0")
            if v[3] == D(1):
                seen.add("ask1")
    assert seen == {"bid0", "ask1"}


# --- 11-15: DriftBackstop -----------------------------------------------------------------

MIS = Mismatch(ours=(D("0.25"), D("0.26")), theirs=(D("0.24"), D("0.26")))
SEC = timedelta(seconds=1)
US = timedelta(microseconds=1)


def bs() -> DriftBackstop:
    return DriftBackstop(timedelta(seconds=60))


def test_backstop_is_strictly_greater_and_start_does_not_move() -> None:
    d = bs()
    d.observe(MIS, T0)
    d.observe(MIS, T0 + 10 * SEC)
    d.observe(MIS, T0 + 59 * SEC)
    assert d.mismatch_count == 3
    assert d.due(T0 + 60 * SEC) is False
    assert d.due(T0 + 60 * SEC + US) is True


def test_backstop_not_due_before_any_mismatch() -> None:
    assert bs().due(T0 + timedelta(days=1)) is False


def test_snapshot_ends_episode_and_new_mismatch_restarts_it() -> None:
    d = bs()
    d.observe(MIS, T0)
    d.on_snapshot(T0 + 30 * SEC)
    assert d.due(T0 + 61 * SEC) is False
    d.observe(MIS, T0 + 40 * SEC)
    assert d.due(T0 + 100 * SEC) is False
    assert d.due(T0 + 100 * SEC + US) is True


def test_match_ends_episode() -> None:
    d = bs()
    d.observe(MIS, T0)
    d.observe(Match(), T0 + 10 * SEC)
    assert d.due(T0 + timedelta(hours=1)) is False


def test_crossed_opens_episode_and_sets_last_kind() -> None:
    d = bs()
    d.observe(Crossed(), T0)
    assert d.due(T0 + 61 * SEC) is True
    assert d.last_kind is Crossed
    assert d.crossed_count == 1
    assert d.mismatch_count == 0


def test_last_kind_follows_latest_mismatch() -> None:
    d = bs()
    d.observe(Crossed(), T0)
    d.observe(MIS, T0 + SEC)
    assert d.last_kind is Mismatch
    assert d.crossed_count == 1
    assert d.mismatch_count == 1


def test_nobase_opens_nothing() -> None:
    d = bs()
    d.observe(NoBase(), T0)
    assert d.due(T0 + timedelta(hours=1)) is False
    assert d.mismatch_count == 0
    assert d.crossed_count == 0


def test_nobase_does_not_end_an_open_episode() -> None:
    d = bs()
    d.observe(MIS, T0)
    d.observe(NoBase(), T0 + 10 * SEC)
    assert d.due(T0 + 61 * SEC) is True


def test_clear_stops_due_until_new_mismatch() -> None:
    d = bs()
    d.observe(MIS, T0)
    d.clear()
    assert d.due(T0 + timedelta(days=1)) is False
    d.observe(MIS, T0 + 100 * SEC)
    assert d.due(T0 + 160 * SEC) is False
    assert d.due(T0 + 160 * SEC + US) is True


def test_snapshot_with_no_open_episode_is_harmless() -> None:
    d = bs()
    d.on_snapshot(T0)
    assert d.due(T0 + timedelta(hours=1)) is False


def test_backstop_uses_its_configured_duration() -> None:
    d = DriftBackstop(timedelta(seconds=5))
    d.observe(MIS, T0)
    assert d.due(T0 + 5 * SEC) is False
    assert d.due(T0 + 5 * SEC + US) is True


# --- 16: purity and independence ----------------------------------------------------------


def test_token_books_are_independent() -> None:
    a, b = snap(bids=[("0.1", "1")]), snap(bids=[("0.2", "1")])
    a.apply_changes([chg(Side.BUY, "0.3", "1")])
    assert b.best_bid() == D("0.2")
    assert a.best_bid() == D("0.3")


def test_backstops_are_independent() -> None:
    a, b = bs(), bs()
    a.observe(MIS, T0)
    assert b.due(T0 + timedelta(hours=1)) is False
    assert b.mismatch_count == 0
    b.clear()
    assert a.due(T0 + 61 * SEC) is True


def test_book_module_imports_no_io_or_other_components() -> None:
    tree = ast.parse(Path(str(book_module.__file__)).read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    banned = (
        "asyncio",
        "socket",
        "ssl",
        "time",
        "httpx",
        "websockets",
        "aiohttp",
        "requests",
        "os",
    )
    for n in names:
        assert n.split(".")[0] not in banned, n
        assert not n.startswith(("polymake.bus", "polymake.execution", "polymake.discovery")), n


def test_check_does_not_mutate_book() -> None:
    b = snap(bids=[("0.1", "1")], asks=[("0.9", "1")])
    before = b.levels()
    check(b, D("0.2"), D("0.8"))
    assert b.levels() == before


def test_snapshot_input_not_aliased() -> None:
    bids = lv(("0.1", "1"))
    b = TokenBook()
    b.apply_snapshot(bids, [])
    bids.append(PriceLevel(price=D("0.5"), size=D("1")))
    assert b.best_bid() == D("0.1")


# --- review round: validated levels, NoBase diff, zero-size snapshot level, backstop guards ---


def test_out_of_range_levels_cannot_be_constructed() -> None:
    with pytest.raises(ValidationError):
        PriceLevel(price=D("0.5"), size=D("-1"))
    with pytest.raises(ValidationError):
        PriceLevel(price=D("1.5"), size=D("1"))
    with pytest.raises(ValidationError):
        PriceLevel(price=D("-0.1"), size=D("1"))


def test_diff_levels_without_base_is_nobase() -> None:
    r = diff_levels(TokenBook(), lv(("0.1", "5")), lv(("0.9", "7")))
    assert isinstance(r, NoBase)


def test_snapshot_drops_zero_size_levels() -> None:
    b = snap(bids=[("0.5", "0"), ("0.4", "1")], asks=[("0.6", "0")])
    assert b.best_bid() == D("0.4")
    assert b.best_ask() is None
    assert b.levels() == (((D("0.4"), D("1")),), ())


@pytest.mark.parametrize("dur", [timedelta(0), timedelta(seconds=-1)])
def test_backstop_rejects_non_positive_duration(dur: timedelta) -> None:
    with pytest.raises(ValueError):
        DriftBackstop(dur)


def test_backstop_rejects_naive_datetimes() -> None:
    naive = datetime(2026, 11, 30, 12, 0)  # noqa: DTZ001
    d = bs()
    with pytest.raises(ValueError):
        d.observe(MIS, naive)
    with pytest.raises(ValueError):
        d.on_snapshot(naive)
    with pytest.raises(ValueError):
        d.due(naive)


def test_counters_and_last_kind_survive_clear_and_snapshot() -> None:
    d = bs()
    d.observe(MIS, T0)
    d.observe(Crossed(), T0 + SEC)
    d.clear()
    d.on_snapshot(T0 + 2 * SEC)
    assert d.mismatch_count == 1
    assert d.crossed_count == 1
    assert d.last_kind is Crossed
