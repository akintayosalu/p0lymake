"""Parsed CLOB market-channel messages (internal to ``marketdata/``).

Plan: docs/plans/phase1-marketdata.md section 2.4 (types, S3) and S4 (``parse_frame``).
Decimal fields accept only ``str`` or ``Decimal``, must be finite and keep their exponent
(O9). They are deliberately not range-checked: the parser does not range-check (S4), and the
mapper drops out-of-range values per entry (S5).
``raw`` is the verbatim source text of the message (CF3, MD10): the whole frame for an
object frame, and the element's exact substring for an element of an array frame.

Book-storage plan M4 adds the NEX sequence keys (F11): ``BookMsg`` and each
``PriceChangeEntry`` carry optional ``epoch`` (a JSON string) and ``seq`` (a JSON integer).
Both are ``None`` when absent or null. Any other type makes the message ``Malformed``.

The exchange ``hash`` key (on books and price-change entries) is not parsed: nothing used it
after the legacy mapping went (book-storage BS23), and NEX sends it empty. Its value, of any
type, is ignored.

Book-storage plan M6 adds ``frame_book_assets``, the cheap scan of an inbound frame the runner
drops on backpressure (BS9).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from decimal import Decimal
from typing import Annotated, NamedTuple, TypeAlias, cast

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from polymake.events.primitives import ExactDecimal, Side

__all__ = [
    "BestBidAskMsg",
    "BookMsg",
    "ExchangeSeq",
    "FrameDecimal",
    "FrameScan",
    "LastTradeMsg",
    "Level",
    "Malformed",
    "MarketResolvedMsg",
    "Msg",
    "NewMarketMsg",
    "Pong",
    "PriceChangeEntry",
    "PriceChangeMsg",
    "TickSizeMsg",
    "TimestampMs",
    "UnknownMsg",
    "frame_book_assets",
    "parse_frame",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

TimestampMs = Annotated[int, Field(strict=True, ge=0)]
"""Exchange timestamp in epoch milliseconds. Strict: no float, str or bool coercion."""

ExchangeSeq = Annotated[int, Field(strict=True, ge=0)]
"""NEX per-market sequence number (book-storage F11), ``>= 0``. Strict: no float, str or
bool. A negative value makes the message ``Malformed``."""


def _finite(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("decimal must be finite (no NaN or Infinity)")
    return value


FrameDecimal = Annotated[ExactDecimal, AfterValidator(_finite)]
"""Exact finite decimal from ``str`` or ``Decimal`` only; any range. Exponent is kept."""

Level = tuple[FrameDecimal, FrameDecimal]
"""One ``(price, size)`` book level in exchange order."""


class BookMsg(BaseModel):
    model_config = _FROZEN

    market: str
    asset_id: str
    timestamp_ms: TimestampMs | None
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    raw: str
    epoch: str | None = None
    """NEX epoch (F11); ``None`` on old-engine frames and unsequenced subscribe replies."""
    seq: ExchangeSeq | None = None
    """NEX per-market ``seq`` (F11); ``None`` when the book is unsequenced."""


class PriceChangeEntry(BaseModel):
    model_config = _FROZEN

    asset_id: str
    price: FrameDecimal
    size: FrameDecimal
    side: Side
    best_bid: FrameDecimal | None
    best_ask: FrameDecimal | None
    epoch: str | None = None
    """NEX epoch (F11); ``None`` on old-engine frames."""
    seq: ExchangeSeq | None = None
    """NEX per-market ``seq`` (F11), shared by a change and its mirror; ``None`` if absent."""


class PriceChangeMsg(BaseModel):
    model_config = _FROZEN

    market: str
    timestamp_ms: TimestampMs | None
    entries: tuple[PriceChangeEntry, ...]
    raw: str


class LastTradeMsg(BaseModel):
    model_config = _FROZEN

    market: str
    asset_id: str
    price: FrameDecimal
    size: FrameDecimal
    side: Side | None
    fee_rate_bps: str | None
    """Kept as the exchange's text."""
    timestamp_ms: TimestampMs | None
    transaction_hash: str | None
    raw: str


class TickSizeMsg(BaseModel):
    model_config = _FROZEN

    market: str
    asset_id: str
    old_tick_size: FrameDecimal
    new_tick_size: FrameDecimal
    timestamp_ms: TimestampMs | None
    raw: str


class BestBidAskMsg(BaseModel):
    """Dropped with a counter (MD5)."""

    model_config = _FROZEN

    market: str
    asset_id: str
    best_bid: FrameDecimal | None
    best_ask: FrameDecimal | None
    timestamp_ms: TimestampMs | None
    raw: str


class NewMarketMsg(BaseModel):
    """Dropped with a counter (MD5)."""

    model_config = _FROZEN

    market: str
    assets_ids: tuple[str, ...]
    raw: str


class MarketResolvedMsg(BaseModel):
    """Dropped with a counter (MD5)."""

    model_config = _FROZEN

    market: str
    assets_ids: tuple[str, ...]
    winning_asset_id: str | None
    raw: str


class Pong(BaseModel):
    """The server's ``PONG`` reply to a ``PING``."""

    model_config = _FROZEN


class UnknownMsg(BaseModel):
    """A well-formed message with an ``event_type`` the parser does not know."""

    model_config = _FROZEN

    event_type: str
    raw: str


class Malformed(BaseModel):
    """Text that could not be parsed into a known message; ``asset_ids`` is best effort."""

    model_config = _FROZEN

    error: str
    raw: str
    event_type: str | None
    asset_ids: tuple[str, ...]


Msg: TypeAlias = (
    BookMsg
    | PriceChangeMsg
    | LastTradeMsg
    | TickSizeMsg
    | BestBidAskMsg
    | NewMarketMsg
    | MarketResolvedMsg
    | Pong
    | UnknownMsg
    | Malformed
)
"""Every value the frame parser can produce."""


# --- parser (S4) -------------------------------------------------------------

_JSON_WS = " \t\n\r"
_DECODER = json.JSONDecoder()
_DECIMAL_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
"""ASCII digits only (``re.ASCII``): Arabic-Indic or full-width digits do not match."""

_SIDES = frozenset(side.value for side in Side)

_Obj: TypeAlias = dict[str, object]


class _FieldError(ValueError):
    """A required field is missing or has the wrong type or form."""


def parse_frame(text: str) -> tuple[Msg, ...]:
    """Parse one WS text frame into messages. Pure; never raises on bad input.

    ``"PONG"`` gives ``(Pong(),)``. A JSON object gives one message with ``raw == text``
    (CF3). A top-level JSON array gives one message per element, in order, each with the
    element's exact substring of ``text`` as ``raw`` (MD10). Anything that cannot be read
    gives ``Malformed``. Values are not range-checked here (S5 does that).

    A syntactically broken array (bad separators, data after the closing ``]``, or no
    closing ``]`` at all) gives a single ``Malformed`` for the whole frame with no
    ``event_type`` and no asset ids, even if some elements were readable. S10 cannot tell
    which tokens it was for, so it recovers through ``snapshot_timeout``. A well-formed
    array with one bad element gives ``Malformed`` for that element only.
    """
    if text == "PONG":
        return (Pong(),)
    try:
        if text.lstrip(_JSON_WS).startswith("["):
            return tuple(_parse_message(value, raw) for value, raw in _split_array(text))
        return (_parse_message(json.loads(text), text),)
    except (ValueError, ArithmeticError, RecursionError) as exc:  # JSONDecodeError: ValueError
        return (_malformed(f"invalid JSON frame: {exc}", text, None, ()),)


# --- backpressure scan (book-storage M6, BS9) -------------------------------


class FrameScan(NamedTuple):
    """What a dropped frame carried, as far as the session core needs to know (BS9)."""

    assets: frozenset[str] | None
    """Asset ids of its ``book`` and ``price_change`` messages; ``None`` when any part of the
    frame cannot be classified (the core then resyncs every token)."""
    trades: int
    """Its ``last_trade_price`` messages (lost for good)."""


_UNCLASSIFIABLE = FrameScan(None, 0)


def frame_book_assets(text: str) -> FrameScan:
    """Scan one WS text frame for the tokens whose book data it carried. Pure; never raises.

    Cheaper than ``parse_frame``: one ``json.loads`` and no field validation. ``"PONG"`` and
    messages of other types give no assets. Text that is not JSON, a message that is not an
    object or has no string ``event_type``, and a ``book``/``price_change`` message whose asset
    ids cannot be read make ``assets`` ``None``.
    """
    if text == "PONG":
        return FrameScan(frozenset(), 0)
    try:
        value: object = json.loads(text)
    except (ValueError, RecursionError):  # JSONDecodeError is a ValueError
        return _UNCLASSIFIABLE
    items = cast(list[object], value) if isinstance(value, list) else [value]
    assets: set[str] = set()
    trades = 0
    known = True
    for item in items:
        event_type = cast(_Obj, item).get("event_type") if isinstance(item, dict) else None
        if not isinstance(event_type, str):
            known = False
        elif event_type == "book":
            asset_id = cast(_Obj, item).get("asset_id")
            if isinstance(asset_id, str):
                assets.add(asset_id)
            else:
                known = False
        elif event_type == "price_change":
            known = _scan_price_changes(cast(_Obj, item), assets) and known
        elif event_type == "last_trade_price":
            trades += 1
    return FrameScan(frozenset(assets) if known else None, trades)


def _scan_price_changes(obj: _Obj, out: set[str]) -> bool:
    """Add each entry's ``asset_id`` to ``out``; ``False`` if any cannot be read."""
    entries = obj.get("price_changes")
    if not isinstance(entries, list):
        return False
    ok = True
    for entry in cast(list[object], entries):
        asset_id = cast(_Obj, entry).get("asset_id") if isinstance(entry, dict) else None
        if isinstance(asset_id, str):
            out.add(asset_id)
        else:
            ok = False
    return ok


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in _JSON_WS:
        pos += 1
    return pos


def _split_array(text: str) -> list[tuple[object, str]]:
    """Decode a top-level JSON array into ``(value, verbatim element text)`` pairs."""
    out: list[tuple[object, str]] = []
    pos = _skip_ws(text, _skip_ws(text, 0) + 1)  # past "[" and any whitespace
    if text.startswith("]", pos):
        return _after_array(text, pos, out)
    while True:
        value, end = _DECODER.raw_decode(text, pos)
        out.append((cast(object, value), text[pos:end]))
        pos = _skip_ws(text, end)
        if text.startswith("]", pos):
            return _after_array(text, pos, out)
        if not text.startswith(",", pos):
            raise _FieldError(f"expected ',' or ']' at offset {pos}")
        pos = _skip_ws(text, pos + 1)


def _after_array(text: str, close: int, out: list[tuple[object, str]]) -> list[tuple[object, str]]:
    if _skip_ws(text, close + 1) != len(text):
        raise _FieldError(f"unexpected data after the array at offset {close + 1}")
    return out


def _malformed(
    error: str, raw: str, event_type: str | None, asset_ids: tuple[str, ...]
) -> Malformed:
    return Malformed(error=error, raw=raw, event_type=event_type, asset_ids=asset_ids)


def _parse_message(value: object, raw: str) -> Msg:
    if not isinstance(value, dict):
        return _malformed("message is not a JSON object", raw, None, ())
    obj = cast(_Obj, value)
    event_type = obj.get("event_type")
    if not isinstance(event_type, str):
        return _malformed("missing or non-string event_type", raw, None, _asset_ids(obj))
    builder = _BUILDERS.get(event_type)
    if builder is None:
        return UnknownMsg(event_type=event_type, raw=raw)
    try:
        return builder(obj, raw)
    except (ValueError, ArithmeticError) as exc:  # _FieldError, ValidationError, decimal errors
        return _malformed(str(exc), raw, event_type, _asset_ids(obj))


def _asset_ids(obj: _Obj) -> tuple[str, ...]:
    """Best-effort asset ids of a message that failed to parse, de-duplicated in order."""
    found: list[str] = []
    asset_id = obj.get("asset_id")
    if isinstance(asset_id, str):
        found.append(asset_id)
    for key, sub_key in (("assets_ids", None), ("price_changes", "asset_id")):
        items = obj.get(key)
        if not isinstance(items, list):
            continue
        for item in cast(list[object], items):
            if sub_key is not None and isinstance(item, dict):
                item = cast(_Obj, item).get(sub_key)
            if isinstance(item, str):
                found.append(item)
    return tuple(dict.fromkeys(found))


# --- field readers -----------------------------------------------------------


def _str(obj: _Obj, key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str):
        raise _FieldError(f"{key!r} must be a string")
    return value


def _opt_str(obj: _Obj, key: str) -> str | None:
    value = obj.get(key)
    if value is None or isinstance(value, str):
        return value
    raise _FieldError(f"{key!r} must be a string or null")


def _decimal(value: object, key: str) -> Decimal:
    """A finite decimal from an ASCII JSON string only; JSON numbers are rejected (O9).

    Exponents beyond ``decimal``'s limits (``"1E+1000000000000000000"``) raise
    ``InvalidOperation`` in ``Decimal()``; they are reported as a field error.
    """
    if not isinstance(value, str) or _DECIMAL_TEXT.fullmatch(value) is None:
        raise _FieldError(f"{key!r} must be a decimal string")
    try:
        result = Decimal(value)
    except ArithmeticError as exc:  # decimal.InvalidOperation is an ArithmeticError
        raise _FieldError(f"{key!r} is out of the decimal range") from exc
    if not result.is_finite():
        raise _FieldError(f"{key!r} must be finite")
    return result


def _req_decimal(obj: _Obj, key: str) -> Decimal:
    return _decimal(obj.get(key), key)


def _opt_decimal(obj: _Obj, key: str) -> Decimal | None:
    """Missing, null or ``""`` gives ``None`` (criterion 8)."""
    value = obj.get(key)
    if value is None or value == "":
        return None
    return _decimal(value, key)


def _timestamp_ms(obj: _Obj) -> int | None:
    value = obj.get("timestamp")
    if value is None:
        return None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise _FieldError("'timestamp' must be a string of epoch milliseconds")


def _opt_seq(obj: _Obj) -> int | None:
    """A JSON integer or missing/null. Strings, floats and booleans are rejected."""
    value = obj.get("seq")
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise _FieldError("'seq' must be an integer or null")


def _side(value: object) -> Side:
    if isinstance(value, str) and value in _SIDES:
        return Side(value)
    raise _FieldError("'side' must be 'BUY' or 'SELL'")


def _opt_side(obj: _Obj, key: str) -> Side | None:
    value = obj.get(key)
    return None if value is None or value == "" else _side(value)


def _list(obj: _Obj, key: str) -> list[object]:
    value = obj.get(key)
    if not isinstance(value, list):
        raise _FieldError(f"{key!r} must be a list")
    return cast(list[object], value)


def _object(value: object, key: str) -> _Obj:
    if not isinstance(value, dict):
        raise _FieldError(f"each item of {key!r} must be an object")
    return cast(_Obj, value)


def _str_tuple(obj: _Obj, key: str) -> tuple[str, ...]:
    items = _list(obj, key)
    if not all(isinstance(item, str) for item in items):
        raise _FieldError(f"{key!r} must be a list of strings")
    return tuple(cast(list[str], items))


def _levels(obj: _Obj, key: str) -> tuple[Level, ...]:
    levels: list[Level] = []
    for item in _list(obj, key):
        level = _object(item, key)
        levels.append((_req_decimal(level, "price"), _req_decimal(level, "size")))
    return tuple(levels)


# --- message builders --------------------------------------------------------


def _book(obj: _Obj, raw: str) -> BookMsg:
    return BookMsg(
        market=_str(obj, "market"),
        asset_id=_str(obj, "asset_id"),
        timestamp_ms=_timestamp_ms(obj),
        bids=_levels(obj, "bids"),
        asks=_levels(obj, "asks"),
        raw=raw,
        epoch=_opt_str(obj, "epoch"),
        seq=_opt_seq(obj),
    )


def _price_change_entry(item: object) -> PriceChangeEntry:
    entry = _object(item, "price_changes")
    return PriceChangeEntry(
        asset_id=_str(entry, "asset_id"),
        price=_req_decimal(entry, "price"),
        size=_req_decimal(entry, "size"),
        side=_side(entry.get("side")),
        best_bid=_opt_decimal(entry, "best_bid"),
        best_ask=_opt_decimal(entry, "best_ask"),
        epoch=_opt_str(entry, "epoch"),
        seq=_opt_seq(entry),
    )


def _price_change(obj: _Obj, raw: str) -> PriceChangeMsg:
    return PriceChangeMsg(
        market=_str(obj, "market"),
        timestamp_ms=_timestamp_ms(obj),
        entries=tuple(_price_change_entry(item) for item in _list(obj, "price_changes")),
        raw=raw,
    )


def _last_trade(obj: _Obj, raw: str) -> LastTradeMsg:
    return LastTradeMsg(
        market=_str(obj, "market"),
        asset_id=_str(obj, "asset_id"),
        price=_req_decimal(obj, "price"),
        size=_req_decimal(obj, "size"),
        side=_opt_side(obj, "side"),
        fee_rate_bps=_opt_str(obj, "fee_rate_bps"),
        timestamp_ms=_timestamp_ms(obj),
        transaction_hash=_opt_str(obj, "transaction_hash"),
        raw=raw,
    )


def _tick_size(obj: _Obj, raw: str) -> TickSizeMsg:
    return TickSizeMsg(
        market=_str(obj, "market"),
        asset_id=_str(obj, "asset_id"),
        old_tick_size=_req_decimal(obj, "old_tick_size"),
        new_tick_size=_req_decimal(obj, "new_tick_size"),
        timestamp_ms=_timestamp_ms(obj),
        raw=raw,
    )


def _best_bid_ask(obj: _Obj, raw: str) -> BestBidAskMsg:
    """Sentinel values (``best_bid "0"``, ``best_ask "1"``) are kept literally (W-SENTINEL)."""
    return BestBidAskMsg(
        market=_str(obj, "market"),
        asset_id=_str(obj, "asset_id"),
        best_bid=_opt_decimal(obj, "best_bid"),
        best_ask=_opt_decimal(obj, "best_ask"),
        timestamp_ms=_timestamp_ms(obj),
        raw=raw,
    )


def _new_market(obj: _Obj, raw: str) -> NewMarketMsg:
    return NewMarketMsg(
        market=_str(obj, "market"), assets_ids=_str_tuple(obj, "assets_ids"), raw=raw
    )


def _market_resolved(obj: _Obj, raw: str) -> MarketResolvedMsg:
    return MarketResolvedMsg(
        market=_str(obj, "market"),
        assets_ids=_str_tuple(obj, "assets_ids"),
        winning_asset_id=_opt_str(obj, "winning_asset_id"),
        raw=raw,
    )


_BUILDERS: dict[str, Callable[[_Obj, str], Msg]] = {
    "book": _book,
    "price_change": _price_change,
    "last_trade_price": _last_trade,
    "tick_size_change": _tick_size,
    "best_bid_ask": _best_bid_ask,
    "new_market": _new_market,
    "market_resolved": _market_resolved,
}
