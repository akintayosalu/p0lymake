"""S6 (after M5b): TokenBook, restrict inputs and diff_levels (plan S6, W-ABS, W-BOOK).

The drift machinery (``check``, ``Match``, ``Mismatch``, ``Crossed``, ``DriftBackstop``) and
the legacy ``LevelChange`` input were deleted in M5b (BS20); ``test_deleted_names_are_gone``
checks that. Levels are ``events.book.PriceLevel`` / ``SideLevel``.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Iterator, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from polymake.events import Side
from polymake.events.book import PriceLevel, SideLevel
from polymake.marketdata import book as book_module
from polymake.marketdata.book import NoBase, TokenBook, diff_levels

D = Decimal
FIX = Path(__file__).parent.parent / "fixtures" / "clob_ws"

HEAT = "59490342765540652472651479540315795977047738195355152963363673935979337300804"
CAVS = "63086340633867374166296916716767345159121388286341018941116828465599669741959"
GIANTS = "85707502932316665257926047250475908015436839213639451335445166874059567321653"
LEVERKUSEN_YES = "28905955248207361532527910514886409095587733021941745027636953076679914830607"


def lv(*pairs: tuple[str, str]) -> list[PriceLevel]:
    return [PriceLevel(price=D(p), size=D(s)) for p, s in pairs]


def chg(side: Side, price: str, size: str) -> SideLevel:
    return SideLevel(side=side, price=D(price), size=D(size))


def snap(bids: Sequence[tuple[str, str]] = (), asks: Sequence[tuple[str, str]] = ()) -> TokenBook:
    b = TokenBook()
    b.apply_snapshot(lv(*bids), lv(*asks))
    return b


# --- fixture replay helpers --------------------------------------------------------------


def _levels(raw: list[dict[str, str]]) -> list[PriceLevel]:
    return [PriceLevel(price=D(x["price"]), size=D(x["size"])) for x in raw]


def events(name: str) -> Iterator[tuple[str, Any]]:
    """Yield ('snap', (token, bids, asks)) and ('delta', (token, change))."""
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
                    yield "delta", (e["asset_id"], chg(Side(e["side"]), e["price"], e["size"]))


# --- 1, 2: snapshot ----------------------------------------------------------------------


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
    b.apply_side_levels([chg(Side.BUY, "0.50", "30")])
    assert b.levels()[0] == ((D("0.50"), D("30")),)


def test_change_to_zero_removes_level() -> None:
    b = snap(bids=[("0.50", "100"), ("0.40", "5")])
    b.apply_side_levels([chg(Side.BUY, "0.50", "0")])
    assert b.best_bid() == D("0.40")


def test_removing_missing_level_is_a_noop() -> None:
    b = snap(bids=[("0.50", "100")], asks=[("0.80", "10")])
    before = b.levels()
    b.apply_side_levels([chg(Side.SELL, "0.70", "0")])
    assert b.levels() == before


def test_change_creates_new_level() -> None:
    b = snap(bids=[("0.50", "100")])
    b.apply_side_levels([chg(Side.BUY, "0.55", "7"), chg(Side.SELL, "0.60", "9")])
    assert b.best_bid() == D("0.55")
    assert b.best_ask() == D("0.60")


def test_changes_apply_in_order_within_one_call() -> None:
    b = snap(bids=[("0.50", "100")])
    b.apply_side_levels([chg(Side.BUY, "0.50", "0"), chg(Side.BUY, "0.50", "12")])
    assert b.levels()[0] == ((D("0.50"), D("12")),)


def test_same_change_twice_is_idempotent() -> None:
    b = snap(bids=[("0.50", "100")])
    b.apply_side_levels([chg(Side.BUY, "0.50", "30")])
    b.apply_side_levels([chg(Side.BUY, "0.50", "30")])
    assert b.levels()[0] == ((D("0.50"), D("30")),)


def test_price_with_different_exponent_is_the_same_level() -> None:
    b = snap(bids=[("0.5", "100")])
    b.apply_side_levels([chg(Side.BUY, "0.50", "30")])
    bids, _ = b.levels()
    assert len(bids) == 1
    assert bids[0][1] == D("30")


def test_buy_and_sell_at_same_price_are_separate_sides() -> None:
    b = snap(bids=[("0.40", "1")], asks=[("0.60", "2")])
    b.apply_side_levels([chg(Side.SELL, "0.40", "5")])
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
    r = b.apply_side_levels([chg(Side.BUY, "0.50", "30")])
    assert isinstance(r, NoBase)
    assert b.best_bid() is None
    assert b.best_ask() is None
    assert b.levels() == ((), ())


def test_changes_before_snapshot_do_not_leak_into_later_snapshot() -> None:
    b = TokenBook()
    b.apply_side_levels([chg(Side.BUY, "0.50", "30")])
    b.apply_snapshot(lv(("0.10", "1")), [])
    assert b.levels() == (((D("0.10"), D("1")),), ())


def test_empty_snapshot_is_a_base() -> None:
    b = snap()
    r = b.apply_side_levels([chg(Side.BUY, "0.50", "30")])
    assert not isinstance(r, NoBase)
    assert b.best_bid() == D("0.50")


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
            b.apply_side_levels([v[1]])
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


# --- mirrored books -----------------------------------------------------------------------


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


# --- 10: level order ----------------------------------------------------------------------


def test_levels_bids_ascending_asks_descending_after_deltas() -> None:
    b = snap(bids=[("0.30", "1"), ("0.10", "1")], asks=[("0.70", "1"), ("0.90", "1")])
    b.apply_side_levels(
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


# --- purity and independence --------------------------------------------------------------


def test_token_books_are_independent() -> None:
    a, b = snap(bids=[("0.1", "1")]), snap(bids=[("0.2", "1")])
    a.apply_side_levels([chg(Side.BUY, "0.3", "1")])
    assert b.best_bid() == D("0.2")
    assert a.best_bid() == D("0.3")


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


# --- M5b deletions (BS20, acceptance criterion 13) ----------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "DriftBackstop",
        "check",
        "Match",
        "Mismatch",
        "Crossed",
        "LevelChange",
        "_reported",
        "_is_crossed",
    ],
)
def test_deleted_names_are_gone(name: str) -> None:
    assert not hasattr(book_module, name)
    tree = ast.parse(Path(str(book_module.__file__)).read_text())
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert name not in used


def test_book_all_has_no_drift_names() -> None:
    gone = {"DriftBackstop", "check", "Match", "Mismatch", "Crossed"}
    assert not gone & set(book_module.__all__)
