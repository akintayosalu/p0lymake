"""Pure helpers for the format-2 band book tables (plan phase1-book-storage section 3).

Maps ``BandSnapshot`` / ``BandDelta`` events to ``book_event`` and ``book_level`` rows
(integer micros, integer side and kind codes), rebuilds events from those rows
(``band_event_from_rows``) and sizes rows in the SQLite record format. No I/O: the
SQLite store owns the connection and the lookup numbers.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Final
from uuid import UUID

from polymake.events.book import (
    BandDelta,
    BandDeltaPayload,
    BandEvent,
    BandSnapshot,
    BandSnapshotPayload,
    PriceLevel,
    SideLevel,
)
from polymake.events.primitives import Side, from_micros, to_micros
from polymake.events.registry import event_type_of
from polymake.store._common import to_us

__all__ = [
    "BAND_TYPE_NAMES",
    "KIND_CHANGE",
    "KIND_ENTERED",
    "KIND_SNAPSHOT",
    "SIDE_ASK",
    "SIDE_BID",
    "BookKey",
    "EventRow",
    "LevelRow",
    "SqlValue",
    "StoredBandEvent",
    "StoredLevel",
    "band_event_from_rows",
    "book_event_row",
    "book_level_rows",
    "record_size",
    "reject_band_types",
]

SqlValue = int | str | None
"""A column value as stored: INTEGER, TEXT or NULL."""

BookKey = tuple[int, int, int, int]
"""(token_no, ts_us, run_no, local_seq): the ``book_event`` primary key."""

EventRow = tuple[
    int, int, int, int, int, int | None, int | None, int | None, int | None, int | None, int | None
]
"""A ``book_event`` row in column order: the key, ``is_snapshot``, ``exch_ms``,
``epoch_no``, ``exch_seq``, ``best_bid``, ``best_ask``, ``band_width``."""

LevelRow = tuple[int, int, int, int, int, int, int, int]
"""A ``book_level`` row in column order: the key, ``side``, ``price``, ``size``, ``kind``."""

SIDE_BID: Final = 0
SIDE_ASK: Final = 1
KIND_CHANGE: Final = 0
KIND_ENTERED: Final = 1
KIND_SNAPSHOT: Final = 2

BAND_TYPE_NAMES: Final[frozenset[str]] = frozenset(
    event_type_of(cls) for cls in (BandSnapshot, BandDelta)
)
"""Event types stored in the book tables instead of ``events`` (BS1)."""


def reject_band_types(names: Iterable[str] | None) -> None:
    """Raise ``ValueError`` if a replay type filter names a band event type."""
    if names is None:
        return
    band = sorted(BAND_TYPE_NAMES.intersection(names))
    if band:
        raise ValueError(
            f"replay never yields band events ({', '.join(band)}); read them with read_book"
        )


def book_event_row(
    event: BandEvent, *, token_no: int, run_no: int, epoch_no: int | None
) -> EventRow:
    """The ``book_event`` row of a band event; ``epoch_no`` is ``None`` when unsequenced."""
    p = event.payload
    key = (token_no, to_us(event.ts), run_no, p.local_seq)
    if isinstance(p, BandSnapshotPayload):
        return (
            *key,
            1,
            p.exchange_timestamp_ms,
            epoch_no,
            p.exchange_seq,
            None,
            None,
            to_micros(p.band_width),
        )
    return (
        *key,
        0,
        p.exchange_timestamp_ms,
        epoch_no,
        p.exchange_seq,
        None if p.best_bid is None else to_micros(p.best_bid),
        None if p.best_ask is None else to_micros(p.best_ask),
        None,
    )


def _side_code(side: Side) -> int:
    return SIDE_BID if side is Side.BUY else SIDE_ASK


def _side_levels(key: BookKey, levels: Sequence[SideLevel], kind: int) -> list[LevelRow]:
    return [
        (*key, _side_code(lv.side), to_micros(lv.price), to_micros(lv.size), kind) for lv in levels
    ]


def _snapshot_levels(key: BookKey, side: int, levels: Sequence[PriceLevel]) -> list[LevelRow]:
    return [(*key, side, to_micros(lv.price), to_micros(lv.size), KIND_SNAPSHOT) for lv in levels]


def book_level_rows(
    payload: BandSnapshotPayload | BandDeltaPayload, key: BookKey
) -> list[LevelRow]:
    """The ``book_level`` rows of a band event with ``book_event`` key ``key``.

    Snapshot levels are kind 2; a delta's ``changes`` are kind 0 (size 0 = removed) and
    its ``entered`` levels kind 1. ``(side, price)`` is unique per event (E1 validates).
    """
    if isinstance(payload, BandSnapshotPayload):
        return _snapshot_levels(key, SIDE_BID, payload.bids) + _snapshot_levels(
            key, SIDE_ASK, payload.asks
        )
    return _side_levels(key, payload.changes, KIND_CHANGE) + _side_levels(
        key, payload.entered, KIND_ENTERED
    )


StoredLevel = tuple[int, int, int, int]
"""A ``book_level`` row without its key: ``side``, ``price``, ``size``, ``kind``."""

StoredBandEvent = tuple[
    int, int, int, int, int | None, str | None, int | None, int | None, int | None, int | None
]
"""A ``book_event`` row as read for ``read_book``: ``ts_us``, ``run_no``, ``local_seq``,
``is_snapshot``, ``exch_ms``, the exchange epoch text (not its number), ``exch_seq``,
``best_bid``, ``best_ask``, ``band_width``."""


def _price(micros: int | None) -> Decimal | None:
    return None if micros is None else from_micros(micros)


def band_event_from_rows(
    row: StoredBandEvent,
    levels: Sequence[StoredLevel],
    *,
    ts: datetime,
    token_id: str,
    condition_id: str,
    run_id: UUID,
) -> BandEvent:
    """Rebuild the band event that ``book_event_row`` / ``book_level_rows`` stored.

    Snapshot bids come back strictly ascending and asks strictly descending, as the
    payload requires. A delta's ``changes`` and ``entered`` come back bids first, then
    asks, each by ascending price (the ``book_level`` key order); that is the order they
    were appended in only if the producer used the same order. Prices and sizes are in
    their shortest plain form (``from_micros``), equal in value to what was appended.
    The ``event_id`` is derived again (BS5), so it equals the appended one.
    """
    _, _, local_seq, is_snapshot, exch_ms, epoch, exch_seq, best_bid, best_ask, width = row
    if is_snapshot:
        if width is None:
            raise ValueError(f"snapshot {token_id} {run_id} {local_seq} has no band_width")
        bids = _side_book(levels, SIDE_BID, descending=False)
        asks = _side_book(levels, SIDE_ASK, descending=True)
        return BandSnapshot.create(
            ts,
            BandSnapshotPayload(
                token_id=token_id,
                condition_id=condition_id,
                run_id=run_id,
                local_seq=local_seq,
                exchange_timestamp_ms=exch_ms,
                exchange_epoch=epoch,
                exchange_seq=exch_seq,
                band_width=from_micros(width),
                bids=bids,
                asks=asks,
            ),
        )
    changes: list[SideLevel] = []
    entered: list[SideLevel] = []
    for side, price, size, kind in sorted(levels, key=lambda lv: (lv[0], lv[1])):
        level = SideLevel(
            side=Side.BUY if side == SIDE_BID else Side.SELL,
            price=from_micros(price),
            size=from_micros(size),
        )
        (entered if kind == KIND_ENTERED else changes).append(level)
    return BandDelta.create(
        ts,
        BandDeltaPayload(
            token_id=token_id,
            condition_id=condition_id,
            run_id=run_id,
            local_seq=local_seq,
            exchange_timestamp_ms=exch_ms,
            exchange_epoch=epoch,
            exchange_seq=exch_seq,
            best_bid=_price(best_bid),
            best_ask=_price(best_ask),
            changes=tuple(changes),
            entered=tuple(entered),
        ),
    )


def _side_book(
    levels: Sequence[StoredLevel], side: int, *, descending: bool
) -> tuple[PriceLevel, ...]:
    """One snapshot side, ordered by price (integer micros, so exact)."""
    rows = sorted((lv for lv in levels if lv[0] == side), key=lambda lv: lv[1], reverse=descending)
    return tuple(
        PriceLevel(price=from_micros(price), size=from_micros(size)) for _, price, size, _ in rows
    )


# --- SQLite record size ------------------------------------------------------------


def _varint_len(n: int) -> int:
    """Bytes of SQLite's big-endian varint for a non-negative ``n`` (1 to 9)."""
    length = 1
    while n >= 0x80 and length < 9:
        n >>= 7
        length += 1
    return length


_INT_WIDTHS: Final = ((1, 1), (2, 2), (3, 3), (4, 4), (5, 6), (6, 8))
"""(serial type, content bytes) of SQLite's integer serial types, narrowest first."""


def _serial(value: SqlValue) -> tuple[int, int]:
    """(serial type, content bytes) of one value."""
    if value is None:
        return 0, 0
    if isinstance(value, str):
        n = len(value.encode("utf-8"))
        return 13 + 2 * n, n
    if value == 0:
        return 8, 0
    if value == 1:
        return 9, 0
    for serial, nbytes in _INT_WIDTHS:
        bound = 1 << (8 * nbytes - 1)
        if -bound <= value < bound:
            return serial, nbytes
    raise ValueError(f"{value} does not fit in a 64-bit SQLite integer")


def record_size(values: Sequence[SqlValue]) -> int:
    """Bytes of the SQLite record (header plus body) that stores ``values``.

    Follows the record format (https://www.sqlite.org/fileformat2.html#record_format)
    for schema format 4 with UTF-8 text: the header is a varint of its own size, then
    one serial-type varint per column; the body holds the content bytes. NULL and the
    integers 0 and 1 take no body bytes; other integers take 1, 2, 3, 4, 6 or 8; text
    takes its UTF-8 length. A rowid alias column (``events.seq``) is stored as NULL in
    the record, so pass ``None`` for it.

    Not counted: the cell's payload-length varint, the rowid varint of rowid tables,
    and page, cell-pointer and free-space overhead. This is the "logical" row size of
    plan section 5 (about 41 B per ``book_event`` row and 34 B per ``book_level`` row).
    """
    header = 0
    body = 0
    for value in values:
        serial, nbytes = _serial(value)
        header += _varint_len(serial)
        body += nbytes
    # The header-size varint counts itself; it is 1 byte below 127 total header bytes.
    size_len = _varint_len(header + 1)
    if _varint_len(header + size_len) != size_len:
        size_len += 1
    return header + size_len + body
