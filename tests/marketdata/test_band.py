"""M3: pure band functions ``restrict`` and ``band_step`` (book-storage plan 2.5, section 4, M3).

Assumed interface (the plan names the functions but not their return types; see the report):
- ``restrict(book: TokenBook, width: Decimal)`` returns ``restrict(F)``: the band of each side as
  ``(bids, asks)``. Each level is an object with ``price`` and ``size`` or a ``(price, size)`` pair.
  Order is not asserted here (levels are compared as ``{price: size}``).
- ``band_step(book: TokenBook, changes: Sequence[SideLevel], width: Decimal)`` applies the frame's
  changes to ``book`` (P1, so out-of-band changes reach ``side_sizes``) and returns
  ``(recorded_changes, entered)``, each a sequence of ``SideLevel`` (P2, P3). The order inside
  either sequence is an open operator question, so nothing here depends on it.
- ``TokenBook`` is seeded without any legacy type: ``apply_snapshot([], [])`` and then
  ``band_step`` with the starting levels as changes (its return value is discarded).

The expected values come from a reference model written here from the plan's definitions, in
plain dicts. Fixture data: ``tests/fixtures/clob_ws/session_nba_ml.jsonl`` (see its README).
"""

from __future__ import annotations

import json
import random
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from polymake.events import Side
from polymake.events.book import (
    BandBook,
    BandDelta,
    BandDeltaPayload,
    BandSnapshot,
    BandSnapshotPayload,
    PriceLevel,
    SideLevel,
)
from polymake.marketdata.book import TokenBook, band_step, restrict

D = Decimal
BUY, SELL = Side.BUY, Side.SELL
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "clob_ws"
RUN = UUID("00000000-0000-0000-0000-0000000000a1")
TS = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
W5 = D("0.05")

SideMap = dict[Decimal, Decimal]
Keyed = dict[tuple[Side, Decimal], Decimal]


# --- reference model (independent of src; plain dicts, exact Decimal) ------------------------


def ref_band(bids: Mapping[Decimal, Decimal], asks: Mapping[Decimal, Decimal], w: Decimal):
    """restrict(F): bids p >= best_bid - W, asks p <= best_ask + W; an empty side keeps all."""
    bid_floor = max(bids) - w if bids else None
    ask_ceil = min(asks) + w if asks else None
    return (
        {p: s for p, s in bids.items() if bid_floor is None or p >= bid_floor},
        {p: s for p, s in asks.items() if ask_ceil is None or p <= ask_ceil},
    )


def in_band(
    side: Side,
    price: Decimal,
    bids: Mapping[Decimal, Decimal],
    asks: Mapping[Decimal, Decimal],
    w: Decimal,
) -> bool:
    if side is BUY:
        return not bids or price >= max(bids) - w
    return not asks or price <= min(asks) + w


def ref_step(
    bids: SideMap, asks: SideMap, changes: Sequence[SideLevel], w: Decimal
) -> tuple[Keyed, Keyed, SideMap, SideMap]:
    """P1 to P3 on plain dicts. Returns (recorded, entered, new_bids, new_asks)."""
    collapsed: Keyed = {}
    for c in changes:
        collapsed[(c.side, c.price)] = c.size  # last one wins
    nb, na = dict(bids), dict(asks)
    for (side, price), size in collapsed.items():
        target = nb if side is BUY else na
        if size == 0:
            target.pop(price, None)
        else:
            target[price] = size
    recorded = {k: v for k, v in collapsed.items() if in_band(k[0], k[1], nb, na, w)}
    entered: Keyed = {}
    for side, new_side in ((BUY, nb), (SELL, na)):
        old_bids, old_asks = (bids, asks)
        for price, size in new_side.items():
            key = (side, price)
            if key in recorded:
                continue
            if in_band(side, price, nb, na, w) and not in_band(side, price, old_bids, old_asks, w):
                entered[key] = size
    return recorded, entered, nb, na


# --- adapters over the assumed return shapes --------------------------------------------------


def _level(x: Any) -> tuple[Decimal, Decimal]:
    if hasattr(x, "price"):
        return (cast(Decimal, x.price), cast(Decimal, x.size))
    price, size = x
    return (cast(Decimal, price), cast(Decimal, size))


def restricted(book: TokenBook, w: Decimal) -> tuple[SideMap, SideMap]:
    result: Any = restrict(book, w)
    bids, asks = result

    def side(levels: Any) -> SideMap:
        items: Iterable[Any] = (
            cast(Mapping[Any, Any], levels).items()
            if isinstance(levels, Mapping)
            else cast(Iterable[Any], levels)
        )
        return dict(_level(x) for x in items)

    return side(bids), side(asks)


def keyed(levels: Iterable[SideLevel]) -> Keyed:
    out: Keyed = {}
    for lv in levels:
        assert (lv.side, lv.price) not in out, f"duplicate {(lv.side, lv.price)} in one result"
        out[(lv.side, lv.price)] = lv.size
    return out


def step(book: TokenBook, changes: Sequence[SideLevel], w: Decimal) -> tuple[Keyed, Keyed]:
    result: Any = band_step(book, changes, w)
    recorded, entered = result
    return keyed(recorded), keyed(entered)


def full(book: TokenBook) -> tuple[SideMap, SideMap]:
    return dict(book.side_sizes(BUY)), dict(book.side_sizes(SELL))


def sl(side: Side, price: str, size: str) -> SideLevel:
    return SideLevel(side=side, price=D(price), size=D(size))


def seeded(bids: Mapping[str, str], asks: Mapping[str, str], w: Decimal = W5) -> TokenBook:
    book = TokenBook()
    book.apply_snapshot([], [])
    seed = [sl(BUY, p, s) for p, s in bids.items()] + [sl(SELL, p, s) for p, s in asks.items()]
    if seed:
        band_step(book, seed, w)
    return book


def bk(side: Side, price: str, size: str) -> tuple[tuple[Side, Decimal], Decimal]:
    return (side, D(price)), D(size)


# --- criterion 1: section 4 worked example ----------------------------------------------------


def a_book() -> TokenBook:
    return seeded(
        {"0.40": "500", "0.44": "300", "0.48": "200", "0.50": "100"},
        {"0.52": "150", "0.55": "100", "0.60": "400"},
    )


def test_seed_is_restricted_to_the_documented_band() -> None:
    bids, asks = restricted(a_book(), W5)
    assert bids == {D("0.48"): D("200"), D("0.50"): D("100")}
    assert asks == {D("0.52"): D("150"), D("0.55"): D("100")}


def test_section4_frame1_records_the_in_band_change_only() -> None:
    book = a_book()
    recorded, entered = step(book, [sl(BUY, "0.48", "250"), sl(BUY, "0.40", "650")], W5)
    assert recorded == dict([bk(BUY, "0.48", "250")])
    assert entered == {}
    bids, _ = full(book)
    assert bids[D("0.40")] == D("650")  # the out-of-band change still reached the full book
    assert bids[D("0.48")] == D("250")


def test_section4_frame2_removal_of_best_makes_044_enter() -> None:
    book = a_book()
    step(book, [sl(BUY, "0.48", "250"), sl(BUY, "0.40", "650")], W5)
    recorded, entered = step(book, [sl(BUY, "0.50", "0")], W5)
    assert recorded == dict([bk(BUY, "0.50", "0")])
    assert entered == dict([bk(BUY, "0.44", "300")])
    bids, _ = restricted(book, W5)
    assert bids == {D("0.44"): D("300"), D("0.48"): D("250")}


def test_section4_frame3_out_of_band_change_returns_nothing_but_reaches_the_book() -> None:
    book = a_book()
    step(book, [sl(BUY, "0.48", "250"), sl(BUY, "0.40", "650")], W5)
    step(book, [sl(BUY, "0.50", "0")], W5)
    before = restricted(book, W5)
    recorded, entered = step(book, [sl(BUY, "0.40", "700")], W5)
    assert (recorded, entered) == ({}, {})
    assert full(book)[0][D("0.40")] == D("700")
    assert restricted(book, W5) == before
    assert book.best_bid() == D("0.48")


# --- criterion 2: boundary, inward move, empty sides, duplicates ------------------------------


def test_boundary_is_inclusive_and_exact() -> None:
    book = seeded({"0.50": "10"}, {"0.52": "10"})
    recorded, _ = step(book, [sl(BUY, "0.45", "7"), sl(BUY, "0.4499", "8")], W5)
    assert recorded == dict([bk(BUY, "0.45", "7")])
    assert D("0.4499") in full(book)[0]
    assert restricted(book, W5)[0] == {D("0.50"): D("10"), D("0.45"): D("7")}


def test_ask_boundary_is_inclusive_and_exact() -> None:
    book = seeded({"0.50": "10"}, {"0.52": "10"})
    recorded, _ = step(book, [sl(SELL, "0.57", "7"), sl(SELL, "0.5701", "8")], W5)
    assert recorded == dict([bk(SELL, "0.57", "7")])
    assert restricted(book, W5)[1] == {D("0.52"): D("10"), D("0.57"): D("7")}


def test_inward_move_drops_levels_from_restrict_without_entering() -> None:
    book = seeded({"0.46": "5", "0.50": "10"}, {"0.60": "10"})
    recorded, entered = step(book, [sl(BUY, "0.52", "9")], W5)  # new best; band floor 0.47
    assert recorded == dict([bk(BUY, "0.52", "9")])
    assert entered == {}
    assert restricted(book, W5)[0] == {D("0.50"): D("10"), D("0.52"): D("9")}
    assert D("0.46") in full(book)[0]


def test_removing_best_exposes_every_level_that_comes_into_band() -> None:
    book = seeded({"0.40": "1", "0.43": "2", "0.44": "3", "0.50": "4"}, {"0.60": "1"})
    recorded, entered = step(book, [sl(BUY, "0.50", "0")], W5)  # best 0.44, floor 0.39
    assert recorded == dict([bk(BUY, "0.50", "0")])
    assert entered == dict([bk(BUY, "0.40", "1"), bk(BUY, "0.43", "2"), bk(BUY, "0.44", "3")])


def test_a_changed_level_that_enters_the_band_is_a_change_not_entered() -> None:
    book = seeded({"0.40": "1", "0.44": "3", "0.50": "4"}, {"0.60": "1"})
    recorded, entered = step(book, [sl(BUY, "0.50", "0"), sl(BUY, "0.40", "9")], W5)
    assert recorded == dict([bk(BUY, "0.50", "0"), bk(BUY, "0.40", "9")])
    assert entered == dict([bk(BUY, "0.44", "3")])  # 0.40 is a change, so it is not repeated


def test_removal_of_a_level_that_is_not_there_is_still_recorded_when_in_band() -> None:
    book = seeded({"0.50": "10"}, {"0.52": "10"})
    recorded, entered = step(book, [sl(BUY, "0.49", "0")], W5)
    assert recorded == dict([bk(BUY, "0.49", "0")])
    assert entered == {}


def test_empty_side_holds_every_price() -> None:
    book = seeded({}, {"0.52": "10"})
    recorded, entered = step(book, [sl(BUY, "0.01", "5")], W5)
    assert recorded == dict([bk(BUY, "0.01", "5")])
    assert entered == {}
    assert restricted(book, W5)[0] == {D("0.01"): D("5")}


def test_first_levels_on_an_empty_side_are_banded_around_the_new_best() -> None:
    book = seeded({}, {"0.52": "10"})
    recorded, entered = step(
        book, [sl(BUY, "0.30", "1"), sl(BUY, "0.28", "2"), sl(BUY, "0.10", "3")], W5
    )
    assert recorded == dict([bk(BUY, "0.30", "1"), bk(BUY, "0.28", "2")])
    assert entered == {}
    assert D("0.10") in full(book)[0]
    assert restricted(book, W5)[0] == {D("0.30"): D("1"), D("0.28"): D("2")}


def test_removing_the_only_near_bid_enters_the_far_one_then_emptying_the_side_enters_nothing() -> (
    None
):
    book = seeded({"0.50": "10", "0.20": "5"}, {"0.52": "10"})
    recorded, entered = step(book, [sl(BUY, "0.50", "0")], W5)
    # The remaining bid 0.20 is now the best, so everything left is in band: it enters.
    assert recorded == dict([bk(BUY, "0.50", "0")])
    assert entered == dict([bk(BUY, "0.20", "5")])
    recorded, entered = step(book, [sl(BUY, "0.20", "0")], W5)
    assert recorded == dict([bk(BUY, "0.20", "0")])
    assert entered == {}
    assert restricted(book, W5)[0] == {}
    assert book.best_bid() is None


def test_both_sides_empty_book_takes_changes_on_both_sides() -> None:
    book = seeded({}, {})
    recorded, entered = step(book, [sl(BUY, "0.40", "1"), sl(SELL, "0.60", "2")], W5)
    assert recorded == dict([bk(BUY, "0.40", "1"), bk(SELL, "0.60", "2")])
    assert entered == {}


def test_duplicate_changes_in_one_frame_collapse_last_wins() -> None:
    book = seeded({"0.50": "10"}, {"0.52": "10"})
    changes = [sl(BUY, "0.49", "1"), sl(BUY, "0.49", "2"), sl(BUY, "0.49", "3")]
    recorded, entered = step(book, changes, W5)
    assert recorded == dict([bk(BUY, "0.49", "3")])
    assert entered == {}
    assert full(book)[0][D("0.49")] == D("3")


def test_collapse_to_a_removal_and_back() -> None:
    book = seeded({"0.50": "10", "0.49": "4"}, {"0.52": "10"})
    recorded, _ = step(book, [sl(BUY, "0.49", "0"), sl(BUY, "0.49", "6")], W5)
    assert recorded == dict([bk(BUY, "0.49", "6")])
    recorded, _ = step(book, [sl(BUY, "0.49", "6"), sl(BUY, "0.49", "0")], W5)
    assert recorded == dict([bk(BUY, "0.49", "0")])
    assert D("0.49") not in full(book)[0]


def test_same_price_on_both_sides_is_two_distinct_keys() -> None:
    book = seeded({"0.50": "10"}, {"0.52": "10"})
    recorded, _ = step(book, [sl(BUY, "0.51", "1"), sl(SELL, "0.51", "2")], W5)
    assert recorded == dict([bk(BUY, "0.51", "1"), bk(SELL, "0.51", "2")])


def test_empty_change_list_returns_nothing_and_leaves_the_book() -> None:
    book = a_book()
    before = full(book)
    assert step(book, [], W5) == ({}, {})
    assert full(book) == before


def test_restrict_does_not_mutate_and_is_exact_for_decimal_forms() -> None:
    book = seeded({"0.5000": "10", "0.45": "1"}, {"0.52": "1"})
    before = full(book)
    first = restricted(book, D("0.05"))
    assert restricted(book, D("0.0500")) == first
    assert full(book) == before
    assert first[0] == {D("0.5"): D("10"), D("0.45"): D("1")}


# --- criterion 3: seeded property test --------------------------------------------------------

TICKS = ("0.01", "0.005", "0.0025", "0.001", "0.0001")
WIDTHS = ("0.01", "0.05", "0.10")
FRAMES_PER_CASE = 1334  # 15 cases x 1334 = 20,010 >= 20,000 frames


def _price(n: int, tick: Decimal) -> Decimal:
    return n * tick


def _gen_levels(
    rng: random.Random, tick: Decimal, w: Decimal, n_ticks: int
) -> tuple[SideMap, SideMap]:
    span = max(2, int(w / tick) * 3)
    best_bid = rng.randint(span + 1, n_ticks - span - 6)
    gap = rng.randint(1, 4)
    bids: SideMap = {}
    asks: SideMap = {}
    if rng.random() > 0.1:
        for k in rng.sample(range(0, span), min(span, rng.randint(1, 12))):
            bids[_price(best_bid - k, tick)] = D(rng.randint(1, 900))
        bids[_price(best_bid, tick)] = D(rng.randint(1, 900))
    if rng.random() > 0.1:
        best_ask = best_bid + gap
        for k in rng.sample(range(0, span), min(span, rng.randint(1, 12))):
            asks[_price(best_ask + k, tick)] = D(rng.randint(1, 900))
        asks[_price(best_ask, tick)] = D(rng.randint(1, 900))
    return bids, asks


def _gen_frame(
    rng: random.Random, tick: Decimal, w: Decimal, n_ticks: int, bids: SideMap, asks: SideMap
) -> list[SideLevel]:
    wt = max(1, int(w / tick))

    def size() -> Decimal:
        return D(0) if rng.random() < 0.35 else D(rng.randint(1, 99999)) / D(100)

    def clamp(n: int) -> int:
        return min(max(n, 1), n_ticks - 1)

    out: list[SideLevel] = []
    mode = rng.random()
    if mode < 0.12:  # forced all-out-of-band frame where the book allows it
        for _ in range(rng.randint(1, 3)):
            side = rng.choice((BUY, SELL))
            if side is BUY and bids:
                n = int(max(bids) / tick) - wt - rng.randint(1, wt + 3)
            elif side is SELL and asks:
                n = int(min(asks) / tick) + wt + rng.randint(1, wt + 3)
            else:
                continue
            out.append(SideLevel(side=side, price=_price(clamp(n), tick), size=size()))
        if out:
            return out
    for _ in range(rng.randint(1, 4)):
        side = rng.choice((BUY, SELL))
        book_side = bids if side is BUY else asks
        pick = rng.random()
        if len(book_side) > 40:  # keep books small so the property test stays fast
            price = rng.choice(sorted(book_side))
            out.append(
                SideLevel(side=side, price=price, size=D(0) if rng.random() < 0.7 else size())
            )
            continue
        if pick < 0.2 and book_side:  # touch the best (often a removal that moves the band)
            best = max(book_side) if side is BUY else min(book_side)
            price = best
        elif pick < 0.4 and book_side:  # an existing level
            price = rng.choice(sorted(book_side))
        elif pick < 0.8 and book_side:  # near the best, both sides of the boundary
            best = max(book_side) if side is BUY else min(book_side)
            delta = rng.randint(-wt - 2, wt + 2)
            price = _price(clamp(int(best / tick) + (-delta if side is BUY else delta)), tick)
        else:  # anywhere
            price = _price(rng.randint(1, n_ticks - 1), tick)
        out.append(SideLevel(side=side, price=price, size=size()))
        if rng.random() < 0.15:  # a duplicate (side, price) in the same frame
            out.append(SideLevel(side=side, price=price, size=size()))
    return out


def _band_snapshot(local_seq: int, w: Decimal, bids: SideMap, asks: SideMap) -> BandSnapshot:
    rb, ra = ref_band(bids, asks, w)
    return BandSnapshot.create(
        TS,
        BandSnapshotPayload(
            token_id="A",
            condition_id="0xc0",
            run_id=RUN,
            local_seq=local_seq,
            exchange_timestamp_ms=1,
            band_width=w,
            bids=tuple(PriceLevel(price=p, size=rb[p]) for p in sorted(rb)),
            asks=tuple(PriceLevel(price=p, size=ra[p]) for p in sorted(ra, reverse=True)),
        ),
    )


def _band_delta(local_seq: int, book: TokenBook, recorded: Keyed, entered: Keyed) -> BandDelta:
    def lv(m: Keyed) -> tuple[SideLevel, ...]:
        return tuple(SideLevel(side=s, price=p, size=z) for (s, p), z in m.items())

    return BandDelta.create(
        TS,
        BandDeltaPayload(
            token_id="A",
            condition_id="0xc0",
            run_id=RUN,
            local_seq=local_seq,
            best_bid=book.best_bid(),
            best_ask=book.best_ask(),
            changes=lv(recorded),
            entered=lv(entered),
        ),
    )


def _replayed(replay: BandBook) -> tuple[SideMap, SideMap]:
    return (
        {lv.price: lv.size for lv in replay.bids()},
        {lv.price: lv.size for lv in replay.asks()},
    )


def _mirror(bids: SideMap, asks: SideMap) -> tuple[SideMap, SideMap]:
    return {D(1) - p: s for p, s in asks.items()}, {D(1) - p: s for p, s in bids.items()}


@pytest.mark.parametrize("w_text", WIDTHS)
@pytest.mark.parametrize("tick_text", TICKS)
def test_property_band_replay_equals_restrict_of_full_book(tick_text: str, w_text: str) -> None:
    tick, w = D(tick_text), D(w_text)
    n_ticks = int(D(1) / tick)
    rng = random.Random(f"m3:{tick_text}:{w_text}")
    start_bids, start_asks = _gen_levels(rng, tick, w, n_ticks)

    book = seeded({}, {}, w)
    band_step(
        book,
        [SideLevel(side=BUY, price=p, size=s) for p, s in start_bids.items()]
        + [SideLevel(side=SELL, price=p, size=s) for p, s in start_asks.items()],
        w,
    )
    model_bids, model_asks = dict(start_bids), dict(start_asks)
    sibling_bids, sibling_asks = _mirror(model_bids, model_asks)  # the unrecorded token (CF22)

    replay = BandBook()
    local_seq = 1
    replay.apply(_band_snapshot(local_seq, w, model_bids, model_asks))
    assert _replayed(replay) == ref_band(model_bids, model_asks, w) == restricted(book, w)

    quiet_frames = 0
    recorded_frames = 0
    for frame_no in range(FRAMES_PER_CASE):
        changes = _gen_frame(rng, tick, w, n_ticks, model_bids, model_asks)
        if not changes:
            continue
        best_before = (book.best_bid(), book.best_ask())
        exp_rec, exp_ent, model_bids, model_asks = ref_step(model_bids, model_asks, changes, w)
        recorded, entered = step(book, changes, w)
        where = f"tick={tick_text} W={w_text} frame={frame_no}"

        assert recorded == exp_rec, where
        assert entered == exp_ent, where
        assert not set(recorded) & set(entered), where
        assert full(book) == (model_bids, model_asks), where  # P1: every change reached F'

        if recorded:
            recorded_frames += 1
            local_seq += 1
            replay.apply(_band_delta(local_seq, book, recorded, entered))
        else:
            quiet_frames += 1
            assert entered == {}, where
            assert (book.best_bid(), book.best_ask()) == best_before, where  # best never moved

        expected = ref_band(model_bids, model_asks, w)
        assert restricted(book, w) == expected, where
        assert _replayed(replay) == expected, where

        # CF22: the unrecorded sibling is the mirror of the recorded token's book.
        for c in changes:
            side = SELL if c.side is BUY else BUY
            tgt = sibling_bids if side is BUY else sibling_asks
            if c.size == 0:
                tgt.pop(D(1) - c.price, None)
            else:
                tgt[D(1) - c.price] = c.size
        assert (sibling_bids, sibling_asks) == _mirror(model_bids, model_asks), where
        assert _mirror(*_replayed(replay)) == ref_band(sibling_bids, sibling_asks, w), where
        bid, ask = replay.best_bid(), replay.best_ask()
        sib_bid = max(sibling_bids) if sibling_bids else None
        sib_ask = min(sibling_asks) if sibling_asks else None
        assert sib_bid == (None if ask is None else D(1) - ask), where
        assert sib_ask == (None if bid is None else D(1) - bid), where

    # The generator must exercise both branches.
    assert quiet_frames > 20
    assert recorded_frames > 200


def test_property_total_frame_budget_is_at_least_20000() -> None:
    assert len(TICKS) * len(WIDTHS) * FRAMES_PER_CASE >= 20_000


# --- criterion 4: recorded fixtures -----------------------------------------------------------


def _frames(path: Path) -> Iterable[list[dict[str, Any]]]:
    """One list of JSON messages per received WS text frame (PONG and sent lines skipped)."""
    for line in path.read_text().splitlines():
        rec = json.loads(line)
        if rec["dir"] != "recv":
            continue
        try:
            msg = json.loads(rec["data"])
        except json.JSONDecodeError:
            continue
        yield cast(list[dict[str, Any]], msg if isinstance(msg, list) else [msg])


def _levels(raw: Sequence[Mapping[str, str]], side: Side) -> list[SideLevel]:
    return [SideLevel(side=side, price=D(x["price"]), size=D(x["size"])) for x in raw]


def _check_recorded_session(path: Path, w: Decimal) -> tuple[int, int]:
    books: dict[str, TokenBook] = {}
    replays: dict[str, BandBook] = {}
    seqs: dict[str, int] = {}
    deltas = snapshots = 0
    mirror_checks = 0

    def bump(token: str) -> int:
        seqs[token] = seqs.get(token, 0) + 1
        return seqs[token]

    for frame in _frames(path):
        touched: dict[str, list[SideLevel]] = {}
        for msg in frame:
            kind = msg.get("event_type")
            if kind == "book":
                token = cast(str, msg["asset_id"])
                book = TokenBook()
                book.apply_snapshot([], [])
                band_step(book, _levels(msg["bids"], BUY) + _levels(msg["asks"], SELL), w)
                books[token] = book
                touched.pop(token, None)
                bids, asks = full(book)
                snap = _band_snapshot(bump(token), w, bids, asks)
                snap = snap.model_copy(
                    update={"payload": snap.payload.model_copy(update={"token_id": token})}
                )
                replays[token] = BandBook()
                replays[token].apply(snap)
                snapshots += 1
            elif kind == "price_change":
                for entry in msg["price_changes"]:
                    token = cast(str, entry["asset_id"])
                    if token in books:
                        side = BUY if entry["side"] == "BUY" else SELL
                        touched.setdefault(token, []).append(
                            SideLevel(side=side, price=D(entry["price"]), size=D(entry["size"]))
                        )
        for token, changes in touched.items():
            book = books[token]
            bids0, asks0 = full(book)
            best_before = (book.best_bid(), book.best_ask())
            exp_rec, exp_ent, nb, na = ref_step(bids0, asks0, changes, w)
            recorded, entered = step(book, changes, w)
            assert (recorded, entered) == (exp_rec, exp_ent)
            if recorded:
                deltas += 1
                delta = _band_delta(bump(token), book, recorded, entered)
                delta = delta.model_copy(
                    update={"payload": delta.payload.model_copy(update={"token_id": token})}
                )
                replays[token].apply(delta)
            else:
                assert entered == {}
                assert (book.best_bid(), book.best_ask()) == best_before
            assert full(book) == (nb, na)
            assert _replayed(replays[token]) == ref_band(nb, na, w) == restricted(book, w)

        # CF22, conditional on the recorded feed itself mirroring exactly at this frame.
        if len(books) == 2:
            a, b = list(books)
            fa, fb = full(books[a]), full(books[b])
            if fb == _mirror(*fa):
                mirror_checks += 1
                assert _mirror(*_replayed(replays[a])) == _replayed(replays[b])
    return deltas, mirror_checks


def test_session_nba_ml_band_replay_equals_restrict_for_both_tokens() -> None:
    path = FIXTURES / "session_nba_ml.jsonl"
    deltas, mirror_checks = _check_recorded_session(path, W5)
    assert deltas > 100
    assert mirror_checks > 0  # the two tokens mirror each other on at least some frames


def test_session_nba_ml_with_narrow_and_wide_bands() -> None:
    for w in (D("0.01"), D("0.10")):
        deltas, _ = _check_recorded_session(FIXTURES / "session_nba_ml.jsonl", w)
        assert deltas > 0


def test_nex_session_band_replay_equals_restrict() -> None:
    path = FIXTURES / "nex_session.jsonl"
    if not path.exists():
        pytest.skip("nex_session.jsonl is not recorded yet (F1 capture pending); M3 criterion 4")
    deltas, _ = _check_recorded_session(path, W5)
    assert deltas > 0


# --- OQ13: canonical level order (bids ascending, then asks descending) -----------------------


def _raw(book: TokenBook, changes: Sequence[SideLevel], w: Decimal) -> tuple[list[Any], list[Any]]:
    result: Any = band_step(book, changes, w)
    recorded, entered = result
    return list(recorded), list(entered)


def _pairs(levels: Sequence[Any]) -> list[tuple[Side, Decimal, Decimal]]:
    return [(lv.side, lv.price, lv.size) for lv in levels]


def test_band_step_returns_changes_and_entered_in_canonical_order() -> None:
    book = seeded(
        {"0.40": "1", "0.42": "2", "0.43": "3", "0.50": "4"},
        {"0.52": "1", "0.58": "2", "0.59": "3", "0.60": "4"},
    )
    # Remove both bests so 0.42/0.43 (bids) and 0.58/0.59 (asks) enter; also change in band.
    changes = [
        sl(SELL, "0.60", "0"),
        sl(BUY, "0.50", "0"),
        sl(SELL, "0.52", "0"),
        sl(BUY, "0.46", "9"),
    ]
    recorded, entered = _raw(book, changes, W5)
    assert _pairs(recorded) == [
        (BUY, D("0.46"), D("9")),
        (BUY, D("0.50"), D("0")),
        (SELL, D("0.60"), D("0")),
        (SELL, D("0.52"), D("0")),
    ]
    assert _pairs(entered) == [
        (BUY, D("0.42"), D("2")),
        (BUY, D("0.43"), D("3")),
        (SELL, D("0.59"), D("3")),
        (SELL, D("0.58"), D("2")),
    ]


def test_restrict_returns_bids_ascending_and_asks_descending() -> None:
    book = seeded(
        {"0.48": "1", "0.50": "2", "0.46": "3", "0.47": "4"},
        {"0.52": "1", "0.55": "2", "0.53": "3", "0.54": "4"},
    )
    result: Any = restrict(book, W5)
    bids, asks = result

    def prices(levels: Any) -> list[Decimal]:
        items: Iterable[Any] = (
            cast(Mapping[Any, Any], levels).items()
            if isinstance(levels, Mapping)
            else cast(Iterable[Any], levels)
        )
        return [_level(x)[0] for x in items]

    bid_prices, ask_prices = prices(bids), prices(asks)
    assert bid_prices == sorted(bid_prices)
    assert ask_prices == sorted(ask_prices, reverse=True)
    assert len(bid_prices) == 4
    assert len(ask_prices) == 4
