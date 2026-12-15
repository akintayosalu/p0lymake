"""M4: epoch and seq on the frame types and parser (plan phase1-book-storage.md, M4).


Frames are synthetic NEX-shaped variants: a real old-engine frame from ``tests/fixtures/clob_ws/``
plus ``epoch``/``seq`` added in test code (``tests/fixtures/README.md``). Only ``frames.py`` is
needed here, so these tests do not depend on ``map_inputs``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from polymake.events.primitives import Side
from polymake.marketdata.frames import (
    BookMsg,
    Malformed,
    Msg,
    PriceChangeEntry,
    PriceChangeMsg,
    parse_frame,
)

from . import ws_helpers as h

A, B = h.PC_TOKEN_A, h.PC_TOKEN_B
EPOCH1 = "6f1c2f7a-0a54-4b8e-9d1d-3a1f2c0e7b11"


def _one(text: str) -> Msg:
    msgs = parse_frame(text)
    assert len(msgs) == 1
    return msgs[0]


def nex_price_change(seq: int | None) -> dict[str, Any]:
    frame = h.obj(h.price_change_frame())
    for entry in frame["price_changes"]:
        entry["epoch"] = EPOCH1
        if seq is not None:
            entry["seq"] = seq
    return frame


def nex_book(seq: int | None = None, epoch: str | None = None) -> dict[str, Any]:
    book = h.arr(h.game_dump())[0]
    if epoch is not None:
        book["epoch"] = epoch
    if seq is not None:
        book["seq"] = seq
    return book


# --- frames: optional epoch and seq (criteria 1 to 3) -------------------------------------------


def test_frame_types_construct_without_epoch_and_seq() -> None:
    book = BookMsg(market="0xm", asset_id="t", timestamp_ms=1, bids=(), asks=(), raw="{}")
    entry = PriceChangeEntry(
        asset_id="t",
        price=Decimal("0.5"),
        size=Decimal("1"),
        side=Side.BUY,
        best_bid=None,
        best_ask=None,
    )
    assert book.epoch is None
    assert book.seq is None
    assert entry.epoch is None
    assert entry.seq is None


def test_frame_types_accept_epoch_and_seq() -> None:
    book = BookMsg(
        market="0xm",
        asset_id="t",
        timestamp_ms=1,
        bids=(),
        asks=(),
        raw="{}",
        epoch=EPOCH1,
        seq=7,
    )
    assert (book.epoch, book.seq) == (EPOCH1, 7)


def test_parse_price_change_entries_carry_epoch_and_seq() -> None:
    msg = _one(json.dumps(nex_price_change(1005)))
    assert isinstance(msg, PriceChangeMsg)
    assert [(e.asset_id, e.epoch, e.seq) for e in msg.entries] == [
        (A, EPOCH1, 1005),
        (B, EPOCH1, 1005),
    ]


def test_parse_book_carries_epoch_and_seq() -> None:
    msg = _one(json.dumps(nex_book(seq=900, epoch=EPOCH1)))
    assert isinstance(msg, BookMsg)
    assert (msg.epoch, msg.seq) == (EPOCH1, 900)


def test_parse_old_engine_frames_have_no_epoch_or_seq() -> None:
    pc = _one(h.price_change_frame())
    assert isinstance(pc, PriceChangeMsg)
    assert all(e.epoch is None and e.seq is None for e in pc.entries)
    books = parse_frame(h.game_dump())
    assert all(isinstance(b, BookMsg) and b.epoch is None and b.seq is None for b in books)


def test_parse_empty_hash_still_parses() -> None:
    """NEX sends ``"hash": ""`` from 2026-12-29 (F11); the field is ignored (BS23)."""
    frame = nex_price_change(5)
    for entry in frame["price_changes"]:
        entry["hash"] = ""
    msg = _one(json.dumps(frame))
    assert isinstance(msg, PriceChangeMsg)
    assert all(not hasattr(e, "hash") for e in msg.entries)


def test_parse_book_with_empty_hash_still_parses_and_has_no_hash_field() -> None:
    frame = nex_book(seq=4, epoch=EPOCH1)
    frame["hash"] = ""
    msg = _one(json.dumps(frame))
    assert isinstance(msg, BookMsg)
    assert not hasattr(msg, "hash")
    assert "hash" not in BookMsg.model_fields
    assert "hash" not in PriceChangeEntry.model_fields


@pytest.mark.parametrize("bad_seq", ["x", "12", 1.5, [1], {"n": 1}, -1, True])
def test_bad_seq_on_price_change_is_malformed_with_asset_ids(bad_seq: Any) -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][1]["seq"] = bad_seq
    msg = _one(json.dumps(frame))
    assert isinstance(msg, Malformed)
    assert msg.event_type == "price_change"
    assert set(msg.asset_ids) == {A, B}


@pytest.mark.parametrize("bad_seq", ["x", 2.5, [3], -1, True])
def test_bad_seq_on_book_is_malformed_with_its_asset_id(bad_seq: Any) -> None:
    book = nex_book(epoch=EPOCH1)
    book["seq"] = bad_seq
    msg = _one(json.dumps(book))
    assert isinstance(msg, Malformed)
    assert msg.asset_ids == (h.GAME_TOKEN_1,)


@pytest.mark.parametrize("bad_epoch", [5, 1.5, ["e"], {"e": 1}])
def test_non_string_epoch_is_malformed_with_asset_ids(bad_epoch: Any) -> None:
    frame = nex_price_change(1005)
    frame["price_changes"][0]["epoch"] = bad_epoch
    msg = _one(json.dumps(frame))
    assert isinstance(msg, Malformed)
    assert set(msg.asset_ids) == {A, B}
    book = nex_book(seq=3)
    book["epoch"] = bad_epoch
    msg = _one(json.dumps(book))
    assert isinstance(msg, Malformed)
    assert msg.asset_ids == (h.GAME_TOKEN_1,)
