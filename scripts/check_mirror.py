"""Offline mirror check over a CLOB market-WebSocket capture (plan phase1-book-storage.md M8).

Reads a ``ws.jsonl`` capture in the ``scripts/spike_capture.py`` format (one JSON object per
line: ``recv_ns``, ``conn``, ``dir``, ``data``). Only ``dir == "recv"`` frames are used; their
``data`` is JSON text holding one message object or an array of them (plain-text frames such as
``PONG`` are skipped). Standard library only: no network, no project imports, writes nothing.

Usage:
  python -I scripts/check_mirror.py <ws.jsonl> [--neg-risk MAP.json]

``MAP.json`` is a JSON object of condition id -> bool (the Gamma ``negRisk`` flag, collected by
the operator). A market missing from it, or run without it, has class ``unknown``.

The checks (docs/polymarket/clob-ws-book-storage-rq.md, RQ-B2 checks (a) to (c)); "mirrored"
means CF22: token B's book equals token A's with every bid (p, s) an ask (1 - p, s) and every
ask a bid; best prices mirror as b' = 1 - a, so the sentinels 0 and 1 mirror arithmetically.

(a) Counts entry pairs. Within each ``price_change`` frame the entries are paired across the
    two tokens: by ``(epoch, seq)`` when sequenced (NEX), otherwise by position (the n-th entry
    of one token with the n-th of the other). A pair is ok when the prices sum to 1, the sizes
    are equal, the sides are opposite and ``best_bid``/``best_ask`` are mirrored. Each
    unmatched entry is one violation.
(b) Counts ``book`` pairs: two consecutive ``book`` messages of a market for different tokens,
    with no ``price_change`` for the market between them. A pair with equal ``timestamp``
    shows one book state and is ok when the level sets are mirrored (else a violation); a pair
    with different timestamps counts as ``b_skew`` and the newer book waits for the next pair.
(c) Counts frames, not incidents. Each token's book is rebuilt independently from its ``book``
    messages and its own ``price_change`` entries. After every frame that changes a market
    whose two tokens both have a rebuilt book, the two books are compared: ok when mirrored.
    One divergence lasting n frames counts n violations.

A market's rebuilt books and waiting ``book`` are dropped when one of its frames arrives on a
different ``conn`` than its last one, and on an ``event`` ``open`` of its last connection (a
reconnect re-sends books, possibly one token at a time). Books and entries without a string
``asset_id`` are skipped.

The counts may differ from the live market-data counter (BS21): this script counts duplicate
frames each time they appear, skips (c) for a market with more than two tokens, and pairs the
sequenced and unsequenced entries of one frame separately.

Prints one line per market, in order of first appearance::

  market=<condition id> class=<neg_risk|binary|unknown> a_ok=<n> a_violation=<n> b_ok=<n> \
b_violation=<n> b_skew=<n> c_ok=<n> c_violation=<n>

(on one line), then one ``total`` line per class. Exit code 0.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

ONE = Decimal(1)
COUNTERS = ("a_ok", "a_violation", "b_ok", "b_violation", "b_skew", "c_ok", "c_violation")

Levels = dict[Decimal, Decimal]


@dataclass
class Book:
    bids: Levels = field(default_factory=lambda: {})
    asks: Levels = field(default_factory=lambda: {})


@dataclass
class Market:
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(COUNTERS, 0))
    tokens: list[str] = field(default_factory=lambda: [])
    books: dict[str, Book] = field(default_factory=lambda: {})
    pending: tuple[str, object, Book] | None = None  # (b): token, timestamp, waiting book
    conn: object = None  # connection of the market's last frame

    def reset(self) -> None:
        """Drop the rebuilt books and the waiting book (a reconnect re-sends books)."""
        self.books.clear()
        self.pending = None


def dec(value: object) -> Decimal | None:
    """Parse a decimal string; ``None`` for missing, empty or malformed values."""
    if not isinstance(value, str | int) or isinstance(value, bool) or value == "":
        return None
    try:
        out = Decimal(value)
    except InvalidOperation:
        return None
    return out if out.is_finite() else None


def mirror_price(value: Decimal | None) -> Decimal | None:
    return None if value is None else ONE - value


def parse_levels(raw: object) -> Levels:
    out: Levels = {}
    if not isinstance(raw, list):
        return out
    for item in cast(list[Any], raw):
        if not isinstance(item, dict):
            continue
        level = cast(dict[str, Any], item)
        price, size = dec(level.get("price")), dec(level.get("size"))
        if price is not None and size is not None and size != 0:
            out[price] = size
    return out


def mirror_levels(levels: Levels) -> Levels:
    return {ONE - price: size for price, size in levels.items()}


def books_mirrored(a: Book, b: Book) -> bool:
    return b.asks == mirror_levels(a.bids) and b.bids == mirror_levels(a.asks)


def entry_pair_ok(a: dict[str, Any], b: dict[str, Any]) -> bool:
    pa, pb = dec(a.get("price")), dec(b.get("price"))
    sa, sb = dec(a.get("size")), dec(b.get("size"))
    if pa is None or pb is None or sa is None or sb is None:
        return False
    sides = {str(a.get("side", "")).upper(), str(b.get("side", "")).upper()}
    return (
        pa + pb == ONE
        and sa == sb
        and sides == {"BUY", "SELL"}
        and dec(b.get("best_bid")) == mirror_price(dec(a.get("best_ask")))
        and dec(b.get("best_ask")) == mirror_price(dec(a.get("best_bid")))
    )


def pair_entries(entries: list[dict[str, Any]]) -> tuple[list[tuple[Any, Any]], int]:
    """Pair one group's entries across tokens by position; return the pairs and unmatched count."""
    by_token: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_token.setdefault(str(entry.get("asset_id")), []).append(entry)
    lists = list(by_token.values())
    if len(lists) < 2:
        return [], len(entries)
    pairs = list(zip(lists[0], lists[1], strict=False))
    return pairs, len(entries) - 2 * len(pairs)


def check_a(entries: list[dict[str, Any]]) -> tuple[int, int]:
    """Check (a) on one frame's entries: return (ok, violation)."""
    groups: dict[object, list[dict[str, Any]]] = {}
    unsequenced: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("seq") is None:
            unsequenced.append(entry)
        else:
            groups.setdefault((entry.get("epoch"), entry.get("seq")), []).append(entry)
    ok = bad = 0
    for group in [*groups.values(), unsequenced]:
        if not group:
            continue
        pairs, unmatched = pair_entries(group)
        bad += unmatched
        for a, b in pairs:
            if entry_pair_ok(a, b):
                ok += 1
            else:
                bad += 1
    return ok, bad


class Checker:
    def __init__(self) -> None:
        self.markets: dict[str, Market] = {}

    def market(self, market_id: str) -> Market:
        return self.markets.setdefault(market_id, Market())

    def on_open(self, conn: object) -> None:
        """An ``event`` ``open``: reset every market whose last frame came on ``conn``."""
        for m in self.markets.values():
            if m.conn == conn:
                m.reset()

    def frame(self, data: str, conn: object) -> None:
        try:
            parsed: object = json.loads(data)
        except ValueError:
            return  # plain text, e.g. PONG
        items: list[Any] = cast(list[Any], parsed) if isinstance(parsed, list) else [parsed]
        touched: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            msg = cast(dict[str, Any], item)
            market_id = msg.get("market")
            if not isinstance(market_id, str):
                continue
            kind = msg.get("event_type")
            is_book = kind == "book" or (kind is None and "bids" in msg and "asks" in msg)
            if not is_book and kind != "price_change":
                continue
            m = self.market(market_id)
            if m.conn is not None and m.conn != conn:
                m.reset()
            m.conn = conn
            changed = self.on_book(m, msg) if is_book else self.on_price_change(m, msg)
            if changed and market_id not in touched:
                touched.append(market_id)
        for market_id in touched:
            self.check_c(self.markets[market_id])

    def on_book(self, m: Market, msg: dict[str, Any]) -> bool:
        token = msg.get("asset_id")
        if not isinstance(token, str):
            return False
        if token not in m.tokens:
            m.tokens.append(token)
        stamp: object = msg.get("timestamp")
        book = Book(bids=parse_levels(msg.get("bids")), asks=parse_levels(msg.get("asks")))
        m.books[token] = Book(bids=dict(book.bids), asks=dict(book.asks))
        if m.pending is not None and m.pending[0] != token:
            if m.pending[1] == stamp:
                key = "b_ok" if books_mirrored(m.pending[2], book) else "b_violation"
                m.counts[key] += 1
                m.pending = None
                return True
            m.counts["b_skew"] += 1
        m.pending = (token, stamp, book)
        return True

    def on_price_change(self, m: Market, msg: dict[str, Any]) -> bool:
        raw = msg.get("price_changes")
        entries = (
            [
                cast(dict[str, Any], e)
                for e in cast(list[Any], raw)
                if isinstance(e, dict) and isinstance(cast(dict[str, Any], e).get("asset_id"), str)
            ]
            if isinstance(raw, list)
            else []
        )
        if not entries:
            return False
        m.pending = None
        ok, bad = check_a(entries)
        m.counts["a_ok"] += ok
        m.counts["a_violation"] += bad
        for entry in entries:
            token = str(entry["asset_id"])
            if token not in m.tokens:
                m.tokens.append(token)
            book = m.books.get(token)
            price, size = dec(entry.get("price")), dec(entry.get("size"))
            if book is None or price is None or size is None:
                continue
            side = str(entry.get("side", "")).upper()
            levels = book.bids if side == "BUY" else book.asks if side == "SELL" else None
            if levels is None:
                continue
            if size == 0:
                levels.pop(price, None)
            else:
                levels[price] = size
        return True

    def check_c(self, m: Market) -> None:
        if len(m.tokens) != 2 or not all(t in m.books for t in m.tokens):
            return
        a, b = (m.books[t] for t in m.tokens)
        m.counts["c_ok" if books_mirrored(a, b) else "c_violation"] += 1


def records(path: Path) -> Iterator[tuple[str, object, str]]:
    """Yield ``(dir, conn, data)`` for each capture line whose ``data`` is a string."""
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                rec: object = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            record = cast(dict[str, Any], rec)
            data, direction = record.get("data"), record.get("dir")
            if isinstance(data, str) and isinstance(direction, str):
                yield direction, record.get("conn"), data


def load_neg_risk(path: Path | None) -> dict[str, bool]:
    if path is None:
        return {}
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit(f"{path}: expected a JSON object of condition id -> bool")
    out: dict[str, bool] = {}
    for key, value in cast(dict[str, Any], raw).items():
        if isinstance(value, bool):
            out[str(key)] = value
        else:
            print(f"warning: {path}: {key}={value!r} not a bool, class unknown", file=sys.stderr)
    return out


def market_class(market_id: str, neg_risk: dict[str, bool]) -> str:
    flag = neg_risk.get(market_id)
    return "unknown" if flag is None else "neg_risk" if flag else "binary"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline CF22 mirror check over a ws.jsonl.")
    parser.add_argument("capture", type=Path, help="ws.jsonl from scripts/spike_capture.py")
    parser.add_argument("--neg-risk", type=Path, default=None, help="JSON condition id -> bool")
    args = parser.parse_args(argv)
    neg_risk = load_neg_risk(cast(Path | None, args.neg_risk))

    checker = Checker()
    for direction, conn, data in records(cast(Path, args.capture)):
        if direction == "recv":
            checker.frame(data, conn)
        elif direction == "event" and data == "open":
            checker.on_open(conn)

    totals: dict[str, dict[str, int]] = {}
    for market_id, m in checker.markets.items():
        cls = market_class(market_id, neg_risk)
        counts = " ".join(f"{k}={m.counts[k]}" for k in COUNTERS)
        print(f"market={market_id} class={cls} {counts}")
        total = totals.setdefault(cls, dict.fromkeys(("markets", *COUNTERS), 0))
        total["markets"] += 1
        for k in COUNTERS:
            total[k] += m.counts[k]
    for cls, total in totals.items():
        print(f"total class={cls} " + " ".join(f"{k}={v}" for k, v in total.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
