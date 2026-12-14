"""S3: internal frame types (plan section 2.4). Types only; the parser is S4."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, TypeVar

import pytest
from pydantic import BaseModel, ValidationError

from polymake.events.primitives import Side
from polymake.marketdata import frames
from polymake.marketdata.frames import (
    BestBidAskMsg,
    BookMsg,
    LastTradeMsg,
    Malformed,
    MarketResolvedMsg,
    NewMarketMsg,
    Pong,
    PriceChangeEntry,
    PriceChangeMsg,
    TickSizeMsg,
    UnknownMsg,
)

T = TypeVar("T", bound=BaseModel)

RAW = '{"event_type":"x"}'

ENTRY: dict[str, Any] = {
    "asset_id": "tok1",
    "price": "0.52",
    "size": "30",
    "side": "BUY",
    "hash": "h1",
    "best_bid": "0.52",
    "best_ask": "0.53",
}

SAMPLES: dict[type[BaseModel], dict[str, Any]] = {
    BookMsg: {
        "market": "0xm",
        "asset_id": "tok1",
        "timestamp_ms": 1700000000000,
        "hash": "h",
        "bids": [["0.50", "10"], ["0.49", "5"]],
        "asks": [["0.52", "7"]],
        "raw": RAW,
    },
    PriceChangeEntry: ENTRY,
    PriceChangeMsg: {
        "market": "0xm",
        "timestamp_ms": 1700000000001,
        "entries": [ENTRY],
        "raw": RAW,
    },
    LastTradeMsg: {
        "market": "0xm",
        "asset_id": "tok1",
        "price": "0.51",
        "size": "12.5",
        "side": "SELL",
        "fee_rate_bps": "0",
        "timestamp_ms": 1700000000002,
        "transaction_hash": "0xabc",
        "raw": RAW,
    },
    TickSizeMsg: {
        "market": "0xm",
        "asset_id": "tok1",
        "old_tick_size": "0.01",
        "new_tick_size": "0.001",
        "timestamp_ms": 1700000000003,
        "raw": RAW,
    },
    BestBidAskMsg: {
        "market": "0xm",
        "asset_id": "tok1",
        "best_bid": "0.5",
        "best_ask": "0.52",
        "timestamp_ms": 1700000000004,
        "raw": RAW,
    },
    NewMarketMsg: {"market": "0xm", "assets_ids": ["a", "b"], "raw": RAW},
    MarketResolvedMsg: {
        "market": "0xm",
        "assets_ids": ["a", "b"],
        "winning_asset_id": "a",
        "raw": RAW,
    },
    UnknownMsg: {"event_type": "weird", "raw": RAW},
    Malformed: {
        "error": "bad json",
        "raw": "{",
        "event_type": None,
        "asset_ids": [],
    },
}


def _make(cls: type[T], **over: Any) -> T:
    return cls.model_validate({**SAMPLES[cls], **over})


def test_pong_is_constructible_with_no_arguments_and_frozen() -> None:
    p = Pong()
    assert p == Pong()
    with pytest.raises(ValidationError):
        setattr(p, "x", 1)  # noqa: B010


@pytest.mark.parametrize("cls", list(SAMPLES))
def test_frame_is_constructible_from_documented_shape(cls: type[BaseModel]) -> None:
    assert isinstance(_make(cls), cls)


@pytest.mark.parametrize("cls", [*SAMPLES, Pong])
def test_frame_models_are_frozen_with_extra_forbid(cls: type[BaseModel]) -> None:
    assert cls.model_config.get("frozen") is True
    assert cls.model_config.get("extra") == "forbid"


@pytest.mark.parametrize("cls", list(SAMPLES))
def test_frame_rejects_unknown_field(cls: type[BaseModel]) -> None:
    with pytest.raises(ValidationError):
        _make(cls, bogus=1)


@pytest.mark.parametrize("cls", list(SAMPLES))
def test_frame_assignment_rejected(cls: type[BaseModel]) -> None:
    m = _make(cls)
    first = next(iter(cls.model_fields))
    with pytest.raises(ValidationError):
        setattr(m, first, getattr(m, first))


def test_book_levels_are_decimal_tuples() -> None:
    m = _make(BookMsg)
    assert m.bids == ((Decimal("0.50"), Decimal(10)), (Decimal("0.49"), Decimal(5)))
    assert m.asks == ((Decimal("0.52"), Decimal(7)),)
    # exact text preserved: Decimal("0.50") keeps its exponent
    assert str(m.bids[0][0]) == "0.50"


def test_book_optional_fields_accept_none() -> None:
    m = _make(BookMsg, timestamp_ms=None, hash=None, bids=[], asks=[])
    assert m.timestamp_ms is None
    assert m.hash is None
    assert m.bids == ()
    assert m.asks == ()


def test_book_rejects_float_levels() -> None:
    with pytest.raises(ValidationError):
        _make(BookMsg, bids=[[0.5, "10"]])
    with pytest.raises(ValidationError):
        _make(BookMsg, asks=[["0.5", 10.0]])


@pytest.mark.parametrize(
    ("cls", "field"),
    [
        (PriceChangeEntry, "price"),
        (PriceChangeEntry, "size"),
        (LastTradeMsg, "price"),
        (LastTradeMsg, "size"),
        (TickSizeMsg, "old_tick_size"),
        (TickSizeMsg, "new_tick_size"),
        (BestBidAskMsg, "best_bid"),
    ],
)
def test_decimal_fields_reject_float_and_int(cls: type[BaseModel], field: str) -> None:
    with pytest.raises(ValidationError):
        _make(cls, **{field: 0.5})
    with pytest.raises(ValidationError):
        _make(cls, **{field: 1})


def test_decimal_fields_from_strings_are_exact() -> None:
    m = _make(LastTradeMsg, price="0.1", size="0.30")
    assert m.price == Decimal("0.1")
    assert m.size == Decimal("0.30")
    t = _make(TickSizeMsg)
    assert t.new_tick_size == Decimal("0.001")


def test_price_change_entry_side_is_side_enum_and_optional_bbo() -> None:
    e = _make(PriceChangeEntry, best_bid=None, best_ask=None, hash=None)
    assert e.side is Side.BUY
    assert e.best_bid is None
    assert e.best_ask is None
    with pytest.raises(ValidationError):
        _make(PriceChangeEntry, side="HOLD")


def test_price_change_msg_entries_are_tuple() -> None:
    m = _make(PriceChangeMsg)
    assert m.entries == (_make(PriceChangeEntry),)
    assert type(m.entries) is tuple


def test_last_trade_optional_fields() -> None:
    m = _make(LastTradeMsg, side=None, fee_rate_bps=None, transaction_hash=None)
    assert m.side is None
    assert m.fee_rate_bps is None
    assert m.transaction_hash is None
    assert _make(LastTradeMsg, side="BUY").model_dump()["side"] is Side.BUY


def test_last_trade_fee_rate_bps_stays_a_string() -> None:
    m = _make(LastTradeMsg, fee_rate_bps="25")
    assert m.fee_rate_bps == "25"


def test_timestamp_ms_is_int() -> None:
    assert type(_make(TickSizeMsg).timestamp_ms) is int
    with pytest.raises(ValidationError):
        _make(TickSizeMsg, timestamp_ms=1.5)


def test_new_market_and_resolved_asset_tuples() -> None:
    n = _make(NewMarketMsg)
    assert n.assets_ids == ("a", "b")
    r = _make(MarketResolvedMsg, winning_asset_id=None)
    assert r.assets_ids == ("a", "b")
    assert r.winning_asset_id is None


def test_malformed_carries_context() -> None:
    m = _make(Malformed, event_type="book", asset_ids=["a", "b"])
    assert m.error == "bad json"
    assert m.event_type == "book"
    assert m.asset_ids == ("a", "b")
    assert m.raw == "{"


@pytest.mark.parametrize(
    "cls",
    [
        BookMsg,
        PriceChangeMsg,
        LastTradeMsg,
        TickSizeMsg,
        BestBidAskMsg,
        NewMarketMsg,
        MarketResolvedMsg,
        UnknownMsg,
        Malformed,
    ],
)
def test_raw_is_required_on_every_type_that_has_it(cls: type[BaseModel]) -> None:
    data = dict(SAMPLES[cls])
    del data["raw"]
    with pytest.raises(ValidationError):
        cls.model_validate(data)


EXPECTED_FIELDS: dict[type[BaseModel], set[str]] = {
    BookMsg: {
        "market",
        "asset_id",
        "timestamp_ms",
        "hash",
        "bids",
        "asks",
        "raw",
        "epoch",
        "seq",
    },
    PriceChangeEntry: {
        "asset_id",
        "price",
        "size",
        "side",
        "hash",
        "best_bid",
        "best_ask",
        "epoch",
        "seq",
    },
    PriceChangeMsg: {"market", "timestamp_ms", "entries", "raw"},
    LastTradeMsg: {
        "market",
        "asset_id",
        "price",
        "size",
        "side",
        "fee_rate_bps",
        "timestamp_ms",
        "transaction_hash",
        "raw",
    },
    TickSizeMsg: {
        "market",
        "asset_id",
        "old_tick_size",
        "new_tick_size",
        "timestamp_ms",
        "raw",
    },
    BestBidAskMsg: {"market", "asset_id", "best_bid", "best_ask", "timestamp_ms", "raw"},
    NewMarketMsg: {"market", "assets_ids", "raw"},
    MarketResolvedMsg: {"market", "assets_ids", "winning_asset_id", "raw"},
    Pong: set(),
    UnknownMsg: {"event_type", "raw"},
    Malformed: {"error", "raw", "event_type", "asset_ids"},
}


@pytest.mark.parametrize("cls", list(EXPECTED_FIELDS))
def test_exact_field_set_matches_plan_2_4(cls: type[BaseModel]) -> None:
    assert set(cls.model_fields) == EXPECTED_FIELDS[cls]


def test_expected_field_table_covers_all_11_types() -> None:
    assert len(EXPECTED_FIELDS) == 11


# Decimal fields: finite but unbounded. Range checks belong to S5 (invalid_level), so one
# out-of-range entry must not turn the whole frame into Malformed.
DECIMAL_FIELDS: list[tuple[type[BaseModel], str]] = [
    (PriceChangeEntry, "price"),
    (PriceChangeEntry, "size"),
    (PriceChangeEntry, "best_bid"),
    (PriceChangeEntry, "best_ask"),
    (LastTradeMsg, "price"),
    (LastTradeMsg, "size"),
    (TickSizeMsg, "old_tick_size"),
    (TickSizeMsg, "new_tick_size"),
    (BestBidAskMsg, "best_bid"),
    (BestBidAskMsg, "best_ask"),
]


@pytest.mark.parametrize(("cls", "field"), DECIMAL_FIELDS)
@pytest.mark.parametrize("value", ["1.5", "-1", "0", "1", "0.001", "100", "0.50"])
def test_decimal_fields_accept_out_of_range_and_boundary_values(
    cls: type[BaseModel], field: str, value: str
) -> None:
    m = _make(cls, **{field: value})
    got = getattr(m, field)
    assert got == Decimal(value)
    assert str(got) == str(Decimal(value))  # exponent preserved


@pytest.mark.parametrize(("cls", "field"), DECIMAL_FIELDS)
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "sNaN", 0.5, 1, True])
def test_decimal_fields_reject_non_finite_floats_and_ints(
    cls: type[BaseModel], field: str, value: Any
) -> None:
    with pytest.raises(ValidationError):
        _make(cls, **{field: value})


@pytest.mark.parametrize("value", ["1.5", "-1", "0"])
def test_book_levels_accept_out_of_range_values(value: str) -> None:
    m = _make(BookMsg, bids=[[value, value]], asks=[[value, value]])
    assert m.bids == ((Decimal(value), Decimal(value)),)
    assert m.asks == ((Decimal(value), Decimal(value)),)


@pytest.mark.parametrize("value", ["NaN", "Infinity"])
def test_book_levels_reject_non_finite(value: str) -> None:
    with pytest.raises(ValidationError):
        _make(BookMsg, bids=[[value, "1"]])
    with pytest.raises(ValidationError):
        _make(BookMsg, asks=[["0.5", value]])


def test_out_of_range_entry_does_not_invalidate_sibling_entries() -> None:
    bad = {**ENTRY, "asset_id": "tok2", "price": "1.5"}
    m = _make(PriceChangeMsg, entries=[ENTRY, bad])
    assert [e.asset_id for e in m.entries] == ["tok1", "tok2"]
    assert m.entries[1].price == Decimal("1.5")


def test_msg_union_exported_and_covers_all_variants() -> None:
    assert hasattr(frames, "Msg")
    text = str(frames.Msg)
    for name in (
        "BookMsg",
        "PriceChangeMsg",
        "LastTradeMsg",
        "TickSizeMsg",
        "BestBidAskMsg",
        "NewMarketMsg",
        "MarketResolvedMsg",
        "Pong",
        "UnknownMsg",
        "Malformed",
    ):
        assert name in text
