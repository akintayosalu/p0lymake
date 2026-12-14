"""M4: frame sequence fields and the new input mapping (plan docs/plans/phase1-book-storage.md, M4).

Frames are synthetic NEX-shaped variants built in test code: a real old-engine frame from
``tests/fixtures/clob_ws/`` plus ``epoch`` and ``seq`` (plan fixture rule; see
``tests/fixtures/README.md``). ``nex_session.jsonl`` (F1) does not exist yet.

The plan names ``map_inputs``, ``InputResult``, ``BookInput`` and ``ChangeInput`` but not their
fields. This file assumes (and the report lists) the following, all in
``polymake.marketdata.mapping``:

- ``map_inputs(msg, *, subscribed, received_at) -> InputResult``, keyword-only, no clock or
  counter.
- ``InputResult`` has ``dropped: Counter[str]`` and ``resync_tokens: frozenset[str]``, plus
  ``inputs`` (the ``BookInput``/``ChangeInput`` values) and/or ``events`` (trades and tick
  sizes). Either attribute may hold either kind; ``_parts`` merges whatever exists.
- ``BookInput``: ``token_id``, ``condition_id``, ``exchange_timestamp_ms``, ``epoch``, ``seq``,
  ``bids``, ``asks`` (levels with ``price`` and ``size``).
- ``ChangeInput``: ``token_id``, ``condition_id``, ``exchange_timestamp_ms`` and ``entries``
  in frame order; each entry has ``epoch``, ``seq``, ``side``, ``price`` and ``size``.

No order is assumed for a book's levels or a change's levels beyond the entry order of tokens.
"""

from __future__ import annotations

import copy
import inspect
import json
from collections import Counter
from collections.abc import Collection
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from polymake.events import TickSizeChanged, TradeObserved
from polymake.events.primitives import Side
from polymake.marketdata.frames import (
    BookMsg,
    Msg,
    PriceChangeMsg,
    parse_frame,
)
from polymake.marketdata.mapping import (
    BookInput,
    ChangeInput,
    SeqCounter,
    map_inputs,
    map_message,
)

from ..conftest import FixedClock
from . import ws_helpers as h

A, B = h.PC_TOKEN_A, h.PC_TOKEN_B
BOTH = (A, B)
RECEIVED = datetime(2026, 12, 14, 15, 30, 1, 250000, tzinfo=UTC)
EPOCH1 = "6f1c2f7a-0a54-4b8e-9d1d-3a1f2c0e7b11"
EPOCH2 = "0b7d4c9e-52f8-4c2a-8a77-91e0d5c3a4f2"


# --- helpers -----------------------------------------------------------------------------------


def _one(text: str) -> Msg:
    msgs = parse_frame(text)
    assert len(msgs) == 1
    return msgs[0]


def _map(msg: Msg, subscribed: Collection[str] = BOTH, received_at: datetime = RECEIVED) -> Any:
    return map_inputs(msg, subscribed=subscribed, received_at=received_at)


def _parts(result: Any) -> list[Any]:
    out: list[Any] = []
    for name in ("inputs", "events"):
        out.extend(getattr(result, name, ()))
    return out


def _books(result: Any) -> list[Any]:
    return [p for p in _parts(result) if isinstance(p, BookInput)]


def _changes(result: Any) -> list[Any]:
    return [p for p in _parts(result) if isinstance(p, ChangeInput)]


def _trades(result: Any) -> list[Any]:
    return [p for p in _parts(result) if isinstance(p, TradeObserved)]


def _ticks(result: Any) -> list[Any]:
    return [p for p in _parts(result) if isinstance(p, TickSizeChanged)]


def nex_price_change(seq: int | None, epoch: str | None = EPOCH1, **over: Any) -> dict[str, Any]:
    """The real two-entry frame with ``epoch``/``seq`` on each entry (shared seq, F11)."""
    frame = h.obj(h.price_change_frame())
    for entry in frame["price_changes"]:
        if epoch is not None:
            entry["epoch"] = epoch
        if seq is not None:
            entry["seq"] = seq
    frame.update(over)
    return frame


def nex_book(seq: int | None = None, epoch: str | None = None) -> dict[str, Any]:
    """Element 0 of the real game dump (a subscribe reply), optionally sequenced."""
    book = h.arr(h.game_dump())[0]
    if epoch is not None:
        book["epoch"] = epoch
    if seq is not None:
        book["seq"] = seq
    return book


def _levels(levels: Any) -> list[tuple[Decimal, Decimal]]:
    """Order-insensitive view of a level list."""
    return sorted((Decimal(lv.price), Decimal(lv.size)) for lv in levels)


def _raw_levels(rows: list[dict[str, str]]) -> list[tuple[Decimal, Decimal]]:
    return sorted((Decimal(r["price"]), Decimal(r["size"])) for r in rows)


def test_malformed_seq_maps_to_no_inputs() -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][0]["seq"] = "x"
    result = _map(_one(json.dumps(frame)))
    assert _parts(result) == []
    assert result.dropped == Counter({"malformed": 1})
    assert result.resync_tokens == frozenset()


# --- map_inputs: price_change (criteria 1, 2) -----------------------------------------------------


def test_nex_price_change_gives_one_change_input_per_token_in_entry_order() -> None:
    result = _map(_one(json.dumps(nex_price_change(1005))))
    changes = _changes(result)
    assert [c.token_id for c in changes] == [A, B]
    assert _books(result) == []
    assert result.dropped == Counter()
    assert result.resync_tokens == frozenset()
    a, b = changes
    assert a.condition_id == b.condition_id == h.obj(h.price_change_frame())["market"]
    assert a.exchange_timestamp_ms == b.exchange_timestamp_ms == 1795983603314
    (ea,) = a.entries
    (eb,) = b.entries
    assert (ea.epoch, ea.seq) == (EPOCH1, 1005)
    assert (eb.epoch, eb.seq) == (EPOCH1, 1005)  # both tokens share one counter
    assert (ea.side, Decimal(ea.price), Decimal(ea.size)) == (
        Side.BUY,
        Decimal("0.15"),
        Decimal("3075.33"),
    )
    assert (eb.side, Decimal(eb.price), Decimal(eb.size)) == (
        Side.SELL,
        Decimal("0.85"),
        Decimal("3075.33"),
    )


def test_token_order_follows_first_entry_and_entries_keep_frame_order() -> None:
    frame = nex_price_change(None)
    a1, b1 = frame["price_changes"]
    a2 = {**a1, "price": "0.16", "size": "5", "epoch": EPOCH1, "seq": 11}
    b2 = {**b1, "price": "0.84", "size": "5", "epoch": EPOCH1, "seq": 11}
    a1.update(epoch=EPOCH1, seq=10)
    b1.update(epoch=EPOCH1, seq=10)
    frame["price_changes"] = [b1, a1, a2, b2]
    changes = _changes(_map(_one(json.dumps(frame))))
    assert [c.token_id for c in changes] == [B, A]
    assert [(e.seq, Decimal(e.price)) for e in changes[0].entries] == [
        (10, Decimal("0.85")),
        (11, Decimal("0.84")),
    ]
    assert [(e.seq, Decimal(e.price)) for e in changes[1].entries] == [
        (10, Decimal("0.15")),
        (11, Decimal("0.16")),
    ]


def test_old_engine_price_change_maps_with_seq_none_and_no_error() -> None:
    result = _map(_one(h.price_change_frame()))
    changes = _changes(result)
    assert [c.token_id for c in changes] == [A, B]
    assert all(e.seq is None and e.epoch is None for c in changes for e in c.entries)
    assert result.dropped == Counter()
    assert result.resync_tokens == frozenset()


def test_unsequenced_entry_inside_a_sequenced_frame_keeps_seq_none() -> None:
    frame = nex_price_change(20)
    del frame["price_changes"][1]["seq"]
    changes = _changes(_map(_one(json.dumps(frame))))
    assert changes[0].entries[0].seq == 20
    assert changes[1].entries[0].seq is None


def test_size_zero_entry_is_kept_as_a_removal() -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][0]["size"] = "0"
    (a, _b) = _changes(_map(_one(json.dumps(frame))))
    assert Decimal(a.entries[0].size) == 0


def test_best_prices_do_not_affect_validity_of_zero_one_sentinels() -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][0].update(best_bid="0", best_ask="1")
    result = _map(_one(json.dumps(frame)))
    assert len(_changes(result)) == 2
    assert result.dropped == Counter()


# --- map_inputs: book (criterion 1) ---------------------------------------------------------------


def test_sequenced_book_keeps_epoch_and_seq() -> None:
    raw = nex_book(seq=900, epoch=EPOCH1)
    result = _map(_one(json.dumps(raw)), subscribed=(h.GAME_TOKEN_1,))
    (book,) = _books(result)
    assert (book.token_id, book.epoch, book.seq) == (h.GAME_TOKEN_1, EPOCH1, 900)
    assert book.condition_id == raw["market"]
    assert book.exchange_timestamp_ms == int(raw["timestamp"])
    assert _levels(book.bids) == _raw_levels(raw["bids"])
    assert _levels(book.asks) == _raw_levels(raw["asks"])
    assert result.dropped == Counter()
    assert _changes(result) == []


def test_subscribe_reply_book_is_unsequenced() -> None:
    """The subscribe snapshot comes from a cache and has no seq (F11)."""
    result = _map(_one(json.dumps(nex_book())), subscribed=(h.GAME_TOKEN_1,))
    (book,) = _books(result)
    assert book.seq is None
    assert book.epoch is None


def test_subscribe_reply_array_gives_one_book_input_per_subscribed_token() -> None:
    msgs = parse_frame(h.game_dump())
    outs = [_books(_map(m, subscribed=(h.GAME_TOKEN_1, h.GAME_TOKEN_2))) for m in msgs]
    assert [b.token_id for (b,) in outs] == [h.GAME_TOKEN_1, h.GAME_TOKEN_2]
    assert all(b.seq is None for (b,) in outs)


def test_empty_sided_book_maps() -> None:
    book = nex_book(seq=1, epoch=EPOCH1)
    book["bids"] = []
    book["asks"] = []
    (out,) = _books(_map(_one(json.dumps(book)), subscribed=(h.GAME_TOKEN_1,)))
    assert _levels(out.bids) == [] and _levels(out.asks) == []
    assert out.seq == 1


# --- levels must be exact micros (criterion 5) ----------------------------------------------------


def test_book_price_beyond_micros_is_invalid_level_and_resyncs_token() -> None:
    book = nex_book(seq=900, epoch=EPOCH1)
    book["bids"][0]["price"] = "0.4800001"
    result = _map(_one(json.dumps(book)), subscribed=(h.GAME_TOKEN_1,))
    assert result.dropped["invalid_level"] >= 1
    assert result.resync_tokens == frozenset({h.GAME_TOKEN_1})
    # a book with a bad level must never be emitted with that level in it
    for out in _books(result):
        assert Decimal("0.4800001") not in [Decimal(lv.price) for lv in out.bids]


def test_book_size_beyond_micros_is_invalid_level() -> None:
    book = nex_book(seq=900, epoch=EPOCH1)
    book["asks"][0]["size"] = "10.0000001"
    result = _map(_one(json.dumps(book)), subscribed=(h.GAME_TOKEN_1,))
    assert result.dropped["invalid_level"] >= 1
    assert h.GAME_TOKEN_1 in result.resync_tokens


def test_entry_price_beyond_micros_is_dropped_and_token_resyncs_other_token_survives() -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][0]["price"] = "0.4800001"
    result = _map(_one(json.dumps(frame)))
    assert result.dropped["invalid_level"] >= 1
    assert A in result.resync_tokens
    assert B not in result.resync_tokens
    changes = _changes(result)
    assert B in [c.token_id for c in changes]
    for c in changes:
        for e in c.entries:
            assert Decimal(e.price) != Decimal("0.4800001")


def test_entry_size_beyond_micros_is_invalid_level() -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][1]["size"] = "3075.3300001"
    result = _map(_one(json.dumps(frame)))
    assert result.dropped["invalid_level"] >= 1
    assert B in result.resync_tokens
    assert A in [c.token_id for c in _changes(result)]


@pytest.mark.parametrize(("field", "value"), [("price", "1.5"), ("price", "-0.1"), ("size", "-1")])
def test_out_of_range_entry_is_invalid_level_and_resyncs(field: str, value: str) -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][0][field] = value
    result = _map(_one(json.dumps(frame)))
    assert result.dropped["invalid_level"] >= 1
    assert A in result.resync_tokens


@pytest.mark.parametrize("price", ["0.0025", "0.0001", "0.9999", "0.123456", "0.5"])
def test_four_decimal_and_micro_prices_are_accepted(price: str) -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][0]["price"] = price
    frame["price_changes"][1]["price"] = str(Decimal(1) - Decimal(price))
    result = _map(_one(json.dumps(frame)))
    assert result.dropped == Counter()
    assert result.resync_tokens == frozenset()
    (a, _b) = _changes(result)
    assert Decimal(a.entries[0].price) == Decimal(price)


def test_six_decimal_size_is_accepted_exactly() -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][0]["size"] = "1521.126758"
    (a, _b) = _changes(_map(_one(json.dumps(frame))))
    assert Decimal(a.entries[0].size) == Decimal("1521.126758")


def test_book_levels_four_decimal_prices_accepted() -> None:
    book = nex_book(seq=1, epoch=EPOCH1)
    book["bids"] = [{"price": "0.0025", "size": "100.123456"}, {"price": "0.0050", "size": "3"}]
    result = _map(_one(json.dumps(book)), subscribed=(h.GAME_TOKEN_1,))
    (out,) = _books(result)
    assert result.dropped == Counter()
    assert _levels(out.bids) == [
        (Decimal("0.0025"), Decimal("100.123456")),
        (Decimal("0.005"), Decimal("3")),
    ]


# --- trades and tick sizes (criterion 4) ----------------------------------------------------------


def test_trade_ts_is_received_at_not_the_exchange_time() -> None:
    result = _map(_one(h.trade_frame()), subscribed=(h.TRADE_TOKEN,))
    (trade,) = _trades(result)
    assert trade.ts == RECEIVED
    assert trade.payload.token_id == h.TRADE_TOKEN
    assert trade.payload.price == Decimal("0.65")
    assert trade.payload.size == Decimal("10002")
    assert trade.payload.side == Side.BUY
    assert trade.payload.source_ts is not None
    assert trade.payload.source_ts != RECEIVED
    assert result.dropped == Counter()


def test_tick_size_ts_is_received_at() -> None:
    result = _map(_one(h.tick_size_frame()), subscribed=(h.TICK_TOKEN_1,))
    (tick,) = _ticks(result)
    assert tick.ts == RECEIVED
    assert tick.payload.old_tick_size == Decimal("0.01")
    assert tick.payload.new_tick_size == Decimal("0.001")


def test_received_at_is_passed_through_for_any_value() -> None:
    other = datetime(2026, 12, 14, 0, 0, 0, 1, tzinfo=UTC)
    (trade,) = _trades(_map(_one(h.trade_frame()), (h.TRADE_TOKEN,), other))
    assert trade.ts == other


def test_zero_size_trade_is_dropped() -> None:
    frame = h.obj(h.trade_frame())
    frame["size"] = "0"
    result = _map(_one(json.dumps(frame)), subscribed=(h.TRADE_TOKEN,))
    assert _parts(result) == []
    assert result.dropped == Counter({"zero_size_trade": 1})
    assert result.resync_tokens == frozenset()


def test_invalid_trade_price_is_dropped_without_resync() -> None:
    frame = h.obj(h.trade_frame())
    frame["price"] = "1.5"
    result = _map(_one(json.dumps(frame)), subscribed=(h.TRADE_TOKEN,))
    assert _parts(result) == []
    assert result.dropped == Counter({"invalid_trade": 1})
    assert result.resync_tokens == frozenset()


def test_invalid_tick_size_is_dropped() -> None:
    frame = h.obj(h.tick_size_frame())
    frame["new_tick_size"] = "2"
    result = _map(_one(json.dumps(frame)), subscribed=(h.TICK_TOKEN_1,))
    assert _parts(result) == []
    assert result.dropped == Counter({"invalid_tick_size": 1})


# --- drops (criterion 6, as S5 criteria 6, 9 and 11) ----------------------------------------------


def test_only_first_token_subscribed_gives_one_change_and_one_unsubscribed_drop() -> None:
    result = _map(_one(json.dumps(nex_price_change(1005))), subscribed=(A,))
    assert [c.token_id for c in _changes(result)] == [A]
    assert result.dropped == Counter({"unsubscribed_asset": 1})
    assert result.resync_tokens == frozenset()


def test_unsubscribed_book_trade_and_tick_are_dropped() -> None:
    book = _map(_one(json.dumps(nex_book(seq=1, epoch=EPOCH1))), subscribed=())
    assert _parts(book) == [] and book.dropped == Counter({"unsubscribed_asset": 1})
    trade = _map(_one(h.trade_frame()), subscribed=())
    assert _parts(trade) == [] and trade.dropped == Counter({"unsubscribed_asset": 1})
    tick = _map(_one(h.tick_size_frame()), subscribed=())
    assert _parts(tick) == [] and tick.dropped == Counter({"unsubscribed_asset": 1})


def test_no_event_message_kinds_are_counted_by_kind() -> None:
    cases = {
        "best_bid_ask": h.best_bid_ask_frame(),
        "new_market": h.new_market_frame(),
        "unknown_event_type": json.dumps({"event_type": "brand_new", "market": "0xm"}),
        "malformed": '{"event_type": "book"}',
        "pong": "PONG",
    }
    for reason, text in cases.items():
        result = _map(_one(text), subscribed=BOTH)
        assert _parts(result) == [], reason
        assert result.dropped == Counter({reason: 1}), reason
        assert result.resync_tokens == frozenset(), reason


def test_market_resolved_is_counted() -> None:
    text = json.dumps(
        {
            "event_type": "market_resolved",
            "market": "0xm",
            "assets_ids": [A, B],
            "winning_asset_id": A,
        }
    )
    result = _map(_one(text))
    assert _parts(result) == []
    assert result.dropped == Counter({"market_resolved": 1})


# --- purity (criterion 6) ------------------------------------------------------------------------


def test_signature_is_keyword_only_with_no_clock_or_counter() -> None:
    params = inspect.signature(map_inputs).parameters
    assert list(params) == ["msg", "subscribed", "received_at"]
    assert params["subscribed"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["received_at"].kind is inspect.Parameter.KEYWORD_ONLY


def test_map_inputs_is_pure_and_repeatable() -> None:
    msg = _one(json.dumps(nex_price_change(1005)))
    subscribed = {A, B}
    before_msg = copy.deepcopy(msg)
    before_subscribed = set(subscribed)
    first = _map(msg, subscribed)
    second = _map(msg, subscribed)
    assert _changes(first) == _changes(second)
    assert first.dropped == second.dropped
    assert first.resync_tokens == second.resync_tokens
    assert msg == before_msg
    assert subscribed == before_subscribed


def test_repeating_a_book_gives_equal_inputs_and_no_hidden_counter() -> None:
    msg = _one(json.dumps(nex_book(seq=4, epoch=EPOCH1)))
    first = _books(_map(msg, (h.GAME_TOKEN_1,)))
    second = _books(_map(msg, (h.GAME_TOKEN_1,)))
    assert first == second


def test_legacy_map_message_still_works_on_nex_shaped_frames() -> None:
    clock = FixedClock()
    counter = SeqCounter()
    _map(_one(json.dumps(nex_price_change(1005))))
    legacy = map_message(
        _one(json.dumps(nex_price_change(1005))), subscribed=BOTH, seq=counter, clock=clock
    )
    assert len(legacy.events) == 2  # legacy path still works on NEX-shaped frames
    assert counter.peek(A) == 2


# --- real fixture frames, old engine and synthetic NEX over the same session -------------------


def _session_msgs() -> list[Msg]:
    msgs: list[Msg] = []
    for data in h.recv_data("session_nba_ml.jsonl"):
        msgs.extend(parse_frame(data))
    return msgs


def _session_tokens(msgs: list[Msg]) -> frozenset[str]:
    return frozenset(
        {m.asset_id for m in msgs if isinstance(m, BookMsg)}
        | {e.asset_id for m in msgs if isinstance(m, PriceChangeMsg) for e in m.entries}
    )


def test_old_engine_session_maps_without_errors_and_with_seq_none() -> None:
    msgs = _session_msgs()
    tokens = _session_tokens(msgs)
    assert {h.HEAT, h.CAVS} <= tokens
    dropped: Counter[str] = Counter()
    n_changes = 0
    for msg in msgs:
        result = map_inputs(msg, subscribed=tokens, received_at=RECEIVED)
        dropped.update(result.dropped)
        assert result.resync_tokens == frozenset()
        for part in _parts(result):
            if isinstance(part, ChangeInput):
                n_changes += 1
                assert all(e.seq is None and e.epoch is None for e in part.entries)
            elif isinstance(part, BookInput):
                assert part.seq is None
    assert n_changes > 1000
    for reason in ("invalid_level", "malformed", "unsubscribed_asset", "unknown_event_type"):
        assert dropped[reason] == 0, reason


def test_synthetic_nex_session_gives_contiguous_seq_per_token() -> None:
    """Add one shared per-market counter to the real session's price_change frames."""
    counters: dict[str, int] = {}
    last_seen: dict[str, int] = {}
    n = 0
    msgs = _session_msgs()
    tokens = _session_tokens(msgs)
    for data in h.recv_data("session_nba_ml.jsonl"):
        if not data.startswith("{") or '"price_changes"' not in data:
            continue
        frame = h.obj(data)
        counters[frame["market"]] = counters.get(frame["market"], 100) + 1
        for entry in frame["price_changes"]:
            entry["epoch"] = EPOCH1
            entry["seq"] = counters[frame["market"]]
        (msg,) = parse_frame(json.dumps(frame))
        result = map_inputs(msg, subscribed=tokens, received_at=RECEIVED)
        assert result.dropped == Counter()
        for change in _changes(result):
            (entry,) = change.entries  # W-PAIR: one entry per token per frame
            assert entry.epoch == EPOCH1
            if change.token_id in last_seen:
                assert entry.seq == last_seen[change.token_id] + 1
            last_seen[change.token_id] = entry.seq
            n += 1
    assert n > 1000
    assert {h.HEAT, h.CAVS} <= set(last_seen)
    assert last_seen[h.HEAT] == last_seen[h.CAVS]  # a change and its mirror share a seq


# --- a token with any invalid level is held back entirely for that message ----------------------


def test_book_with_bad_levels_is_held_back_entirely_one_count_per_bad_level() -> None:
    book = nex_book(seq=900, epoch=EPOCH1)
    book["bids"][0]["price"] = "0.4800001"
    book["asks"][0]["size"] = "10.0000001"
    result = _map(_one(json.dumps(book)), subscribed=(h.GAME_TOKEN_1,))
    assert _books(result) == []
    assert _parts(result) == []
    assert result.dropped == Counter({"invalid_level": 2})
    assert result.resync_tokens == frozenset({h.GAME_TOKEN_1})


def test_change_token_with_one_bad_entry_is_held_back_valid_entries_too() -> None:
    frame = nex_price_change(None)
    a1 = frame["price_changes"][0]
    a2 = {**a1, "price": "0.16", "size": "5", "epoch": EPOCH1, "seq": 11}
    a3 = {**a1, "price": "0.4800001", "size": "5", "epoch": EPOCH1, "seq": 12}
    a1.update(epoch=EPOCH1, seq=10)
    frame["price_changes"][1].update(epoch=EPOCH1, seq=10)
    frame["price_changes"].extend([a2, a3])
    result = _map(_one(json.dumps(frame)))
    assert [c.token_id for c in _changes(result)] == [B]
    assert result.dropped == Counter({"invalid_level": 1})
    assert result.resync_tokens == frozenset({A})


def test_change_token_with_two_bad_entries_counts_each() -> None:
    frame = nex_price_change(1005)
    a1 = frame["price_changes"][0]
    a2 = {**a1, "size": "1.0000001"}
    a1["price"] = "0.4800001"
    frame["price_changes"].append(a2)
    result = _map(_one(json.dumps(frame)))
    assert [c.token_id for c in _changes(result)] == [B]
    assert result.dropped == Counter({"invalid_level": 2})
    assert result.resync_tokens == frozenset({A})


# --- a naive received_at is a caller bug and must raise ------------------------------------------


def test_naive_received_at_on_a_trade_raises_not_miscounted() -> None:
    naive = datetime(2026, 12, 14, 15, 30, 1)  # noqa: DTZ001
    with pytest.raises((ValueError, TypeError)):
        _map(_one(h.trade_frame()), subscribed=(h.TRADE_TOKEN,), received_at=naive)


def test_naive_received_at_on_a_tick_size_raises_not_miscounted() -> None:
    naive = datetime(2026, 12, 14, 15, 30, 1)  # noqa: DTZ001
    with pytest.raises((ValueError, TypeError)):
        _map(_one(h.tick_size_frame()), subscribed=(h.TICK_TOKEN_1,), received_at=naive)
