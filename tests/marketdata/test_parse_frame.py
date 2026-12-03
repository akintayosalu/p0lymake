"""S4: frame parser ``parse_frame`` (plan docs/plans/phase1-marketdata.md, S4, MD10, W-*).

Interface under test: ``polymake.marketdata.frames.parse_frame(text: str) -> tuple[Msg, ...]``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest

from polymake.events.primitives import Side
from polymake.marketdata.frames import (
    BestBidAskMsg,
    BookMsg,
    LastTradeMsg,
    Malformed,
    NewMarketMsg,
    Pong,
    PriceChangeMsg,
    TickSizeMsg,
    UnknownMsg,
    parse_frame,
)

from . import ws_helpers as h


def _one(text: str) -> Any:
    msgs = parse_frame(text)
    assert isinstance(msgs, tuple)
    assert len(msgs) == 1
    return msgs[0]


# --- criterion 1: PONG and junk text ---------------------------------------------------------


def test_c1_pong() -> None:
    assert parse_frame("PONG") == (Pong(),)


@pytest.mark.parametrize("text", ["pong", "", "PONG ", " PONG", "PING"])
def test_c1_not_exactly_pong_is_malformed(text: str) -> None:
    msg = _one(text)
    assert isinstance(msg, Malformed)
    assert msg.raw == text
    assert msg.event_type is None
    assert msg.asset_ids == ()


# --- criteria 2 and 3: array frame, per-element raw (MD10) -----------------------------------


def test_c2_game_dump_gives_two_books_with_element_raw() -> None:
    data = h.game_dump()
    msgs = parse_frame(data)
    assert len(msgs) == 2
    source = json.loads(data)
    assert all(isinstance(m, BookMsg) for m in msgs)
    last_end = 0
    for i, msg in enumerate(msgs):
        assert isinstance(msg, BookMsg)
        assert msg.raw in data
        assert msg.raw != data
        assert msg.raw.startswith("{")
        assert msg.raw.endswith("}")
        assert json.loads(msg.raw) == source[i]
        start = data.index(msg.raw)
        assert start >= last_end  # array order
        last_end = start + len(msg.raw)
    assert [m.asset_id for m in msgs if isinstance(m, BookMsg)] == [
        h.GAME_TOKEN_1,
        h.GAME_TOKEN_2,
    ]


def test_c2_raw_is_exact_bytes_not_reserialised() -> None:
    # Element 0 has compact separators; an element re-dumped with json.dumps would gain spaces.
    data = h.game_dump()
    msg = parse_frame(data)[0]
    assert isinstance(msg, BookMsg)
    assert data[data.index(msg.raw) :].startswith(msg.raw)
    assert msg.raw != json.dumps(json.loads(msg.raw))


def test_c2_whitespace_and_trailing_newline_between_elements() -> None:
    a = '{"event_type":"foo","x":"a, }]"}'
    b = '{"event_type":"bar",  "y": [1,\n 2]}'
    text = f"[\n  {a} ,\n\t{b}\n]\n"
    msgs = parse_frame(text)
    assert msgs == (UnknownMsg(event_type="foo", raw=a), UnknownMsg(event_type="bar", raw=b))


def test_c2_element_strings_containing_delimiters() -> None:
    a = '{"event_type":"a},{\\"","k":"\\\\"}'
    b = '{"event_type":"b"}'
    msgs = parse_frame(f"[{a},{b}]")
    assert [m.raw for m in msgs if isinstance(m, UnknownMsg)] == [a, b]


def test_c2_empty_array() -> None:
    assert parse_frame("[]") == ()


def test_c3_first_book_fields() -> None:
    data = h.game_dump()
    first = parse_frame(data)[0]
    src = json.loads(data)[0]
    assert isinstance(first, BookMsg)
    assert first.market == src["market"]
    assert first.asset_id == src["asset_id"]
    assert first.timestamp_ms == int(src["timestamp"])
    assert isinstance(first.timestamp_ms, int)
    assert first.hash == src["hash"]
    assert first.bids[0] == (Decimal("0.01"), Decimal("23677"))
    assert first.bids == tuple((Decimal(x["price"]), Decimal(x["size"])) for x in src["bids"])
    assert first.asks == tuple((Decimal(x["price"]), Decimal(x["size"])) for x in src["asks"])
    assert first.asks[0] == (Decimal("0.99"), Decimal("25300"))  # worst first (W-ORDER)


# --- criteria 4 to 6: single object frames ---------------------------------------------------


def test_c4_price_change_two_entries() -> None:
    data = h.price_change_frame()
    msg = _one(data)
    assert isinstance(msg, PriceChangeMsg)
    assert msg.timestamp_ms == 1795983603314
    assert msg.raw == data
    assert len(msg.entries) == 2
    first, second = msg.entries
    assert first.asset_id == h.PC_TOKEN_A
    assert first.price == Decimal("0.15")
    assert first.size == Decimal("3075.33")
    assert first.side is Side.BUY
    assert first.best_bid == Decimal("0.25")
    assert first.best_ask == Decimal("0.26")
    assert first.hash == "939646e5794039990e432adb9278a2fed41d8e32"
    assert second.asset_id == h.PC_TOKEN_B
    assert second.side is Side.SELL
    assert second.price == Decimal("0.85")


def test_c5_last_trade() -> None:
    data = h.trade_frame()
    msg = _one(data)
    assert isinstance(msg, LastTradeMsg)
    assert msg.price == Decimal("0.65")
    assert msg.size == Decimal("10002")
    assert msg.side is Side.BUY
    assert msg.fee_rate_bps == "0"
    assert msg.timestamp_ms == 1795983221375
    assert msg.transaction_hash == h.obj(data)["transaction_hash"]
    assert msg.asset_id == h.TRADE_TOKEN
    assert msg.raw == data


def test_c6_tick_size_change() -> None:
    data = h.tick_size_frame()
    msg = _one(data)
    assert isinstance(msg, TickSizeMsg)
    assert msg.old_tick_size == Decimal("0.01")
    assert msg.new_tick_size == Decimal("0.001")
    assert str(msg.new_tick_size) == "0.001"
    assert msg.timestamp_ms == 1795983603316
    assert msg.raw == data


def test_c6_best_bid_ask_keeps_sentinel_values_unchanged() -> None:
    msg = _one(h.best_bid_ask_frame())
    assert isinstance(msg, BestBidAskMsg)
    assert msg.best_bid == Decimal("0.64")
    assert msg.best_ask == Decimal("0.65")
    # W-SENTINEL: the parser reports "0" literally; S5/S6 interpret it.
    empty_bid = _one(h.data_at("custom_feature.jsonl", 4))
    assert isinstance(empty_bid, BestBidAskMsg)
    assert empty_bid.best_bid == Decimal("0")


def test_c6_new_market_assets_ids_tuple() -> None:
    data = h.new_market_frame()
    msg = _one(data)
    assert isinstance(msg, NewMarketMsg)
    assert isinstance(msg.assets_ids, tuple)
    assert msg.assets_ids == tuple(h.obj(data)["assets_ids"])
    assert msg.market == h.obj(data)["market"]
    assert msg.raw == data


def test_c6_market_resolved_synthetic() -> None:
    text = h.dumps(
        {
            "market": "0xabc",
            "assets_ids": [h.HEAT, h.CAVS],
            "winning_asset_id": h.HEAT,
            "timestamp": "1795983603316",
            "event_type": "market_resolved",
        }
    )
    msg = _one(text)
    assert type(msg).__name__ == "MarketResolvedMsg"
    assert msg.assets_ids == (h.HEAT, h.CAVS)
    assert msg.winning_asset_id == h.HEAT


# --- criterion 7: synthetic variants ---------------------------------------------------------


def test_c7_unknown_event_type() -> None:
    d = h.obj(h.trade_frame())
    d["event_type"] = "foo"
    text = h.dumps(d)
    assert _one(text) == UnknownMsg(event_type="foo", raw=text)


def test_c7_missing_event_type_is_malformed() -> None:
    d = h.obj(h.trade_frame())
    del d["event_type"]
    msg = _one(h.dumps(d))
    assert isinstance(msg, Malformed)
    assert msg.event_type is None


def test_c7_json_number_price_is_malformed_with_context() -> None:
    d = h.obj(h.price_change_frame())
    d["price_changes"][0]["price"] = 0.15
    text = h.dumps(d)
    msg = _one(text)
    assert isinstance(msg, Malformed)
    assert msg.event_type == "price_change"
    assert msg.raw == text
    assert h.PC_TOKEN_A in msg.asset_ids


@pytest.mark.parametrize("field", ["price", "size", "best_bid", "best_ask"])
def test_c7_json_number_in_numeric_field_is_malformed(field: str) -> None:
    d = h.obj(h.price_change_frame())
    d["price_changes"][1][field] = 1
    msg = _one(h.dumps(d))
    assert isinstance(msg, Malformed)
    assert msg.event_type == "price_change"


@pytest.mark.parametrize("field", ["price", "size"])
def test_c7_json_number_in_trade_is_malformed(field: str) -> None:
    d = h.obj(h.trade_frame())
    d[field] = 10
    msg = _one(h.dumps(d))
    assert isinstance(msg, Malformed)
    assert msg.event_type == "last_trade_price"
    assert msg.asset_ids == (h.TRADE_TOKEN,)


def test_c7_json_number_tick_size_is_malformed() -> None:
    d = h.obj(h.tick_size_frame())
    d["new_tick_size"] = 0.001
    msg = _one(h.dumps(d))
    assert isinstance(msg, Malformed)
    assert msg.event_type == "tick_size_change"


def test_c7_json_number_in_book_level_is_malformed() -> None:
    d = h.arr(h.game_dump())[0]
    d["bids"][0]["price"] = 0.01
    msg = _one(h.dumps(d))
    assert isinstance(msg, Malformed)
    assert msg.event_type == "book"
    assert msg.asset_ids == (h.GAME_TOKEN_1,)


def test_c7_not_json() -> None:
    text = "{not json"
    msg = _one(text)
    assert isinstance(msg, Malformed)
    assert msg.event_type is None
    assert msg.raw == text
    assert msg.asset_ids == ()
    assert msg.error


def test_c7_book_without_bids_is_malformed() -> None:
    d = h.arr(h.game_dump())[0]
    del d["bids"]
    msg = _one(h.dumps(d))
    assert isinstance(msg, Malformed)
    assert msg.event_type == "book"
    assert msg.asset_ids == (h.GAME_TOKEN_1,)


def test_c7_wrong_type_required_field_is_malformed() -> None:
    d = h.obj(h.trade_frame())
    d["asset_id"] = 123
    msg = _one(h.dumps(d))
    assert isinstance(msg, Malformed)
    assert msg.event_type == "last_trade_price"


def test_c7_invalid_side_in_price_change_is_malformed() -> None:
    d = h.obj(h.price_change_frame())
    d["price_changes"][0]["side"] = "SIDEWAYS"
    msg = _one(h.dumps(d))
    assert isinstance(msg, Malformed)


def test_c7_non_numeric_decimal_string_is_malformed() -> None:
    d = h.obj(h.price_change_frame())
    d["price_changes"][0]["price"] = "abc"
    assert isinstance(_one(h.dumps(d)), Malformed)


def test_c7_non_finite_decimal_string_is_malformed() -> None:
    d = h.obj(h.price_change_frame())
    d["price_changes"][0]["size"] = "NaN"
    assert isinstance(_one(h.dumps(d)), Malformed)


def test_c7_array_element_malformed_does_not_hide_its_neighbours() -> None:
    elems = [json.dumps(e) for e in json.loads(h.game_dump())]
    bad = json.loads(elems[0])
    del bad["asks"]
    msgs = parse_frame("[" + json.dumps(bad) + "," + elems[1] + "]")
    assert isinstance(msgs[0], Malformed)
    assert isinstance(msgs[1], BookMsg)
    assert msgs[1].raw == elems[1]


# --- criterion 8: optional best fields, empty sides ------------------------------------------


@pytest.mark.parametrize("mode", ["missing", "empty"])
def test_c8_best_bid_missing_or_empty_is_none(mode: str) -> None:
    d = h.obj(h.price_change_frame())
    if mode == "missing":
        del d["price_changes"][0]["best_bid"]
    else:
        d["price_changes"][0]["best_bid"] = ""
    msg = _one(h.dumps(d))
    assert isinstance(msg, PriceChangeMsg)
    assert msg.entries[0].best_bid is None
    assert msg.entries[0].best_ask == Decimal("0.26")
    assert msg.entries[1].best_bid == Decimal("0.74")


@pytest.mark.parametrize("mode", ["missing", "empty"])
def test_c8_best_ask_missing_or_empty_is_none(mode: str) -> None:
    d = h.obj(h.price_change_frame())
    if mode == "missing":
        del d["price_changes"][1]["best_ask"]
    else:
        d["price_changes"][1]["best_ask"] = ""
    msg = _one(h.dumps(d))
    assert isinstance(msg, PriceChangeMsg)
    assert msg.entries[1].best_ask is None


def test_c8_empty_bids_is_empty_tuple() -> None:
    d = h.arr(h.game_dump())[0]
    d["bids"] = []
    msg = _one(h.dumps(d))
    assert isinstance(msg, BookMsg)
    assert msg.bids == ()
    assert len(msg.asks) > 0


def test_c8_both_sides_empty() -> None:
    d = h.arr(h.game_dump())[0]
    d["bids"] = []
    d["asks"] = []
    msg = _one(h.dumps(d))
    assert isinstance(msg, BookMsg)
    assert (msg.bids, msg.asks) == ((), ())


# --- criterion 9: sweep over every curated fixture -------------------------------------------

FIXTURE_FILES = [
    "session_nba_ml.jsonl",
    "reconnect.jsonl",
    "midstream_subscribe.jsonl",
    "tick_size_change.jsonl",
    "drift_cases.jsonl",
    "snapshot_check.jsonl",
    "custom_feature.jsonl",
    "game_nfl_car_tb_initial_dump.jsonl",
]


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_c9_every_recorded_frame_parses_cleanly(name: str) -> None:
    n = 0
    for data in h.recv_data(name):
        msgs = parse_frame(data)
        for msg in msgs:
            assert not isinstance(msg, Malformed | UnknownMsg), (name, data[:200], msg)
        n += 1
    assert n > 0


def test_c9_array_frames_in_fixtures_use_element_raw() -> None:
    seen = 0
    for name in FIXTURE_FILES:
        for data in h.recv_data(name):
            if not data.startswith("["):
                continue
            for msg in parse_frame(data):
                assert isinstance(msg, BookMsg)
                assert msg.raw in data
                assert msg.raw != data
                seen += 1
    assert seen > 0


def test_c9_object_frames_keep_whole_frame_as_raw() -> None:
    for data in h.recv_data("session_nba_ml.jsonl"):
        if data.startswith("{"):
            (msg,) = parse_frame(data)
            assert getattr(msg, "raw", None) == data


# --- criterion 10: purity --------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [h.price_change_frame(), h.game_dump(), h.trade_frame(), "PONG", "{not json", "[]"],
)
def test_c10_pure(text: str) -> None:
    assert parse_frame(text) == parse_frame(text)


def test_c10_interleaving_does_not_change_results() -> None:
    a = parse_frame(h.price_change_frame())
    parse_frame(h.game_dump())
    parse_frame("{not json")
    assert parse_frame(h.price_change_frame()) == a


# --- review round: hardening ------------------------------------------------------------------

HUGE = ["1E+1000000000000000000", "1e-999999999999999999999"]
BAD_DIGITS = ["\u0660.\u0665", "\uff10.\uff15"]
BAD_DECIMALS = HUGE + BAD_DIGITS


def _book_with(field: str, value: str) -> str:
    d = h.arr(h.game_dump())[0]
    if field == "price":
        d["bids"][0]["price"] = value
    else:
        d["asks"][0]["size"] = value
    return h.dumps(d)


def _pc_with(field: str, value: str) -> str:
    d = h.obj(h.price_change_frame())
    d["price_changes"][0][field] = value
    return h.dumps(d)


def _trade_with(field: str, value: str) -> str:
    d = h.obj(h.trade_frame())
    d[field] = value
    return h.dumps(d)


def _tick_with(field: str, value: str) -> str:
    d = h.obj(h.tick_size_frame())
    d[field] = value
    return h.dumps(d)


def _bba_with(field: str, value: str) -> str:
    d = h.obj(h.best_bid_ask_frame())
    d[field] = value
    return h.dumps(d)


_BUILDERS: dict[str, Callable[[str], str]] = {
    "book.price": lambda v: _book_with("price", v),
    "book.size": lambda v: _book_with("size", v),
    "pc.price": lambda v: _pc_with("price", v),
    "pc.size": lambda v: _pc_with("size", v),
    "pc.best_bid": lambda v: _pc_with("best_bid", v),
    "pc.best_ask": lambda v: _pc_with("best_ask", v),
    "trade.price": lambda v: _trade_with("price", v),
    "trade.size": lambda v: _trade_with("size", v),
    "tick.old": lambda v: _tick_with("old_tick_size", v),
    "tick.new": lambda v: _tick_with("new_tick_size", v),
    "bba.best_bid": lambda v: _bba_with("best_bid", v),
    "bba.best_ask": lambda v: _bba_with("best_ask", v),
}


@pytest.mark.parametrize("value", BAD_DECIMALS, ids=["huge_pos", "huge_neg", "arabic", "fullwidth"])
@pytest.mark.parametrize("where", list(_BUILDERS))
def test_bad_decimal_text_is_malformed_never_raises(where: str, value: str) -> None:
    msgs = parse_frame(_BUILDERS[where](value))
    assert len(msgs) == 1
    assert isinstance(msgs[0], Malformed)
    assert msgs[0].event_type is not None


def test_bad_decimal_in_array_element_only_affects_that_element() -> None:
    elems = [json.dumps(e) for e in h.arr(h.game_dump())]
    bad = h.arr(h.game_dump())[0]
    bad["bids"][0]["price"] = "1E+1000000000000000000"
    msgs = parse_frame("[" + json.dumps(bad) + "," + elems[1] + "]")
    assert isinstance(msgs[0], Malformed)
    assert isinstance(msgs[1], BookMsg)


def test_adversarial_deep_nesting_does_not_raise() -> None:
    for text in ("[" * 100000, "[" * 100000 + "]" * 100000, '{"a":' * 50000):
        msgs = parse_frame(text)
        assert all(isinstance(m, Malformed) for m in msgs)


def test_adversarial_bom_prefix_is_malformed() -> None:
    msgs = parse_frame("\ufeff" + h.trade_frame())
    assert len(msgs) == 1
    assert isinstance(msgs[0], Malformed)


def test_adversarial_trailing_data_after_array() -> None:
    elems = h.game_dump()
    msgs = parse_frame(elems + "garbage")
    assert any(isinstance(m, Malformed) for m in msgs)
    msgs = parse_frame(elems + "[]")
    assert any(isinstance(m, Malformed) for m in msgs)


def test_adversarial_truncated_array() -> None:
    data = h.game_dump()
    # The recorded frame ends "]\n": cut the closing bracket itself, not just the newline.
    for cut in (len(data.rstrip()) - 1, len(data) // 2, 1):
        msgs = parse_frame(data[:cut])
        assert any(isinstance(m, Malformed) for m in msgs), cut
