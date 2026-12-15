"""M6 (plan docs/plans/phase1-book-storage.md): ``frame_book_assets``, the cheap pure scan of
a dropped inbound frame (BS9).

Interface under test (``polymake.marketdata.frames``):
``frame_book_assets(text: str) -> FrameScan`` with ``FrameScan.assets: frozenset[str] | None``
(asset ids of ``book`` and ``price_change`` messages; ``None`` when the text cannot be
classified) and ``FrameScan.trades: int`` (``last_trade_price`` messages).
"""

from __future__ import annotations

import json

import pytest

from polymake.marketdata.frames import (
    BookMsg,
    LastTradeMsg,
    PriceChangeMsg,
    frame_book_assets,
    parse_frame,
)

from . import ws_helpers as h


def _curated_recv() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for path in sorted(h.FIXTURES.glob("*.jsonl")):
        for i, text in enumerate(h.recv_data(path.name), start=1):
            out.append((f"{path.name}:{i}", text))
    return out


CURATED = _curated_recv()


def _expected(text: str) -> tuple[frozenset[str], int]:
    assets: set[str] = set()
    trades = 0
    for msg in parse_frame(text):
        if isinstance(msg, BookMsg):
            assets.add(msg.asset_id)
        elif isinstance(msg, PriceChangeMsg):
            assets.update(e.asset_id for e in msg.entries)
        elif isinstance(msg, LastTradeMsg):
            trades += 1
    return frozenset(assets), trades


def test_c1_fixture_set_is_not_empty() -> None:
    assert len(CURATED) > 20


@pytest.mark.parametrize(("where", "text"), CURATED, ids=[w for w, _ in CURATED])
def test_c1_scan_equals_parse_frame_on_every_curated_recv_line(where: str, text: str) -> None:
    scan = frame_book_assets(text)
    assets, trades = _expected(text)
    assert scan.assets == assets, where
    assert scan.trades == trades, where


def test_c1_pong_is_empty_set_not_none() -> None:
    scan = frame_book_assets("PONG")
    assert scan.assets == frozenset()
    assert scan.trades == 0


def test_c1_trade_is_empty_set_with_one_trade() -> None:
    scan = frame_book_assets(h.trade_frame())
    assert scan.assets == frozenset()
    assert scan.trades == 1


@pytest.mark.parametrize("text", ["", "not json", "{", "[{", '[{"event_type": "book"', "PING"])
def test_c1_non_json_is_unclassifiable(text: str) -> None:
    scan = frame_book_assets(text)
    assert scan.assets is None
    assert scan.trades == 0


def test_scan_returns_a_frozenset() -> None:
    assert isinstance(frame_book_assets(h.game_dump()).assets, frozenset)


def test_array_dump_gives_every_book_asset() -> None:
    assert frame_book_assets(h.game_dump()).assets == frozenset({h.GAME_TOKEN_1, h.GAME_TOKEN_2})


def test_price_change_gives_every_entry_asset_once() -> None:
    scan = frame_book_assets(h.price_change_frame())
    assert scan.assets == frozenset({h.PC_TOKEN_A, h.PC_TOKEN_B})
    assert scan.trades == 0


def test_non_book_messages_give_no_assets() -> None:
    for text in (h.best_bid_ask_frame(), h.tick_size_frame(), h.new_market_frame()):
        scan = frame_book_assets(text)
        assert scan.assets == frozenset()
        assert scan.trades == 0


def test_mixed_array_counts_trades_and_collects_books() -> None:
    book = json.loads(h.game_dump())[0]
    trade = json.loads(h.trade_frame())
    text = json.dumps([trade, book, trade])
    scan = frame_book_assets(text)
    assert scan.assets == frozenset({book["asset_id"]})
    assert scan.trades == 2


def test_scan_is_whitespace_tolerant_for_arrays() -> None:
    book = json.loads(h.game_dump())[0]
    text = "  [ \n" + json.dumps(book) + "\n ]  "
    assert frame_book_assets(text).assets == frozenset({book["asset_id"]})


def test_empty_array_is_classified_as_nothing() -> None:
    scan = frame_book_assets("[]")
    assert scan.assets == frozenset()
    assert scan.trades == 0
