"""Frame-to-event mapping and the per-token ``local_seq`` counter (internal to ``marketdata/``).

Plan: docs/plans/phase1-marketdata.md S5 (CF2, CF3/MD10, MD5, MD6, W-ABS, W-SENTINEL).
Pure apart from the injected clock and the counter. Prices, sizes and ticks are range-checked
here (the parser does not): bad book levels and price-change entries (including a
``best_bid``/``best_ask`` outside ``[0, 1]``) are dropped one by one as ``invalid_level`` and
their asset is returned in ``resync_tokens``. In-range ``best_bid``/``best_ask`` are passed
through unchanged, sentinels included (W-SENTINEL).

``map_message`` never raises on message content. A value the event models reject (for
example a size too large for a float, which ``allow_inf_nan=False`` refuses) is dropped like
an out-of-range one. A ``local_seq`` is consumed only once its event's payload has validated,
so a drop never leaves a gap (CF2).

``map_inputs`` (book-storage plan M4) is the replacement beside it, used by the session from
M5: pure (no clock, no counter; only a DEBUG log, MD5). Books and price changes become
``BookInput`` and ``ChangeInput`` values carrying the NEX ``epoch``/``seq`` (F11) for the
sequence gate, with levels in exact micros types (BS4). Trades and tick sizes become their
events with ``ts = received_at`` (BS6).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Final, TypeAlias, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from polymake.contracts.clock import Clock
from polymake.events import (
    BookDelta,
    BookDeltaPayload,
    BookSnapshot,
    BookSnapshotPayload,
    Component,
    LevelChange,
    PriceLevel,
    TickSizeChanged,
    TickSizeChangedPayload,
    TradeObserved,
    TradePayload,
)
from polymake.events.base import EventBase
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
    "MapResult",
    "SeqCounter",
    "map_inputs",
    "map_message",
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

_P = TypeVar("_P")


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


@dataclass(frozen=True, slots=True)
class MapResult:
    """What one message mapped to.

    ``resync_tokens`` holds subscribed assets that had an ``invalid_level`` in this message.
    It never includes a ``Malformed`` message's asset ids: S10 reads those from the
    ``Malformed`` itself.
    """

    events: tuple[EventBase, ...] = ()
    dropped: Counter[str] = field(default_factory=lambda: Counter[str]())
    resync_tokens: frozenset[str] = frozenset()


def map_message(
    msg: Msg, *, subscribed: Collection[str], seq: SeqCounter, clock: Clock
) -> MapResult:
    """Map one parsed message to events. ``ts`` is ``clock.now()``, once per event in order."""
    match msg:
        case BookMsg():
            return _map_book(msg, subscribed, seq, clock)
        case PriceChangeMsg():
            return _map_price_change(msg, subscribed, seq, clock)
        case LastTradeMsg():
            return _map_trade(msg, subscribed, clock)
        case TickSizeMsg():
            return _map_tick_size(msg, subscribed, clock)
        case BestBidAskMsg():
            return _drop_custom_feature(DROP_BEST_BID_ASK, msg.market)
        case NewMarketMsg():
            return _drop_custom_feature(DROP_NEW_MARKET, msg.market)
        case MarketResolvedMsg():
            return _drop_custom_feature(DROP_MARKET_RESOLVED, msg.market)
        case UnknownMsg():
            return _drop(DROP_UNKNOWN_EVENT_TYPE)
        case Malformed():
            return _drop(DROP_MALFORMED)
        case Pong():
            return _drop(DROP_PONG)


# --- helpers -----------------------------------------------------------------


def _drop(reason: str, count: int = 1) -> MapResult:
    return MapResult(dropped=Counter({reason: count}))


def _drop_custom_feature(reason: str, market: str) -> MapResult:
    """MD5: custom-feature messages publish nothing; counted and logged at DEBUG."""
    _log.debug("dropped %s message for market %s (MD5)", reason, market)
    return _drop(reason)


def _counter(reason: str, count: int) -> Counter[str]:
    return Counter({reason: count}) if count else Counter()


def _valid_price(price: Decimal) -> bool:
    return Decimal(0) <= price <= Decimal(1)


def _valid_best(value: Decimal | None) -> bool:
    return value is None or _valid_price(value)


def _valid_tick(tick: Decimal) -> bool:
    return Decimal(0) < tick <= Decimal(1)


def _epoch_ms(timestamp_ms: int | None) -> datetime | None:
    """Integer arithmetic; raises ``OverflowError`` past year 9999."""
    if timestamp_ms is None:
        return None
    seconds, millis = divmod(timestamp_ms, 1000)
    return _EPOCH + timedelta(seconds=seconds, microseconds=millis * 1000)


def _numbered(seq: SeqCounter, token_id: str, build: Callable[[int], _P]) -> _P | None:
    """Build a book payload with the token's next ``local_seq``, consuming it only on success."""
    try:
        payload = build(seq.peek(token_id))
    except _BUILD_ERRORS:
        return None
    seq.next(token_id)
    return payload


# --- book snapshot -----------------------------------------------------------


def _price_level(price: Decimal, size: Decimal) -> PriceLevel | None:
    try:
        return PriceLevel(price=price, size=size)
    except _BUILD_ERRORS:
        return None


def _price_levels(levels: tuple[Level, ...]) -> tuple[tuple[PriceLevel, ...], int]:
    """Valid levels in the order sent, and the number of invalid ones dropped."""
    built = [_price_level(price, size) for price, size in levels]
    kept = tuple(level for level in built if level is not None)
    return kept, len(built) - len(kept)


def _map_book(
    msg: BookMsg, subscribed: Collection[str], seq: SeqCounter, clock: Clock
) -> MapResult:
    if msg.asset_id not in subscribed:
        return _drop(DROP_UNSUBSCRIBED_ASSET)
    bids, bad_bids = _price_levels(msg.bids)
    asks, bad_asks = _price_levels(msg.asks)
    bad = bad_bids + bad_asks
    payload = _numbered(
        seq,
        msg.asset_id,
        lambda local_seq: BookSnapshotPayload(
            token_id=msg.asset_id,
            condition_id=msg.market,
            local_seq=local_seq,
            hash=msg.hash,
            exchange_timestamp_ms=msg.timestamp_ms,
            best_bid=None,  # the exchange does not send them on ``book`` (CF15)
            best_ask=None,
            raw=msg.raw,
            bids=bids,
            asks=asks,
        ),
    )
    if payload is None:
        return MapResult(
            dropped=_counter(DROP_INVALID_LEVEL, bad + 1),
            resync_tokens=frozenset({msg.asset_id}),
        )
    return MapResult(
        events=(BookSnapshot(ts=clock.now(), source=_SOURCE, payload=payload),),
        dropped=_counter(DROP_INVALID_LEVEL, bad),
        resync_tokens=frozenset({msg.asset_id}) if bad else frozenset(),
    )


# --- book deltas -------------------------------------------------------------


def _map_price_change(
    msg: PriceChangeMsg, subscribed: Collection[str], seq: SeqCounter, clock: Clock
) -> MapResult:
    dropped: Counter[str] = Counter()
    resync: set[str] = set()
    # Valid (entry, change) pairs per asset, ordered by each asset's first entry.
    by_asset: dict[str, list[tuple[PriceChangeEntry, LevelChange]]] = {}
    for entry in msg.entries:
        if entry.asset_id not in subscribed:
            dropped[DROP_UNSUBSCRIBED_ASSET] += 1
            continue
        kept = by_asset.setdefault(entry.asset_id, [])
        change = _level_change(entry)
        if change is None:
            dropped[DROP_INVALID_LEVEL] += 1
            resync.add(entry.asset_id)
        else:
            kept.append((entry, change))
    events: list[EventBase] = []
    for asset_id, pairs in by_asset.items():
        if not pairs:
            continue
        payload = _numbered(seq, asset_id, partial(_delta_payload, msg, asset_id, pairs))
        if payload is None:
            dropped[DROP_INVALID_LEVEL] += 1
            resync.add(asset_id)
            continue
        events.append(BookDelta(ts=clock.now(), source=_SOURCE, payload=payload))
    return MapResult(events=tuple(events), dropped=dropped, resync_tokens=frozenset(resync))


def _level_change(entry: PriceChangeEntry) -> LevelChange | None:
    """The entry as a level change, or ``None`` if any of its values is out of range."""
    if not (_valid_best(entry.best_bid) and _valid_best(entry.best_ask)):
        return None
    try:
        return LevelChange(side=entry.side, price=entry.price, size=entry.size)
    except _BUILD_ERRORS:
        return None


def _delta_payload(
    msg: PriceChangeMsg,
    asset_id: str,
    pairs: list[tuple[PriceChangeEntry, LevelChange]],
    local_seq: int,
) -> BookDeltaPayload:
    """One token's changes (W-ABS: absolute sizes). ``hash``/``best_*`` from its last entry."""
    last = pairs[-1][0]
    return BookDeltaPayload(
        token_id=asset_id,
        condition_id=msg.market,
        local_seq=local_seq,
        hash=last.hash,
        exchange_timestamp_ms=msg.timestamp_ms,
        best_bid=last.best_bid,  # W-SENTINEL values are passed through unchanged
        best_ask=last.best_ask,
        raw=msg.raw,  # the whole frame (CF3)
        changes=tuple(change for _, change in pairs),
    )


# --- trades and tick sizes ---------------------------------------------------


def _map_trade(msg: LastTradeMsg, subscribed: Collection[str], clock: Clock) -> MapResult:
    if msg.asset_id not in subscribed:
        return _drop(DROP_UNSUBSCRIBED_ASSET)
    if msg.size.is_zero():
        return _drop(DROP_ZERO_SIZE_TRADE)
    try:
        payload = _trade_payload(msg)
    except _BUILD_ERRORS:  # price outside [0, 1], bad size, or timestamp past year 9999
        return _drop(DROP_INVALID_TRADE)
    return MapResult(events=(TradeObserved(ts=clock.now(), source=_SOURCE, payload=payload),))


def _map_tick_size(msg: TickSizeMsg, subscribed: Collection[str], clock: Clock) -> MapResult:
    if msg.asset_id not in subscribed:
        return _drop(DROP_UNSUBSCRIBED_ASSET)
    if not (_valid_tick(msg.old_tick_size) and _valid_tick(msg.new_tick_size)):
        return _drop(DROP_INVALID_TICK_SIZE)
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
        return _drop(DROP_INVALID_TICK_SIZE)
    return MapResult(events=(TickSizeChanged(ts=clock.now(), source=_SOURCE, payload=payload),))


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
