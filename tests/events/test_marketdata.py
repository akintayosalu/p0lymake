"""S5: book and trade events (plan section 2.3, O6, O9, O12)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.events.marketdata import (
    BookDelta,
    BookDeltaPayload,
    BookSnapshot,
    BookSnapshotPayload,
    TradeObserved,
)
from polymake.events.primitives import Side
from tests.conftest import T0

RAW = '{"event_type":"book"}'


def _snap_payload(**kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xc",
        "local_seq": 1,
        "bids": [("0.08", "100"), ("0.09", "250")],
        "asks": [("0.99", "80"), ("0.98", "40")],
    }
    d.update(kw)
    return d


def _levels(raw: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"price": p, "size": s} for p, s in raw]


def _snap(**kw: Any) -> BookSnapshot:
    p = _snap_payload(**kw)
    p["bids"] = _levels(p["bids"])
    p["asks"] = _levels(p["asks"])
    return BookSnapshot.model_validate({"ts": T0, "source": "marketdata", "payload": p})


def _delta_payload(**kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xc",
        "local_seq": 2,
        "changes": [{"side": "SELL", "price": "0.52", "size": "0"}],
    }
    d.update(kw)
    return d


def _delta(**kw: Any) -> BookDelta:
    return BookDelta.model_validate(
        {"ts": T0, "source": "marketdata", "payload": _delta_payload(**kw)}
    )


def _trade_payload(**kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xc",
        "price": "0.535",
        "size": "10",
        "side": Side.BUY,
        "origin": "clob_ws",
    }
    d.update(kw)
    return d


def _trade(**kw: Any) -> TradeObserved:
    return TradeObserved.model_validate(
        {"ts": T0, "source": "marketdata", "payload": _trade_payload(**kw)}
    )


# 1 to 4: snapshot shape


def test_snapshot_keeps_level_order() -> None:
    p = _snap().payload
    assert [(str(lv.price), str(lv.size)) for lv in p.bids] == [("0.08", "100"), ("0.09", "250")]
    assert [(str(lv.price), str(lv.size)) for lv in p.asks] == [("0.99", "80"), ("0.98", "40")]
    assert p.local_seq == 1


@pytest.mark.parametrize(
    ("bids", "asks"),
    [
        ([], []),
        ([("0.5", "1")], []),
        ([], [("0.6", "1")]),
    ],
)
def test_empty_and_one_sided_books(
    bids: list[tuple[str, str]], asks: list[tuple[str, str]]
) -> None:
    p = _snap(bids=bids, asks=asks).payload
    assert len(p.bids) == len(bids)
    assert len(p.asks) == len(asks)


@pytest.mark.parametrize(("price", "size"), [("1.5", "1"), ("0.5", "-1")])
def test_bad_level_rejected(price: str, size: str) -> None:
    with pytest.raises(ValidationError):
        _snap(bids=[(price, size)])


def test_crossed_book_builds() -> None:
    p = _snap(bids=[("0.60", "1")], asks=[("0.55", "1")]).payload
    assert p.bids[0].price > p.asks[0].price


# 5 and 6: optional fields


def test_book_optionals_default_none() -> None:
    p = _snap().payload
    assert p.hash is None
    assert p.exchange_timestamp_ms is None
    assert p.best_bid is None
    assert p.best_ask is None
    assert p.raw is None


def test_book_optionals_kept() -> None:
    p = _snap(
        hash="0xabc",
        exchange_timestamp_ms=1795780800123,
        best_bid="0.09",
        best_ask="0.98",
        raw=RAW,
    ).payload
    assert p.hash == "0xabc"
    assert p.exchange_timestamp_ms == 1795780800123
    assert isinstance(p.best_bid, Decimal)
    assert p.best_bid == Decimal("0.09")
    assert p.best_ask == Decimal("0.98")
    assert p.raw == RAW


@pytest.mark.parametrize(
    "kw",
    [
        {"exchange_timestamp_ms": -1},
        {"best_ask": "1.2"},
        {"best_bid": 0.5},
        {"best_bid": 1},
    ],
)
def test_book_optional_validation(kw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _snap(**kw)


def test_exchange_timestamp_zero_ok() -> None:
    assert _snap(exchange_timestamp_ms=0).payload.exchange_timestamp_ms == 0


# 7: local_seq


def test_local_seq_required() -> None:
    p = _snap_payload()
    del p["local_seq"]
    p["bids"] = _levels(p["bids"])
    p["asks"] = _levels(p["asks"])
    with pytest.raises(ValidationError):
        BookSnapshot.model_validate({"ts": T0, "source": "marketdata", "payload": p})
    d = _delta_payload()
    del d["local_seq"]
    with pytest.raises(ValidationError):
        BookDelta.model_validate({"ts": T0, "source": "marketdata", "payload": d})


@pytest.mark.parametrize("seq", [0, -3])
def test_local_seq_must_be_positive(seq: int) -> None:
    with pytest.raises(ValidationError):
        _snap(local_seq=seq)
    with pytest.raises(ValidationError):
        _delta(local_seq=seq)


def test_local_seq_7_builds() -> None:
    assert _snap(local_seq=7).payload.local_seq == 7
    assert _delta(local_seq=7).payload.local_seq == 7


# 8: is_snapshot literal


def test_is_snapshot_literals() -> None:
    assert _snap().payload.is_snapshot is True
    assert _delta().payload.is_snapshot is False
    with pytest.raises(ValidationError):
        _snap(is_snapshot=False)
    with pytest.raises(ValidationError):
        _delta(is_snapshot=True)


def test_event_type_defaults() -> None:
    assert _snap().type == "book.snapshot"
    assert _delta().type == "book.delta"
    assert _trade().type == "trade.observed"


# 9 to 11: delta


def test_delta_requires_changes() -> None:
    with pytest.raises(ValidationError):
        _delta(changes=[])


def test_delta_removal_change() -> None:
    c = _delta().payload.changes[0]
    assert c.side is Side.SELL
    assert c.price == Decimal("0.52")
    assert c.size == Decimal("0")


def test_delta_crossed_top_of_book_builds() -> None:
    p = _delta(best_bid="0.60", best_ask="0.55").payload
    assert p.best_bid == Decimal("0.60")
    assert p.best_ask == Decimal("0.55")


def test_no_exchange_sequence_field() -> None:
    for model in (BookDeltaPayload, BookSnapshotPayload):
        assert "sequence" not in model.model_fields
        assert "seq" not in model.model_fields


def test_negative_change_size_rejected() -> None:
    with pytest.raises(ValidationError):
        _delta(changes=[{"side": "BUY", "price": "0.5", "size": "-1"}])


# 12 to 14: trade


def test_trade_minimal() -> None:
    p = _trade().payload
    assert p.price == Decimal("0.535")
    assert p.size == Decimal("10")
    assert p.side is Side.BUY
    assert p.origin == "clob_ws"
    for name in (
        "source_ts",
        "trade_id",
        "maker_address",
        "taker_address",
        "tx_hash",
        "raw",
    ):
        assert getattr(p, name) is None


def test_trade_rejections() -> None:
    with pytest.raises(ValidationError):
        _trade(size="0")
    with pytest.raises(ValidationError):
        _trade(origin="other")
    with pytest.raises(ValidationError):
        _trade(price=0.5)


def test_trade_side_none_and_data_api_origin() -> None:
    assert _trade(side=None).payload.side is None
    assert _trade(origin="data_api").payload.origin == "data_api"


def test_trade_source_ts_utc_microseconds() -> None:
    p = _trade(source_ts="2026-11-27T11:59:59.250+00:00").payload
    assert p.source_ts == datetime(2026, 11, 27, 11, 59, 59, 250000, tzinfo=UTC)
    assert p.source_ts is not None
    assert p.source_ts.microsecond == 250000
    assert p.source_ts.utcoffset() is not None


def test_trade_source_ts_naive_rejected() -> None:
    with pytest.raises(ValidationError):
        _trade(source_ts="2026-11-27T11:59:59.250")


def test_trade_raw_verbatim() -> None:
    raw = '{"price": "0.535",  "x":1}'
    assert _trade(raw=raw).payload.raw == raw


# 15: tuples


def test_collections_are_tuples() -> None:
    s = _snap().payload
    assert isinstance(s.bids, tuple)
    assert isinstance(s.asks, tuple)
    assert isinstance(_delta().payload.changes, tuple)


# frozen


def test_payloads_frozen() -> None:
    p = _trade().payload
    with pytest.raises(ValidationError):
        p.size = Decimal("1")  # pyright: ignore[reportAttributeAccessIssue]


# fixed-width and strictness additions


@pytest.mark.parametrize("seq", [True, 1.0, 2.5, "1", "7"])
def test_local_seq_is_strict_int(seq: Any) -> None:
    with pytest.raises(ValidationError):
        _snap(local_seq=seq)
    with pytest.raises(ValidationError):
        _delta(local_seq=seq)


@pytest.mark.parametrize("bad", [1795780800, 1795780800.5])
def test_source_ts_rejects_unix_timestamps(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _trade(source_ts=bad)


@pytest.mark.parametrize("flag", [True, False])
def test_bool_rejected_for_price_and_size_fields(flag: bool) -> None:
    with pytest.raises(ValidationError):
        _trade(price=flag)
    with pytest.raises(ValidationError):
        _trade(size=flag)
    with pytest.raises(ValidationError):
        _snap(best_bid=flag)
    with pytest.raises(ValidationError):
        _snap(bids=[(flag, "1")])
    with pytest.raises(ValidationError):
        _delta(changes=[{"side": "BUY", "price": "0.5", "size": flag}])


def test_str_values_validate_for_each_field_family() -> None:
    # O9: strings work through model_validate for PriceLevel, LevelChange, best_*, trade.
    s = _snap(best_bid="0.09", best_ask="0.98").payload
    assert s.bids[0].price == Decimal("0.08")
    assert s.bids[0].size == Decimal("100")
    assert s.best_bid == Decimal("0.09")
    assert _delta().payload.changes[0].price == Decimal("0.52")
    assert _trade().payload.price == Decimal("0.535")
    assert _trade().payload.size == Decimal("10")


def test_negative_zero_normalised_in_payload_fields() -> None:
    lvl = _snap(bids=[("0.5", "-0.00")]).payload.bids[0]
    assert str(lvl.size) == "0.00"
    assert not lvl.size.is_signed()
    ch = _delta(changes=[{"side": "BUY", "price": "-0", "size": "-0"}]).payload.changes[0]
    assert (str(ch.price), str(ch.size)) == ("0", "0")
    assert str(_snap(best_bid="-0").payload.best_bid) == "0"


@pytest.mark.parametrize("zero", ["0", "-0", "-0.00", Decimal("-0")])
def test_positive_size_rejects_any_zero_including_negative_zero(zero: Any) -> None:
    with pytest.raises(ValidationError):
        _trade(size=zero)


@pytest.mark.parametrize("bad", [True, False, 5.0, "123"])
def test_exchange_timestamp_ms_is_strict_int(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _snap(exchange_timestamp_ms=bad)
    with pytest.raises(ValidationError):
        BookDeltaPayload.model_validate(_delta_payload(exchange_timestamp_ms=bad))


def test_exchange_timestamp_ms_accepts_int() -> None:
    assert _snap(exchange_timestamp_ms=1795780800123).payload.exchange_timestamp_ms == (
        1795780800123
    )
    p = BookDeltaPayload.model_validate(_delta_payload(exchange_timestamp_ms=1795780800123))
    assert p.exchange_timestamp_ms == 1795780800123


@pytest.mark.parametrize("bad", ["1795780800", "1795780800123", "0.10", " 1795780800 "])
def test_trade_source_ts_rejects_numeric_string(bad: str) -> None:
    from polymake.events.marketdata import TradePayload

    base: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xc",
        "price": "0.5",
        "size": "10",
        "side": "BUY",
        "origin": "clob_ws",
    }
    with pytest.raises(ValidationError):
        TradePayload.model_validate({**base, "source_ts": bad})
    ok = TradePayload.model_validate({**base, "source_ts": "2026-11-29T12:00:00Z"})
    assert ok.source_ts == datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


# ---- S1 (market-data plan 2.2, MD6): book.tick_size_changed

TICK_RAW = (
    '{"event_type":"tick_size_change", "asset_id":"tokA","market":"0xcond1",'
    '"old_tick_size":"0.01","new_tick_size":"0.001","timestamp":"1795983603316"}'
)


def _tick_payload(**kw: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "token_id": "tokA",
        "condition_id": "0xcond1",
        "old_tick_size": "0.01",
        "new_tick_size": "0.001",
        "exchange_timestamp_ms": 1795983603316,
        "raw": TICK_RAW,
    }
    d.update(kw)
    return d


def _tick(**kw: Any) -> Any:
    from polymake.events.marketdata import TickSizeChanged

    return TickSizeChanged.model_validate(
        {"ts": T0, "source": "marketdata", "payload": _tick_payload(**kw)}
    )


def test_c8_tick_size_changed_builds_and_keeps_raw_verbatim() -> None:
    e = _tick()
    p = e.payload
    assert e.type == "book.tick_size_changed"
    assert e.schema_version == 1
    assert p.old_tick_size == Decimal("0.01")
    assert p.new_tick_size == Decimal("0.001")
    assert str(p.new_tick_size) == "0.001"
    assert p.exchange_timestamp_ms == 1795983603316
    assert p.raw == TICK_RAW  # note the odd space after the first comma: byte-for-byte


def test_c8_tick_size_changed_optionals_default_none() -> None:
    from polymake.events.marketdata import TickSizeChangedPayload

    p = TickSizeChangedPayload.model_validate(
        {
            "token_id": "tokA",
            "condition_id": "0xcond1",
            "old_tick_size": "0.01",
            "new_tick_size": "0.001",
        }
    )
    assert p.exchange_timestamp_ms is None
    assert p.raw is None


@pytest.mark.parametrize("field", ["old_tick_size", "new_tick_size"])
@pytest.mark.parametrize("bad", ["0", "-0", "0.00", "-0.01"])
def test_c8_tick_sizes_must_be_positive(field: str, bad: str) -> None:
    with pytest.raises(ValidationError):
        _tick(**{field: bad})


@pytest.mark.parametrize("field", ["old_tick_size", "new_tick_size"])
@pytest.mark.parametrize("bad", [0.01, 0.001, 1, True])
def test_c8_tick_sizes_reject_float_int_bool(field: str, bad: Any) -> None:
    with pytest.raises(ValidationError):
        _tick(**{field: bad})


@pytest.mark.parametrize("bad", ["1.5", "abc", ""])
def test_c8_tick_size_rejects_garbage_strings(bad: str) -> None:
    with pytest.raises(ValidationError):
        _tick(new_tick_size=bad)


def test_c8_tick_size_changed_requires_ids_and_sizes() -> None:
    for field in ("token_id", "condition_id", "old_tick_size", "new_tick_size"):
        p = _tick_payload()
        del p[field]
        from polymake.events.marketdata import TickSizeChanged

        with pytest.raises(ValidationError):
            TickSizeChanged.model_validate({"ts": T0, "source": "marketdata", "payload": p})


@pytest.mark.parametrize("bad", [-1, True, 5.0, "1795983603316"])
def test_c8_tick_exchange_timestamp_ms_is_strict_non_negative_int(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _tick(exchange_timestamp_ms=bad)


def test_c8_tick_exchange_timestamp_zero_ok() -> None:
    assert _tick(exchange_timestamp_ms=0).payload.exchange_timestamp_ms == 0


def test_c8_tick_size_changed_has_no_local_seq_or_book_fields() -> None:
    from polymake.events.marketdata import TickSizeChangedPayload

    for name in ("local_seq", "hash", "best_bid", "best_ask", "is_snapshot"):
        assert name not in TickSizeChangedPayload.model_fields
    with pytest.raises(ValidationError):
        _tick(local_seq=1)


def test_c8_tick_size_changed_frozen_forbids_extra() -> None:
    from polymake.events.marketdata import TickSizeChangedPayload

    assert TickSizeChangedPayload.model_config.get("extra") == "forbid"
    with pytest.raises(ValidationError):
        _tick().payload.raw = "x"  # pyright: ignore[reportAttributeAccessIssue]


def test_c8_tick_size_changed_naive_ts_rejected() -> None:
    from polymake.events.marketdata import TickSizeChanged

    with pytest.raises(ValidationError):
        TickSizeChanged.model_validate(
            {
                "ts": "2026-11-27T12:00:00",
                "source": "marketdata",
                "payload": _tick_payload(),
            }
        )


def test_c8_tick_size_changed_codec_round_trip_keeps_decimal_exponent() -> None:
    from polymake.events.registry import dump_event, parse_event

    e = _tick(old_tick_size="0.010")
    back = parse_event(dump_event(e))
    assert back == e
    assert str(back.payload.old_tick_size) == "0.010"  # type: ignore[attr-defined]
    assert '"old_tick_size":"0.010"' in dump_event(e)
