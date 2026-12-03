"""S5: frame-to-event mapping and ``local_seq`` (plan docs/plans/phase1-marketdata.md, S5).

Interface under test (``polymake.marketdata.mapping``):
- ``SeqCounter().next(token_id: str) -> int``
- ``map_message(msg, *, subscribed: Collection[str], seq: SeqCounter, clock: Clock) -> MapResult``
- ``MapResult(events: tuple[EventBase, ...], dropped: Counter[str], resync_tokens: frozenset[str])``
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from polymake.events import (
    BookDelta,
    BookSnapshot,
    TickSizeChanged,
    TradeObserved,
    dump_event,
    parse_event,
)
from polymake.events.base import EventBase
from polymake.events.primitives import Component, Side
from polymake.marketdata.frames import (
    BestBidAskMsg,
    BookMsg,
    LastTradeMsg,
    Malformed,
    Msg,
    Pong,
    PriceChangeEntry,
    PriceChangeMsg,
    TickSizeMsg,
    UnknownMsg,
    parse_frame,
)
from polymake.marketdata.mapping import MapResult, SeqCounter, map_message

from ..conftest import T0, FixedClock, StepClock
from . import ws_helpers as h

BOTH = (h.PC_TOKEN_A, h.PC_TOKEN_B)


def _map(
    msg: Msg,
    subscribed: Collection[str],
    seq: SeqCounter | None = None,
    clock: Any = None,
) -> MapResult:
    return map_message(
        msg,
        subscribed=subscribed,
        seq=seq if seq is not None else SeqCounter(),
        clock=clock if clock is not None else FixedClock(),
    )


def _only(text: str) -> Msg:
    (msg,) = parse_frame(text)
    return msg


def _entry(
    asset: str,
    price: str,
    size: str = "10",
    side: Side = Side.BUY,
    hash_: str | None = "h",
    best_bid: str | None = "0.4",
    best_ask: str | None = "0.6",
) -> PriceChangeEntry:
    return PriceChangeEntry(
        asset_id=asset,
        price=Decimal(price),
        size=Decimal(size),
        side=side,
        hash=hash_,
        best_bid=None if best_bid is None else Decimal(best_bid),
        best_ask=None if best_ask is None else Decimal(best_ask),
    )


def _pc(*entries: PriceChangeEntry) -> PriceChangeMsg:
    return PriceChangeMsg(market="0xm", timestamp_ms=1000, entries=entries, raw="RAWFRAME")


def _book(asset: str, bids: Any = (), asks: Any = (), raw: str = "RAWBOOK") -> BookMsg:
    return BookMsg(
        market="0xm",
        asset_id=asset,
        timestamp_ms=5,
        hash="bh",
        bids=tuple(bids),
        asks=tuple(asks),
        raw=raw,
    )


def _delta(r: MapResult, i: int = 0) -> BookDelta:
    ev = r.events[i]
    assert isinstance(ev, BookDelta)
    return ev


def _snap(r: MapResult, i: int = 0) -> BookSnapshot:
    ev = r.events[i]
    assert isinstance(ev, BookSnapshot)
    return ev


# --- SeqCounter (CF2) ------------------------------------------------------------------------


def test_seq_counter_starts_at_one_per_token_and_steps_by_one() -> None:
    seq = SeqCounter()
    assert [seq.next("A") for _ in range(3)] == [1, 2, 3]
    assert seq.next("B") == 1
    assert seq.next("A") == 4


def test_seq_counters_are_independent_instances() -> None:
    a, b = SeqCounter(), SeqCounter()
    a.next("A")
    assert b.next("A") == 1


# --- criterion 1 -----------------------------------------------------------------------------


def test_c1_first_game_book_becomes_snapshot() -> None:
    data = h.game_dump()
    book = parse_frame(data)[0]
    assert isinstance(book, BookMsg)
    r = _map(book, [h.GAME_TOKEN_1, h.GAME_TOKEN_2], clock=FixedClock())
    assert isinstance(r, MapResult)
    assert isinstance(r.events, tuple)
    assert isinstance(r.dropped, Counter)
    assert isinstance(r.resync_tokens, frozenset)
    assert len(r.events) == 1
    ev = _snap(r)
    p = ev.payload
    assert p.local_seq == 1
    assert p.token_id == book.asset_id
    assert p.condition_id == book.market
    assert p.hash == book.hash
    assert p.exchange_timestamp_ms == book.timestamp_ms
    assert tuple((x.price, x.size) for x in p.bids) == book.bids
    assert tuple((x.price, x.size) for x in p.asks) == book.asks
    assert p.bids[0].price == Decimal("0.01")  # order kept (worst first)
    assert p.best_bid is None
    assert p.best_ask is None
    assert p.is_snapshot is True
    assert p.raw == book.raw
    assert p.raw is not None
    assert p.raw != data
    assert p.raw in data
    assert ev.source is Component.MARKETDATA
    assert ev.ts == T0
    assert r.dropped == Counter()
    assert r.resync_tokens == frozenset()


def test_c1_empty_book_sides_map_to_empty_levels() -> None:
    r = _map(_book("A"), ["A"])
    assert _snap(r).payload.bids == ()
    assert _snap(r).payload.asks == ()


# --- criteria 2 and 3: CF2 ---------------------------------------------------------------------


def test_c2_seq_snapshot_then_three_deltas_and_second_token() -> None:
    seq = SeqCounter()
    sub = ["A", "B"]
    got = [_snap(_map(_book("A"), sub, seq)).payload.local_seq]
    for i in range(3):
        r = _map(_pc(_entry("A", f"0.{i + 1}")), sub, seq)
        got.append(_delta(r).payload.local_seq)
    assert got == [1, 2, 3, 4]
    assert _snap(_map(_book("B"), sub, seq)).payload.local_seq == 1


def test_c3_seq_survives_resync_unsubscribe_and_new_run_resets() -> None:
    seq = SeqCounter()
    for _ in range(4):
        _map(_book("A"), ["A"], seq)
    assert _snap(_map(_book("A"), ["A"], seq)).payload.local_seq == 5
    assert _delta(_map(_pc(_entry("A", "0.3")), ["A"], seq)).payload.local_seq == 6
    # unsubscribed in between: the dropped message uses no number
    assert _map(_book("A"), [], seq).events == ()
    # re-subscribed
    assert _snap(_map(_book("A"), ["A"], seq)).payload.local_seq == 7
    assert _snap(_map(_book("A"), ["A"], SeqCounter())).payload.local_seq == 1


def test_c3_dropped_invalid_level_delta_does_not_consume_a_number() -> None:
    seq = SeqCounter()
    _map(_pc(_entry("A", "1.5")), ["A"], seq)
    assert _snap(_map(_book("A"), ["A"], seq)).payload.local_seq == 1


# --- criterion 4: price_change split ---------------------------------------------------------


def test_c4_two_entry_price_change_gives_two_deltas_in_order() -> None:
    data = h.price_change_frame()
    msg = _only(data)
    assert isinstance(msg, PriceChangeMsg)
    r = _map(msg, BOTH)
    assert len(r.events) == 2
    a, b = _delta(r, 0), _delta(r, 1)
    for ev, entry in ((a, msg.entries[0]), (b, msg.entries[1])):
        p = ev.payload
        assert p.token_id == entry.asset_id
        assert p.condition_id == msg.market
        assert len(p.changes) == 1
        assert p.changes[0].side is entry.side
        assert p.changes[0].price == entry.price
        assert p.changes[0].size == entry.size
        assert p.hash == entry.hash
        assert p.best_bid == entry.best_bid
        assert p.best_ask == entry.best_ask
        assert p.exchange_timestamp_ms == 1795983603314
        assert p.raw == data
        assert p.is_snapshot is False
        assert p.local_seq == 1
        assert ev.source is Component.MARKETDATA
    assert a.payload.token_id == h.PC_TOKEN_A
    assert a.payload.changes[0].price == Decimal("0.15")
    assert a.payload.changes[0].size == Decimal("3075.33")
    assert b.payload.changes[0].side is Side.SELL
    assert b.payload.best_bid == Decimal("0.74")


def test_c4_absolute_size_is_passed_through_not_accumulated() -> None:
    # W-ABS: the same level twice keeps each message's size as sent.
    seq = SeqCounter()
    r1 = _map(_pc(_entry("A", "0.2", size="100")), ["A"], seq)
    r2 = _map(_pc(_entry("A", "0.2", size="40")), ["A"], seq)
    assert _delta(r1).payload.changes[0].size == Decimal("100")
    assert _delta(r2).payload.changes[0].size == Decimal("40")


def test_c4_none_best_fields_stay_none() -> None:
    r = _map(_pc(_entry("A", "0.2", best_bid=None, best_ask=None)), ["A"])
    assert _delta(r).payload.best_bid is None
    assert _delta(r).payload.best_ask is None


def test_c4_w_sentinel_values_are_passed_through_unchanged() -> None:
    # The mapper must not interpret "0"/"1" as empty; S6/CF15 consumers do (W-SENTINEL).
    r = _map(_pc(_entry("A", "0.2", best_bid="0", best_ask="1")), ["A"])
    assert _delta(r).payload.best_bid == Decimal("0")
    assert _delta(r).payload.best_ask == Decimal("1")


# --- criterion 5: several entries for one asset ----------------------------------------------


def _dup_frame(order: str) -> PriceChangeMsg:
    msg = _only(h.price_change_frame())
    assert isinstance(msg, PriceChangeMsg)
    e1, e2 = msg.entries
    dup = e1.model_copy(
        update={
            "price": Decimal("0.14"),
            "size": Decimal("7"),
            "hash": "second",
            "best_bid": Decimal("0.2"),
            "best_ask": Decimal("0.3"),
        }
    )
    entries = (e1, dup, e2) if order == "adjacent" else (e1, e2, dup)
    return msg.model_copy(update={"entries": entries})


@pytest.mark.parametrize("order", ["adjacent", "interleaved"])
def test_c5_duplicate_asset_entries_merge_into_one_delta(order: str) -> None:
    msg = _dup_frame(order)
    r = _map(msg, BOTH)
    assert len(r.events) == 2
    a, b = _delta(r, 0), _delta(r, 1)
    assert a.payload.token_id == h.PC_TOKEN_A  # ordered by first entry
    assert b.payload.token_id == h.PC_TOKEN_B
    assert [(c.price, c.size) for c in a.payload.changes] == [
        (Decimal("0.15"), Decimal("3075.33")),
        (Decimal("0.14"), Decimal("7")),
    ]
    assert a.payload.hash == "second"
    assert a.payload.best_bid == Decimal("0.2")
    assert a.payload.best_ask == Decimal("0.3")
    assert len(b.payload.changes) == 1
    assert a.payload.local_seq == 1  # one delta, one number
    assert a.payload.raw == msg.raw


# --- criterion 6: unsubscribed ----------------------------------------------------------------


def test_c6_only_first_asset_subscribed() -> None:
    msg = _only(h.price_change_frame())
    assert isinstance(msg, PriceChangeMsg)
    seq = SeqCounter()
    r = _map(msg, [h.PC_TOKEN_A], seq)
    assert len(r.events) == 1
    assert _delta(r).payload.token_id == h.PC_TOKEN_A
    assert r.dropped["unsubscribed_asset"] == 1
    assert r.resync_tokens == frozenset()
    assert seq.next(h.PC_TOKEN_B) == 1  # untouched


def test_c6_nothing_subscribed_drops_everything_without_events() -> None:
    msg = _only(h.price_change_frame())
    assert isinstance(msg, PriceChangeMsg)
    r = _map(msg, [])
    assert r.events == ()
    assert r.dropped["unsubscribed_asset"] == 2


def test_c6_unsubscribed_snapshot_trade_and_tick_are_dropped() -> None:
    seq = SeqCounter()
    for text in (h.trade_frame(), h.tick_size_frame()):
        r = _map(_only(text), [], seq)
        assert r.events == ()
        assert r.dropped["unsubscribed_asset"] == 1
    r = _map(_book("A"), ["B"], seq)
    assert r.events == ()
    assert r.dropped["unsubscribed_asset"] == 1
    assert seq.next("A") == 1


# --- criterion 7: size zero -------------------------------------------------------------------


def test_c7_size_zero_is_a_level_removal() -> None:
    r = _map(_pc(_entry("A", "0.2", size="0")), ["A"])
    ch = _delta(r).payload.changes[0]
    assert ch.size == Decimal("0")
    assert ch.price == Decimal("0.2")


def test_c7_size_zero_from_wire_text() -> None:
    d = h.obj(h.price_change_frame())
    d["price_changes"][0]["size"] = "0"
    msg = _only(h.dumps(d))
    r = _map(msg, BOTH)
    assert _delta(r, 0).payload.changes[0].size == Decimal("0")
    assert r.dropped == Counter()


# --- criterion 8: trade -----------------------------------------------------------------------


def test_c8_trade_observed() -> None:
    data = h.trade_frame()
    msg = _only(data)
    seq = SeqCounter()
    r = _map(msg, [h.TRADE_TOKEN], seq)
    assert len(r.events) == 1
    ev = r.events[0]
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
    # no local_seq used: the token's next book event is number 1
    assert _snap(_map(_book(h.TRADE_TOKEN), [h.TRADE_TOKEN], seq)).payload.local_seq == 1


def test_c8_trade_between_book_events_does_not_shift_seq() -> None:
    seq = SeqCounter()
    sub = [h.TRADE_TOKEN]
    assert _snap(_map(_book(h.TRADE_TOKEN), sub, seq)).payload.local_seq == 1
    _map(_only(h.trade_frame()), sub, seq)
    assert _delta(_map(_pc(_entry(h.TRADE_TOKEN, "0.5")), sub, seq)).payload.local_seq == 2


def test_c8_trade_without_side_maps_side_none() -> None:
    d = h.obj(h.trade_frame())
    del d["side"]
    msg = _only(h.dumps(d))
    r = _map(msg, [h.TRADE_TOKEN])
    ev = r.events[0]
    assert isinstance(ev, TradeObserved)
    assert ev.payload.side is None


# --- criterion 9: zero-size trade -------------------------------------------------------------


def test_c9_zero_size_trade_dropped() -> None:
    d = h.obj(h.trade_frame())
    d["size"] = "0"
    r = _map(_only(h.dumps(d)), [h.TRADE_TOKEN])
    assert r.events == ()
    assert r.dropped["zero_size_trade"] == 1
    assert sum(r.dropped.values()) == 1


def test_c9_zero_size_with_decimals_dropped() -> None:
    d = h.obj(h.trade_frame())
    d["size"] = "0.000"
    r = _map(_only(h.dumps(d)), [h.TRADE_TOKEN])
    assert r.events == ()
    assert r.dropped["zero_size_trade"] == 1


# --- criterion 10: tick size ------------------------------------------------------------------


def test_c10_tick_size_changed() -> None:
    data = h.tick_size_frame()
    r = _map(_only(data), [h.TICK_TOKEN_1])
    assert len(r.events) == 1
    ev = r.events[0]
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


def test_c10_tick_size_uses_no_local_seq() -> None:
    seq = SeqCounter()
    _map(_only(h.tick_size_frame()), [h.TICK_TOKEN_1], seq)
    assert seq.next(h.TICK_TOKEN_1) == 1


# --- criterion 11: no-event kinds -------------------------------------------------------------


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


@pytest.mark.parametrize(
    "msg",
    [
        pytest.param(_only(h.best_bid_ask_frame()), id="best_bid_ask"),
        pytest.param(_only(h.new_market_frame()), id="new_market"),
        pytest.param(_market_resolved(), id="market_resolved"),
        pytest.param(UnknownMsg(event_type="foo", raw="{}"), id="unknown"),
        pytest.param(Malformed(error="x", raw="{", event_type=None, asset_ids=()), id="malformed"),
        pytest.param(Pong(), id="pong"),
    ],
)
def test_c11_no_event_kinds_are_counted_once(msg: Msg) -> None:
    seq = SeqCounter()
    r = _map(msg, [h.TRADE_TOKEN, h.HEAT, h.CAVS], seq)
    assert r.events == ()
    assert sum(r.dropped.values()) == 1
    assert seq.next(h.TRADE_TOKEN) == 1


def test_c11_same_kind_counts_accumulate_by_key() -> None:
    a = _map(_only(h.best_bid_ask_frame()), [h.TRADE_TOKEN])
    b = _map(_only(h.best_bid_ask_frame()), [h.TRADE_TOKEN])
    assert set(a.dropped) == set(b.dropped)
    assert len(a.dropped) == 1


def test_c11_distinct_kinds_use_distinct_keys() -> None:
    keys = {
        next(iter(_map(m, [h.TRADE_TOKEN]).dropped))
        for m in (
            _only(h.best_bid_ask_frame()),
            _only(h.new_market_frame()),
            _market_resolved(),
            UnknownMsg(event_type="foo", raw="{}"),
            Malformed(error="x", raw="{", event_type=None, asset_ids=()),
            Pong(),
        )
    }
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
    assert r.events == ()
    assert r.resync_tokens == frozenset()


# --- criterion 12: invalid level --------------------------------------------------------------


@pytest.mark.parametrize("bad_price", ["1.5", "-0.01", "1.0001", "-1"])
def test_c12_out_of_range_price_dropped_other_asset_mapped(bad_price: str) -> None:
    msg = _pc(_entry("A", bad_price), _entry("B", "0.3"))
    seq = SeqCounter()
    r = _map(msg, ["A", "B"], seq)
    assert len(r.events) == 1
    assert _delta(r).payload.token_id == "B"
    assert r.dropped["invalid_level"] == 1
    assert r.resync_tokens == frozenset({"A"})
    assert seq.next("A") == 1


def test_c12_negative_size_dropped() -> None:
    r = _map(_pc(_entry("A", "0.3", size="-1"), _entry("B", "0.3")), ["A", "B"])
    assert [e.payload.token_id for e in r.events if isinstance(e, BookDelta)] == ["B"]
    assert r.dropped["invalid_level"] == 1
    assert r.resync_tokens == frozenset({"A"})


@pytest.mark.parametrize("price", ["0", "1", "0.000", "1.00"])
def test_c12_boundary_prices_are_valid(price: str) -> None:
    r = _map(_pc(_entry("A", price)), ["A"])
    assert len(r.events) == 1
    assert r.dropped == Counter()
    assert r.resync_tokens == frozenset()


def test_c12_one_bad_entry_of_an_asset_does_not_drop_its_good_entries() -> None:
    r = _map(_pc(_entry("A", "0.2"), _entry("A", "2"), _entry("B", "0.3")), ["A", "B"])
    assert r.dropped["invalid_level"] == 1
    assert r.resync_tokens == frozenset({"A"})
    deltas = [e for e in r.events if isinstance(e, BookDelta)]
    assert [d.payload.token_id for d in deltas] == ["A", "B"]
    assert [c.price for c in deltas[0].payload.changes] == [Decimal("0.2")]


def test_c12_each_bad_entry_counts_once() -> None:
    r = _map(_pc(_entry("A", "2"), _entry("B", "3")), ["A", "B"])
    assert r.events == ()
    assert r.dropped["invalid_level"] == 2
    assert r.resync_tokens == frozenset({"A", "B"})


def test_c12_invalid_book_level_is_dropped_and_asset_resyncs() -> None:
    book = _book(
        "A",
        bids=[("0.1", "5"), ("1.5", "5")],
        asks=[("0.9", "5"), ("0.8", "-2")],
    )
    r = _map(book, ["A"])
    assert r.dropped["invalid_level"] == 2
    assert r.resync_tokens == frozenset({"A"})
    assert len(r.events) == 1
    ev = _snap(r)
    assert [x.price for x in ev.payload.bids] == [Decimal("0.1")]
    assert [x.price for x in ev.payload.asks] == [Decimal("0.9")]


def test_c12_valid_book_boundary_levels_kept() -> None:
    r = _map(_book("A", bids=[("0", "1")], asks=[("1", "1")]), ["A"])
    assert r.resync_tokens == frozenset()
    assert len(_snap(r).payload.bids) == 1
    assert len(_snap(r).payload.asks) == 1


def test_c12_unsubscribed_invalid_entry_is_not_a_resync_token() -> None:
    r = _map(_pc(_entry("A", "2")), [])
    assert r.events == ()
    assert r.resync_tokens == frozenset()
    assert r.dropped["unsubscribed_asset"] == 1


# --- criterion 13: clock ----------------------------------------------------------------------


def test_c13_step_clock_stamps_events_in_output_order() -> None:
    msg = _only(h.price_change_frame())
    r = _map(msg, BOTH, clock=StepClock(T0))
    assert [e.ts for e in r.events] == [T0, T0 + timedelta(microseconds=1)]


def test_c13_ts_comes_from_clock_not_exchange_time() -> None:
    r = _map(_only(h.trade_frame()), [h.TRADE_TOKEN], clock=FixedClock(T0))
    assert r.events[0].ts == T0


# --- criterion 14: serialisation round trip ---------------------------------------------------


def _all_sample_events() -> list[EventBase]:
    seq = SeqCounter()
    out: list[EventBase] = []
    books = [m for m in parse_frame(h.game_dump())]
    for m in books:
        out += _map(m, [h.GAME_TOKEN_1, h.GAME_TOKEN_2], seq).events
    out += _map(_only(h.price_change_frame()), BOTH, seq).events
    out += _map(_only(h.trade_frame()), [h.TRADE_TOKEN], seq).events
    out += _map(_only(h.tick_size_frame()), [h.TICK_TOKEN_1], seq).events
    return out


def test_c14_every_event_round_trips() -> None:
    events = _all_sample_events()
    assert len(events) == 2 + 2 + 1 + 1
    for e in events:
        assert parse_event(dump_event(e)) == e


# --- criterion 15: whole-session sequence -----------------------------------------------------


def test_c15_session_local_seq_is_one_to_n_per_token() -> None:
    sub = [h.HEAT, h.CAVS]
    seq = SeqCounter()
    clock = StepClock(T0)
    per_token: dict[str, list[int]] = {}
    kinds: Counter[str] = Counter()
    for data in h.recv_data("session_nba_ml.jsonl"):
        for msg in parse_frame(data):
            r = map_message(msg, subscribed=sub, seq=seq, clock=clock)
            assert r.resync_tokens == frozenset()
            for e in r.events:
                kinds[e.type] += 1
                assert parse_event(dump_event(e)) == e
                if isinstance(e, BookSnapshot | BookDelta):
                    per_token.setdefault(e.payload.token_id, []).append(e.payload.local_seq)
    assert set(per_token) == set(sub)
    for token, values in per_token.items():
        assert values == list(range(1, len(values) + 1)), token
        assert len(values) > 10
    assert kinds["book.snapshot"] > 0
    assert kinds["book.delta"] > 0
    assert kinds["trade.observed"] > 0


def test_c15_session_every_recorded_book_snapshot_keeps_element_raw() -> None:
    sub = [h.HEAT, h.CAVS]
    for data in h.recv_data("session_nba_ml.jsonl"):
        for msg in parse_frame(data):
            r = _map(msg, sub)
            for e in r.events:
                if isinstance(e, BookSnapshot):
                    assert e.payload.raw is not None
                    assert e.payload.raw in data
                    assert e.payload.best_bid is None
                    assert e.payload.best_ask is None


# --- criterion 16: tick size range ------------------------------------------------------------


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
    seq = SeqCounter()
    r = _map(_tick(old, new), ["A"], seq)
    assert r.events == ()
    assert r.dropped["invalid_tick_size"] == 1
    assert sum(r.dropped.values()) == 1
    assert seq.next("A") == 1


@pytest.mark.parametrize(("old", "new"), [("0.01", "1"), ("1", "0.001"), ("0.0001", "0.01")])
def test_c16_tick_boundary_values_are_valid(old: str, new: str) -> None:
    r = _map(_tick(old, new), ["A"])
    assert len(r.events) == 1
    ev = r.events[0]
    assert isinstance(ev, TickSizeChanged)
    assert ev.payload.old_tick_size == Decimal(old)
    assert ev.payload.new_tick_size == Decimal(new)
    assert r.dropped == Counter()


def test_c16_invalid_tick_for_unsubscribed_asset_never_raises() -> None:
    r = _map(_tick("0", "0"), [])
    assert r.events == ()
    assert sum(r.dropped.values()) == 1


def test_c16_invalid_entry_does_not_stop_the_rest_of_the_frame() -> None:
    msg = _pc(_entry("A", "0.2"), _entry("B", "7"), _entry("A", "0.3"))
    r = _map(msg, ["A", "B"])
    deltas = [e for e in r.events if isinstance(e, BookDelta)]
    assert [d.payload.token_id for d in deltas] == ["A"]
    assert [c.price for c in deltas[0].payload.changes] == [Decimal("0.2"), Decimal("0.3")]
    assert r.dropped["invalid_level"] == 1
    assert r.resync_tokens == frozenset({"B"})


# --- review round: hardening ------------------------------------------------------------------


def _trade(
    price: str = "0.5",
    size: str = "10",
    ts: int = 1795983221375,
    asset: str = "A",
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
    ("kwargs"),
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
def test_invalid_trade_dropped_without_resync_or_seq(kwargs: dict[str, Any]) -> None:
    seq = SeqCounter()
    r = _map(_trade(**kwargs), ["A"], seq)
    assert r.events == ()
    assert r.dropped["invalid_trade"] == 1
    assert sum(r.dropped.values()) == 1
    assert r.resync_tokens == frozenset()
    assert seq.next("A") == 1


@pytest.mark.parametrize(
    ("bid", "ask"), [("1.5", "0.6"), ("-0.1", "0.6"), ("0.4", "2"), ("0.4", "-1")]
)
def test_best_fields_out_of_range_make_entry_invalid(bid: str, ask: str) -> None:
    seq = SeqCounter()
    r = _map(
        _pc(_entry("A", "0.2", best_bid=bid, best_ask=ask), _entry("B", "0.3")), ["A", "B"], seq
    )
    assert [e.payload.token_id for e in r.events if isinstance(e, BookDelta)] == ["B"]
    assert r.dropped["invalid_level"] == 1
    assert r.resync_tokens == frozenset({"A"})
    assert seq.next("A") == 1


@pytest.mark.parametrize("size", ["1e309", "9" * 309])
def test_huge_size_in_price_change_entry_dropped(size: str) -> None:
    r = _map(_pc(_entry("A", "0.2", size=size), _entry("B", "0.3")), ["A", "B"])
    assert [e.payload.token_id for e in r.events if isinstance(e, BookDelta)] == ["B"]
    assert r.dropped["invalid_level"] == 1
    assert r.resync_tokens == frozenset({"A"})


@pytest.mark.parametrize("size", ["1e309", "9" * 309])
def test_huge_size_in_book_level_dropped(size: str) -> None:
    r = _map(_book("A", bids=[("0.1", "5"), ("0.2", size)], asks=[("0.9", "5")]), ["A"])
    assert r.dropped["invalid_level"] == 1
    assert r.resync_tokens == frozenset({"A"})
    assert len(r.events) == 1
    assert [x.price for x in _snap(r).payload.bids] == [Decimal("0.1")]


def test_no_seq_gap_after_fully_invalid_delta() -> None:
    seq = SeqCounter()
    assert _snap(_map(_book("A"), ["A"], seq)).payload.local_seq == 1
    bad = _map(_pc(_entry("A", "2")), ["A"], seq)
    assert bad.events == ()
    assert _delta(_map(_pc(_entry("A", "0.3")), ["A"], seq)).payload.local_seq == 2


@pytest.mark.parametrize(
    "bad",
    [
        _entry("A", "0.2", best_bid="1.5"),
        _entry("A", "0.2", size="1e309"),
        _entry("A", "0.2", size="-1"),
    ],
)
def test_no_seq_gap_after_each_kind_of_invalid_delta(bad: PriceChangeEntry) -> None:
    seq = SeqCounter()
    _map(_book("A"), ["A"], seq)
    assert _map(_pc(bad), ["A"], seq).events == ()
    assert _delta(_map(_pc(_entry("A", "0.3")), ["A"], seq)).payload.local_seq == 2


def test_no_seq_gap_after_fully_invalid_snapshot_levels_snapshot_still_numbered() -> None:
    # A snapshot with bad levels is still emitted (1 event), so it takes a number.
    seq = SeqCounter()
    r = _map(_book("A", bids=[("2", "1")]), ["A"], seq)
    assert _snap(r).payload.local_seq == 1
    assert _delta(_map(_pc(_entry("A", "0.3")), ["A"], seq)).payload.local_seq == 2
