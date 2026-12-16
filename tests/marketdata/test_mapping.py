"""S5 after M5b: the frame mapping that is left once the legacy path is deleted.

``map_message`` and its helpers are gone (RA1, SA6); the remaining S5 facts (trades, tick sizes,
drops, the MD5 log line, ranges) are checked through ``map_inputs(msg, *, subscribed,
received_at)``, which stamps events with ``received_at``. Book and change inputs are tested in
``test_map_inputs.py``. The last section checks the deletions (M5 acceptance criterion 12).
"""

from __future__ import annotations

import ast
import logging
from collections import Counter
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polymake.events import TickSizeChanged, TradeObserved, dump_event, parse_event
from polymake.events.primitives import Component, Side
from polymake.marketdata import mapping as mapping_module
from polymake.marketdata.frames import (
    BestBidAskMsg,
    LastTradeMsg,
    Malformed,
    Msg,
    Pong,
    TickSizeMsg,
    UnknownMsg,
    parse_frame,
)
from polymake.marketdata.mapping import InputResult, map_inputs

from ..conftest import T0
from . import ws_helpers as h


def _map(msg: Msg, subscribed: Collection[str], at: datetime = T0) -> InputResult:
    return map_inputs(msg, subscribed=subscribed, received_at=at)


def _only(text: str) -> Msg:
    (msg,) = parse_frame(text)
    return msg


# --- criterion 8: trade ----------------------------------------------------------------------


def test_c8_trade_observed() -> None:
    data = h.trade_frame()
    r = _map(_only(data), [h.TRADE_TOKEN])
    assert r.inputs == ()
    (ev,) = r.events
    assert isinstance(ev, TradeObserved)
    p = ev.payload
    expected = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=1795983221375)
    assert p.source_ts == expected
    assert p.source_ts is not None
    assert p.source_ts.microsecond == 375000
    assert p.token_id == h.TRADE_TOKEN
    assert p.condition_id == h.obj(data)["market"]
    assert p.price == Decimal("0.65")
    assert p.size == Decimal("10002")
    assert p.side is Side.BUY
    assert p.tx_hash == h.obj(data)["transaction_hash"]
    assert p.origin == "clob_ws"
    assert p.raw == data
    assert p.trade_id is None
    assert p.maker_address is None
    assert p.taker_address is None
    assert ev.source is Component.MARKETDATA
    assert ev.ts == T0  # received_at, not the exchange time


def test_c8_trade_without_side_maps_side_none() -> None:
    d = h.obj(h.trade_frame())
    del d["side"]
    (ev,) = _map(_only(h.dumps(d)), [h.TRADE_TOKEN]).events
    assert isinstance(ev, TradeObserved)
    assert ev.payload.side is None


# --- criterion 9: zero-size trade ------------------------------------------------------------


@pytest.mark.parametrize("size", ["0", "0.000"])
def test_c9_zero_size_trade_dropped(size: str) -> None:
    d = h.obj(h.trade_frame())
    d["size"] = size
    r = _map(_only(h.dumps(d)), [h.TRADE_TOKEN])
    assert r.events == ()
    assert r.dropped["zero_size_trade"] == 1
    assert sum(r.dropped.values()) == 1


# --- criterion 10: tick size -----------------------------------------------------------------


def test_c10_tick_size_changed() -> None:
    data = h.tick_size_frame()
    r = _map(_only(data), [h.TICK_TOKEN_1])
    (ev,) = r.events
    assert isinstance(ev, TickSizeChanged)
    p = ev.payload
    assert p.token_id == h.TICK_TOKEN_1
    assert p.condition_id == h.obj(data)["market"]
    assert p.old_tick_size == Decimal("0.01")
    assert p.new_tick_size == Decimal("0.001")
    assert str(p.new_tick_size) == "0.001"
    assert p.exchange_timestamp_ms == 1795983603316
    assert p.raw == data
    assert ev.source is Component.MARKETDATA
    assert ev.ts == T0


# --- criterion 11: no-event kinds ------------------------------------------------------------


def _market_resolved() -> Msg:
    return _only(
        h.dumps(
            {
                "market": "0xabc",
                "assets_ids": [h.HEAT, h.CAVS],
                "winning_asset_id": h.HEAT,
                "timestamp": "1795983603316",
                "event_type": "market_resolved",
            }
        )
    )


def _kinds() -> list[Msg]:
    return [
        _only(h.best_bid_ask_frame()),
        _only(h.new_market_frame()),
        _market_resolved(),
        UnknownMsg(event_type="foo", raw="{}"),
        Malformed(error="x", raw="{", event_type=None, asset_ids=()),
        Pong(),
    ]


@pytest.mark.parametrize("i", range(6))
def test_c11_no_event_kinds_are_counted_once(i: int) -> None:
    r = _map(_kinds()[i], [h.TRADE_TOKEN, h.HEAT, h.CAVS])
    assert (r.inputs, r.events) == ((), ())
    assert sum(r.dropped.values()) == 1
    assert r.resync_tokens == frozenset()


def test_c11_distinct_kinds_use_distinct_keys() -> None:
    keys = {next(iter(_map(m, [h.TRADE_TOKEN]).dropped)) for m in _kinds()}
    assert len(keys) == 6


def test_c11_md5_drop_is_logged_at_debug(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        _map(_only(h.best_bid_ask_frame()), [h.TRADE_TOKEN])
    debug = [rec for rec in caplog.records if rec.levelno == logging.DEBUG]
    assert debug
    assert all(rec.name == "polymake.marketdata.mapping" for rec in debug)
    assert not any(rec.levelno >= logging.WARNING for rec in caplog.records)


def test_c11_best_bid_ask_is_not_marked_unsubscribed_or_resync() -> None:
    msg = BestBidAskMsg(
        market="m", asset_id="A", best_bid=None, best_ask=None, timestamp_ms=1, raw="{}"
    )
    r = _map(msg, [])
    assert (r.inputs, r.events) == ((), ())
    assert r.resync_tokens == frozenset()


# --- criterion 14: serialisation round trip --------------------------------------------------


def test_c14_trade_and_tick_events_round_trip() -> None:
    events = [
        *_map(_only(h.trade_frame()), [h.TRADE_TOKEN]).events,
        *_map(_only(h.tick_size_frame()), [h.TICK_TOKEN_1]).events,
    ]
    assert len(events) == 2
    for e in events:
        assert parse_event(dump_event(e)) == e


# --- criterion 16: tick size range -----------------------------------------------------------


def _tick(old: str, new: str) -> TickSizeMsg:
    return TickSizeMsg(
        market="0xm",
        asset_id="A",
        old_tick_size=Decimal(old),
        new_tick_size=Decimal(new),
        timestamp_ms=1,
        raw="{}",
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("0.01", "0"),
        ("0.01", "-0.001"),
        ("0.01", "1.5"),
        ("0.01", "1.0001"),
        ("0", "0.001"),
        ("-0.01", "0.001"),
        ("2", "0.001"),
        ("0", "0"),
    ],
)
def test_c16_tick_out_of_range_dropped_without_exception(old: str, new: str) -> None:
    r = _map(_tick(old, new), ["A"])
    assert r.events == ()
    assert r.dropped["invalid_tick_size"] == 1
    assert sum(r.dropped.values()) == 1


@pytest.mark.parametrize(("old", "new"), [("0.01", "1"), ("1", "0.001"), ("0.0001", "0.01")])
def test_c16_tick_boundary_values_are_valid(old: str, new: str) -> None:
    r = _map(_tick(old, new), ["A"])
    (ev,) = r.events
    assert isinstance(ev, TickSizeChanged)
    assert ev.payload.old_tick_size == Decimal(old)
    assert ev.payload.new_tick_size == Decimal(new)
    assert r.dropped == Counter()


def test_c16_invalid_tick_for_unsubscribed_asset_never_raises() -> None:
    r = _map(_tick("0", "0"), [])
    assert r.events == ()
    assert sum(r.dropped.values()) == 1


# --- review round: hardening -----------------------------------------------------------------


def _trade(
    price: str = "0.5", size: str = "10", ts: int = 1795983221375, asset: str = "A"
) -> LastTradeMsg:
    return LastTradeMsg(
        market="0xm",
        asset_id=asset,
        price=Decimal(price),
        size=Decimal(size),
        side=Side.BUY,
        fee_rate_bps="0",
        timestamp_ms=ts,
        transaction_hash="0xtx",
        raw="RAWTRADE",
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"price": "1.5"},
        {"price": "-0.1"},
        {"size": "-1"},
        {"size": "1e309"},
        {"size": "9" * 309},
        {"ts": 253402300800000},
        {"ts": 10**29},
    ],
)
def test_invalid_trade_dropped_without_resync(kwargs: dict[str, Any]) -> None:
    r = _map(_trade(**kwargs), ["A"])
    assert r.events == ()
    assert r.dropped["invalid_trade"] == 1
    assert sum(r.dropped.values()) == 1
    assert r.resync_tokens == frozenset()


def test_unsubscribed_trade_and_tick_are_dropped() -> None:
    for text in (h.trade_frame(), h.tick_size_frame()):
        r = _map(_only(text), [])
        assert r.events == ()
        assert r.dropped["unsubscribed_asset"] == 1


# --- M5b deletions (criterion 12) ------------------------------------------------------------

_GONE = [
    "map_message",
    "_numbered",
    "_delta_payload",
    "_price_level",
    "_price_levels",
    "MapResult",
    "_map_book",
    "_map_price_change",
    "_level_change",
    "_valid_best",
    "_valid_price",
    "_counter",
    "_drop",
    "_drop_custom_feature",
    "_map_trade",
    "_map_tick_size",
    "BookSn" + "apshot",
    "Book" + "Delta",
    "Level" + "Change",
]


@pytest.mark.parametrize("name", _GONE)
def test_legacy_mapping_names_are_gone(name: str) -> None:
    assert not hasattr(mapping_module, name)
    tree = ast.parse(Path(str(mapping_module.__file__)).read_text())
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    used |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    used |= {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.ClassDef)}
    assert name not in used


def test_kept_mapping_helpers_survive() -> None:
    for name in ("map_inputs", "_trade_payload", "_valid_tick", "_epoch_ms"):
        assert hasattr(mapping_module, name), name
