"""Frame-to-input mapping and the per-token ``local_seq`` counter (internal to ``marketdata/``).

Plans: docs/plans/phase1-marketdata.md S5 (CF2, MD5, MD6, W-ABS, W-SENTINEL) and
docs/plans/phase1-book-storage.md M4/M5 (BS4, BS6, F11).

``map_inputs`` is pure (no clock, no counter; only a DEBUG log, MD5). Books and price changes
become ``BookInput`` and ``ChangeInput`` values carrying the NEX ``epoch``/``seq`` (F11) for the
session's sequence gate, with levels in exact micros types (BS4). Trades and tick sizes become
their events with ``ts = received_at`` (BS6). Prices, sizes and ticks are range-checked here
(the parser does not); in-range ``best_bid``/``best_ask`` are passed through unchanged,
sentinels included (W-SENTINEL). ``map_inputs`` never raises on message content.

``SeqCounter`` numbers the session's band events per token (CF2).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, TypeAlias

from pydantic import BaseModel, ConfigDict, Field

from polymake.events import (
    Component,
    TickSizeChanged,
    TickSizeChangedPayload,
    TradeObserved,
    TradePayload,
)
from polymake.events.book import PriceLevel as MicroLevel
from polymake.events.primitives import MicroPrice, MicroSize, Side
from polymake.marketdata.frames import (
    BestBidAskMsg,
    BookMsg,
    LastTradeMsg,
    Level,
    Malformed,
    MarketResolvedMsg,
    Msg,
    NewMarketMsg,
    Pong,
    PriceChangeEntry,
    PriceChangeMsg,
    TickSizeMsg,
    UnknownMsg,
)

__all__ = [
    "DROP_BEST_BID_ASK",
    "DROP_INVALID_LEVEL",
    "DROP_INVALID_TICK_SIZE",
    "DROP_INVALID_TRADE",
    "DROP_MALFORMED",
    "DROP_MARKET_RESOLVED",
    "DROP_NEW_MARKET",
    "DROP_PONG",
    "DROP_UNKNOWN_EVENT_TYPE",
    "DROP_UNSUBSCRIBED_ASSET",
    "DROP_ZERO_SIZE_TRADE",
    "BookInput",
    "ChangeEntry",
    "ChangeInput",
    "FrameEvent",
    "Input",
    "InputResult",
    "SeqCounter",
    "map_inputs",
]

_log = logging.getLogger(__name__)

DROP_UNSUBSCRIBED_ASSET: Final = "unsubscribed_asset"
DROP_INVALID_LEVEL: Final = "invalid_level"
DROP_ZERO_SIZE_TRADE: Final = "zero_size_trade"
DROP_INVALID_TRADE: Final = "invalid_trade"
"""A trade with a price outside ``[0, 1]`` or a negative size (no resync: not a book)."""
DROP_INVALID_TICK_SIZE: Final = "invalid_tick_size"
DROP_BEST_BID_ASK: Final = "best_bid_ask"
DROP_NEW_MARKET: Final = "new_market"
DROP_MARKET_RESOLVED: Final = "market_resolved"
DROP_UNKNOWN_EVENT_TYPE: Final = "unknown_event_type"
DROP_MALFORMED: Final = "malformed"
DROP_PONG: Final = "pong"

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
_SOURCE: Final = Component.MARKETDATA
_BUILD_ERRORS: Final = (ValueError, ArithmeticError)
"""What building a model from frame values can raise: ``pydantic.ValidationError`` is a
``ValueError``; ``OverflowError`` (datetime) and ``decimal`` errors are ``ArithmeticError``."""


class SeqCounter:
    """Per-token ``local_seq`` (CF2): 1, 2, 3, ... per token, for one process run.

    Never reset by a resync, reconnect, unsubscribe or re-subscribe.
    """

    def __init__(self) -> None:
        self._last: dict[str, int] = {}

    def peek(self, token_id: str) -> int:
        """The number ``next`` would return, without consuming it."""
        return self._last.get(token_id, 0) + 1

    def next(self, token_id: str) -> int:
        value = self.peek(token_id)
        self._last[token_id] = value
        return value


# --- helpers -----------------------------------------------------------------


def _valid_tick(tick: Decimal) -> bool:
    return Decimal(0) < tick <= Decimal(1)


def _epoch_ms(timestamp_ms: int | None) -> datetime | None:
    """Integer arithmetic; raises ``OverflowError`` past year 9999."""
    if timestamp_ms is None:
        return None
    seconds, millis = divmod(timestamp_ms, 1000)
    return _EPOCH + timedelta(seconds=seconds, microseconds=millis * 1000)


def _trade_payload(msg: LastTradeMsg) -> TradePayload:
    """Raises a ``_BUILD_ERRORS`` member if any value is out of range."""
    return TradePayload(
        token_id=msg.asset_id,
        condition_id=msg.market,
        price=msg.price,
        size=msg.size,
        side=msg.side,
        source_ts=_epoch_ms(msg.timestamp_ms),
        trade_id=None,
        maker_address=None,
        taker_address=None,
        tx_hash=msg.transaction_hash,
        origin="clob_ws",
        raw=msg.raw,
    )


# --- map_inputs (book-storage plan M4) ----------------------------------------

_FROZEN: Final = ConfigDict(frozen=True, extra="forbid")


class BookInput(BaseModel):
    """One token's full book from a ``book`` message.

    ``epoch``/``seq`` are ``None`` for an unsequenced book (old engine, or the subscribe
    reply, which NEX serves from a cache, F11). Levels keep the order sent.
    """

    model_config = _FROZEN

    token_id: str
    condition_id: str
    exchange_timestamp_ms: int | None = Field(ge=0, strict=True)
    epoch: str | None
    seq: int | None = Field(strict=True)
    bids: tuple[MicroLevel, ...]
    asks: tuple[MicroLevel, ...]


class ChangeEntry(BaseModel):
    """One ``price_changes[]`` entry: an absolute size (0 removes) and its sequence.

    ``best_bid``/``best_ask`` are the exchange-reported values, sentinels (0 and 1) passed
    through (W-SENTINEL). ``BUY`` is a bid level and ``SELL`` an ask level.
    """

    model_config = _FROZEN

    epoch: str | None
    seq: int | None = Field(strict=True)
    side: Side
    price: MicroPrice
    size: MicroSize
    best_bid: MicroPrice | None
    best_ask: MicroPrice | None


class ChangeInput(BaseModel):
    """One token's entries of a ``price_change`` frame, in frame order (at least one)."""

    model_config = _FROZEN

    token_id: str
    condition_id: str
    exchange_timestamp_ms: int | None = Field(ge=0, strict=True)
    entries: tuple[ChangeEntry, ...] = Field(min_length=1)


Input: TypeAlias = BookInput | ChangeInput
"""Book input for the session's sequence gate and band functions (M5)."""

FrameEvent: TypeAlias = TradeObserved | TickSizeChanged
"""An event ``map_inputs`` builds directly, with ``ts = received_at``."""


@dataclass(frozen=True, slots=True)
class InputResult:
    """What one message mapped to.

    ``inputs`` holds books and changes in message order (changes by each token's first
    entry). ``events`` holds trades and tick sizes. ``resync_tokens`` holds subscribed
    tokens that had an ``invalid_level`` in this message; it never includes a
    ``Malformed`` message's asset ids (the session reads those from the ``Malformed``).
    """

    inputs: tuple[Input, ...] = ()
    events: tuple[FrameEvent, ...] = ()
    dropped: Counter[str] = field(default_factory=lambda: Counter[str]())
    resync_tokens: frozenset[str] = frozenset()


def map_inputs(msg: Msg, *, subscribed: Collection[str], received_at: datetime) -> InputResult:
    """Map one parsed message to session inputs and events. Pure; never raises on content.

    Drops (S5 criteria 6, 9, 11): an asset not in ``subscribed`` is ``unsubscribed_asset``
    (per message, or per entry of a ``price_change``); a zero-size trade is
    ``zero_size_trade``; ``best_bid_ask``, ``new_market``, ``market_resolved``, unknown,
    malformed and ``PONG`` messages are counted by kind (the custom-feature ones are also
    logged at DEBUG, MD5).

    A book level or change entry whose price, size or best price is not an exact micros
    value in range (``MicroPrice``/``MicroSize``, BS4) counts one ``invalid_level`` and puts
    its token in ``resync_tokens``. That token's whole input for this message is withheld:
    a book missing a level is not the exchange's book, and the token's remaining entries
    would only be dropped while it awaits its resync book (BS8). Other tokens still map.
    """
    match msg:
        case BookMsg():
            return _input_book(msg, subscribed)
        case PriceChangeMsg():
            return _input_changes(msg, subscribed)
        case LastTradeMsg():
            return _input_trade(msg, subscribed, received_at)
        case TickSizeMsg():
            return _input_tick_size(msg, subscribed, received_at)
        case BestBidAskMsg():
            return _input_custom_feature(DROP_BEST_BID_ASK, msg.market)
        case NewMarketMsg():
            return _input_custom_feature(DROP_NEW_MARKET, msg.market)
        case MarketResolvedMsg():
            return _input_custom_feature(DROP_MARKET_RESOLVED, msg.market)
        case UnknownMsg():
            return _input_drop(DROP_UNKNOWN_EVENT_TYPE)
        case Malformed():
            return _input_drop(DROP_MALFORMED)
        case Pong():
            return _input_drop(DROP_PONG)


def _input_drop(reason: str) -> InputResult:
    return InputResult(dropped=Counter({reason: 1}))


def _input_custom_feature(reason: str, market: str) -> InputResult:
    """MD5: custom-feature messages give nothing; counted and logged at DEBUG."""
    _log.debug("dropped %s message for market %s (MD5)", reason, market)
    return _input_drop(reason)


def _invalid(token_id: str, count: int) -> InputResult:
    return InputResult(
        dropped=Counter({DROP_INVALID_LEVEL: count}), resync_tokens=frozenset({token_id})
    )


def _micro_levels(levels: tuple[Level, ...]) -> tuple[tuple[MicroLevel, ...], int]:
    """Levels that are exact micros values in range, and the number that are not."""
    kept: list[MicroLevel] = []
    for price, size in levels:
        try:
            kept.append(MicroLevel(price=price, size=size))
        except _BUILD_ERRORS:
            continue
    return tuple(kept), len(levels) - len(kept)


def _input_book(msg: BookMsg, subscribed: Collection[str]) -> InputResult:
    if msg.asset_id not in subscribed:
        return _input_drop(DROP_UNSUBSCRIBED_ASSET)
    bids, bad_bids = _micro_levels(msg.bids)
    asks, bad_asks = _micro_levels(msg.asks)
    if bad_bids or bad_asks:
        return _invalid(msg.asset_id, bad_bids + bad_asks)
    try:
        book = BookInput(
            token_id=msg.asset_id,
            condition_id=msg.market,
            exchange_timestamp_ms=msg.timestamp_ms,
            epoch=msg.epoch,
            seq=msg.seq,
            bids=bids,
            asks=asks,
        )
    except _BUILD_ERRORS:
        return _invalid(msg.asset_id, 1)
    return InputResult(inputs=(book,))


def _change_entry(entry: PriceChangeEntry) -> ChangeEntry | None:
    try:
        return ChangeEntry(
            epoch=entry.epoch,
            seq=entry.seq,
            side=entry.side,
            price=entry.price,
            size=entry.size,
            best_bid=entry.best_bid,
            best_ask=entry.best_ask,
        )
    except _BUILD_ERRORS:
        return None


def _input_changes(msg: PriceChangeMsg, subscribed: Collection[str]) -> InputResult:
    dropped: Counter[str] = Counter()
    resync: set[str] = set()
    # Valid entries per token, ordered by each token's first entry.
    by_token: dict[str, list[ChangeEntry]] = {}
    for entry in msg.entries:
        if entry.asset_id not in subscribed:
            dropped[DROP_UNSUBSCRIBED_ASSET] += 1
            continue
        kept = by_token.setdefault(entry.asset_id, [])
        change = _change_entry(entry)
        if change is None:
            dropped[DROP_INVALID_LEVEL] += 1
            resync.add(entry.asset_id)
        else:
            kept.append(change)
    inputs: list[Input] = []
    for token_id, entries in by_token.items():
        if token_id in resync or not entries:
            continue
        inputs.append(
            ChangeInput(
                token_id=token_id,
                condition_id=msg.market,
                exchange_timestamp_ms=msg.timestamp_ms,
                entries=tuple(entries),
            )
        )
    return InputResult(inputs=tuple(inputs), dropped=dropped, resync_tokens=frozenset(resync))


def _input_trade(msg: LastTradeMsg, subscribed: Collection[str], ts: datetime) -> InputResult:
    if msg.asset_id not in subscribed:
        return _input_drop(DROP_UNSUBSCRIBED_ASSET)
    if msg.size.is_zero():
        return _input_drop(DROP_ZERO_SIZE_TRADE)
    try:
        payload = _trade_payload(msg)
    except _BUILD_ERRORS:  # price outside [0, 1], bad size, or timestamp past year 9999
        return _input_drop(DROP_INVALID_TRADE)
    return InputResult(events=(TradeObserved(ts=ts, source=_SOURCE, payload=payload),))


def _input_tick_size(msg: TickSizeMsg, subscribed: Collection[str], ts: datetime) -> InputResult:
    if msg.asset_id not in subscribed:
        return _input_drop(DROP_UNSUBSCRIBED_ASSET)
    if not (_valid_tick(msg.old_tick_size) and _valid_tick(msg.new_tick_size)):
        return _input_drop(DROP_INVALID_TICK_SIZE)
    try:
        payload = TickSizeChangedPayload(
            token_id=msg.asset_id,
            condition_id=msg.market,
            old_tick_size=msg.old_tick_size,
            new_tick_size=msg.new_tick_size,
            exchange_timestamp_ms=msg.timestamp_ms,
            raw=msg.raw,
        )
    except _BUILD_ERRORS:
        return _input_drop(DROP_INVALID_TICK_SIZE)
    return InputResult(events=(TickSizeChanged(ts=ts, source=_SOURCE, payload=payload),))
