"""Session core: one connection's tokens, books, sequence cursors and gaps (no I/O).

Plans: docs/plans/phase1-marketdata.md step S10 (MD8, MD12, CF2, FS1 to FS5) and
docs/plans/phase1-book-storage.md step M5 (BS6 to BS9, BS15, BS18 to BS21, OQ15; 2.5, CF21).

Every method returns ``Actions``: frames to send and events to publish, in order. The runner
(S11) carries them out. Pure apart from the injected clock and ``SeqCounter``.

- ``on_frame(msgs, *, received_at)`` maps each message with ``map_inputs``. Every event built
  from a frame has ``ts = received_at`` (BS6); ``FeedStatus`` events use the clock.
- **Books.** A book replaces the token's full book (size-0 levels dropped), ends its awaiting
  state, and sets its cursor to the book's ``(epoch, seq)``, or unsets it for an unsequenced
  book (F11). Except (OQ15, OQ16): an unsequenced book for a token that is not awaiting and
  holds a cursor is a late cached subscribe reply. If it equals the full book it changes nothing
  and counts ``stale_unsequenced_book``; if it differs, the token is resynced (``SEQ_GAP``,
  detail ``"stale_book_differs"``) and the book is not applied. A sequenced book at the token's
  cursor that differs from the full book counts ``book_mismatch_at_seq`` and is applied (OQ17;
  not while awaiting). A book-recorded token publishes a ``BandSnapshot`` of
  ``restrict(book)`` when it was awaiting, when that band differs from its current band (after
  deltas), or when its last recorded snapshot is at least ``snapshot_record_interval`` old;
  otherwise ``snapshot_unchanged`` is counted (BS7).
- **Sequence gate (BS18, BS19).** Per token, each entry is checked against the cursor in frame
  order. An entry is sequenced iff it has a ``seq >= 0`` and a non-empty ``epoch``; anything
  else is unsequenced, so band payloads (both or neither) always validate. With no cursor an
  entry is applied (a sequenced one sets the cursor; an unsequenced one counts
  ``unsequenced_entry``). With a cursor ``(E, S)``: ``(E, S + 1)`` is applied, ``(E, <= S)`` is
  a ``duplicate_entry``, and an unsequenced entry, another epoch or a higher ``seq`` resyncs the
  token with ``SEQ_GAP`` (detail ``"unsequenced"``, ``"epoch"`` or ``"gap"``) and drops its
  remaining entries. The ``BandDelta`` for the entries applied before a gap is published first,
  then one ``RESYNC_REQUESTED`` per detail, after the message's other events.
- **Changes.** Entries of an awaiting token are dropped (``awaiting_delta``, BS8). Applied
  entries go through ``band_step`` (P1 to P3); a book-recorded token publishes one ``BandDelta``
  if any change is in band (P4), with the next ``local_seq`` and the last applied entry's
  ``(epoch, seq)``, ``best_bid`` and ``best_ask``. Collapsed changes outside the band count
  ``out_of_band``. A token whose ``records_book`` is false keeps its full book and cursor the
  same way and publishes no band events (``book_not_recorded`` per book or change input, BS15).
- **Mirror check (BS21).** Each ``price_change`` message's mapped entries are checked before the
  sequence gate. The two tokens' entries are paired by ``seq`` when all are sequenced (a NEX pair
  shares one ``seq``), else by position. A pair is ``ok`` when the second entry is the first with
  ``1 - p``, the same size, the opposite side and the best prices mirrored (``b' = 1 - a``,
  ``a' = 1 - b``; sentinels mirror arithmetically); otherwise, or when an entry has no partner,
  it is a ``violation``. A ``seq`` already counted for the market (same epoch) is not counted
  again. Counted in ``stats.mirror`` by the class of ``neg_risk_of``.
- **Ticks.** ``on_tick`` resyncs tokens that waited ``snapshot_timeout`` for a snapshot (up to
  ``max_snapshot_retries``; the exhaustion ERROR is logged once per token per connection). The
  wait is measured in stream time (M6 review): ``on_tick(stream_time=...)``, which the runner
  sets to the ``received_at`` of the last processed frame (any frame, ``PONG`` included) while
  frames are queued, so no retry fires while the reply may still be queued; ``None`` (the
  stream is caught up) uses the clock. The
  full book is never checked against the exchange's best prices (the drift backstop was
  deleted, BS20); the sequence gate replaces it.
- **Overflow (BS9, OQ18).** ``on_overflow(tokens)`` resyncs every named token, awaiting ones
  included: an awaiting token's queued reply may be older than a dropped change. ``None``
  re-requests every token.
- **Books from before the request (M6 B1).** A book received strictly before its awaiting
  token's resync request (``awaiting_since``, the resync status's ``ts``) is not the reply: it
  is discarded first (``pre_request_book``), the token stays awaiting and nothing is published.
- A resync status raised by a frame (``SEQ_GAP``, ``PARSE_ERROR``) has ``ts`` strictly after
  that frame's ``received_at`` (``max(clock.now(), received_at + 1 us)``), so a CF21 replay
  merged by ``ts`` orders it after the frame's band events.
- Parse errors resync their tokens at once. Each token counts consecutive parse errors until a
  clean snapshot; a ``price_change`` error on an awaiting token is ignored. Past
  ``max_snapshot_retries`` the core returns ``Actions(fatal=...)`` from then on (MD12).
- While disconnected every token counts as awaiting and frames are ignored; ``on_connected``
  starts every token afresh (new book, cursor, retry and parse-error counts). A resync
  unsets the token's cursor. ``local_seq`` is never reset (CF2).
- ``stats.resyncs_by_reason`` counts once per ``RESYNC_REQUESTED`` event, not per token;
  ``stats.frames_by_type`` counts every parsed message by its exchange ``event_type`` (S11 c19).
- A ``FeedStatus`` whose token set would be empty is never published (criterion 20).
- **Token flags (book-storage M7, OQ14).** Each token's ``records_book`` and market
  ``neg_risk`` are read from the ``records_book``/``neg_risk_of`` callables when it joins the
  core, and replaced only by ``set_token_flags``. A ``records_book`` flip (either way) resyncs
  that token with ``RECORDS_BOOK_CHANGED``, so the recorded band restarts from a fresh snapshot;
  a ``neg_risk``-only change just moves later mirror counts to the new class.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from itertools import zip_longest
from typing import Final
from uuid import UUID

from polymake.contracts.clock import Clock
from polymake.events import (
    Component,
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
)
from polymake.events.base import EventBase
from polymake.events.book import (
    BandDelta,
    BandDeltaPayload,
    BandSnapshot,
    BandSnapshotPayload,
    SideLevel,
)
from polymake.events.primitives import to_micros
from polymake.marketdata.book import TokenBook, band_step, diff_levels, restrict
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.frames import (
    BestBidAskMsg,
    BookMsg,
    LastTradeMsg,
    Malformed,
    MarketResolvedMsg,
    Msg,
    NewMarketMsg,
    Pong,
    PriceChangeMsg,
    TickSizeMsg,
    UnknownMsg,
)
from polymake.marketdata.mapping import (
    BookInput,
    ChangeEntry,
    ChangeInput,
    Input,
    InputResult,
    SeqCounter,
    map_inputs,
)
from polymake.marketdata.protocol import opening_frames, subscribe_frames, unsubscribe_frames
from polymake.marketdata.stats import MarketDataStats, MirrorOutcome

__all__ = [
    "DROP_AWAITING_DELTA",
    "DROP_BOOK_NOT_RECORDED",
    "DROP_DUPLICATE_ENTRY",
    "DROP_OUT_OF_BAND",
    "DROP_SNAPSHOT_UNCHANGED",
    "DROP_STALE_UNSEQUENCED_BOOK",
    "DROP_UNSEQUENCED_ENTRY",
    "Actions",
    "SessionCore",
    "TokenFlags",
]

_log = logging.getLogger(__name__)

DROP_OUT_OF_BAND: Final = "out_of_band"
"""A collapsed change of a book-recorded token outside band(F') (P2), per (side, price)."""
DROP_AWAITING_DELTA: Final = "awaiting_delta"
"""An entry of a token awaiting its book (BS8), or after its sequence gap in the frame."""
DROP_PRE_REQUEST_BOOK: Final = "pre_request_book"
"""A book received before its awaiting token's resync request: not the reply (M6 B1)."""
DROP_SNAPSHOT_UNCHANGED: Final = "snapshot_unchanged"
"""A book of a book-recorded token not recorded by the snapshot rule (BS7)."""
DROP_BOOK_NOT_RECORDED: Final = "book_not_recorded"
"""A book or a change input applied for a token whose ``records_book`` is false (BS15)."""
DROP_DUPLICATE_ENTRY: Final = "duplicate_entry"
"""An entry at or below the cursor in the cursor's epoch (BS18)."""
DROP_UNSEQUENCED_ENTRY: Final = "unsequenced_entry"
"""An unsequenced entry applied while the token has no cursor (BS19); counted, not dropped."""
DROP_STALE_UNSEQUENCED_BOOK: Final = "stale_unsequenced_book"
"""An unsequenced book equal to the full book of a token that is not awaiting and holds a
cursor (OQ15): ignored. A differing one resyncs the token instead (OQ16)."""

_BOOK_EVENT_TYPES = frozenset({"book", "price_change"})
"""``Malformed`` messages of these types resync their asset ids (S10 parse errors)."""

_MSG_TYPES: dict[type, str] = {
    BookMsg: "book",
    PriceChangeMsg: "price_change",
    LastTradeMsg: "last_trade_price",
    TickSizeMsg: "tick_size_change",
    BestBidAskMsg: "best_bid_ask",
    NewMarketMsg: "new_market",
    MarketResolvedMsg: "market_resolved",
    Pong: "pong",
}
"""The exchange ``event_type`` of each parsed message class (``frames_by_type`` keys)."""

_ONE = Decimal(1)
_TICK: Final = timedelta(microseconds=1)

Cursor = tuple[str, int]
"""An exchange ``(epoch, seq)``; a token without one has the reset cursor ``("", 0)``."""


@dataclass(frozen=True, slots=True)
class Actions:
    send: tuple[str, ...] = ()
    publish: tuple[EventBase, ...] = ()
    fatal: str | None = None
    """Set when parse errors persist (MD12); the service then stops market data."""


@dataclass(frozen=True, slots=True, kw_only=True)
class TokenFlags:
    """Per-token settings from the desired set (M7): whether its band book is recorded (BS15)
    and its market's ``neg_risk`` (the mirror class, BS21)."""

    records_book: bool
    neg_risk: bool | None


@dataclass(slots=True)
class _Token:
    book: TokenBook
    awaiting_since: datetime | None = None
    """``None`` once a snapshot arrived on the current connection."""
    retries: int = 0
    """Snapshot-timeout resyncs since the last snapshot; ``max + 1`` means exhausted."""
    parse_errors: int = 0
    """Consecutive parse errors since the last clean snapshot (MD12)."""
    cursor: Cursor | None = None
    """The exchange cursor (BS18); ``None`` is the reset cursor ``("", 0)``."""
    recorded_at: datetime | None = None
    """Receive time of the token's last recorded ``BandSnapshot`` on this connection (BS7)."""


class _Gate(Enum):
    APPLY = "apply"
    DUPLICATE = "duplicate"
    GAP = "gap"
    EPOCH = "epoch"
    UNSEQUENCED = "unsequenced"
    STALE_BOOK_DIFFERS = "stale_book_differs"
    """Not an entry outcome: an unsequenced book differing from a sequenced token's (OQ16)."""


def _bump(counts: dict[str, int], key: str, n: int = 1) -> None:
    counts[key] = counts.get(key, 0) + n


def _record_all(_token_id: str) -> bool:
    return True


def _neg_risk_unknown(_token_id: str) -> bool | None:
    return None


def _msg_type(msg: Msg) -> str:
    """The ``frames_by_type`` key: the exchange ``event_type``, ``pong`` or ``malformed``."""
    if isinstance(msg, UnknownMsg | Malformed):
        return msg.event_type or "malformed"
    return _MSG_TYPES[type(msg)]


def _parse_errors(msg: Msg, result: InputResult) -> tuple[str, set[str]]:
    """The message's event type and the asset ids it had parse errors for."""
    if isinstance(msg, Malformed):
        kind = msg.event_type or ""
        return kind, set(msg.asset_ids) if kind in _BOOK_EVENT_TYPES else set()
    return ("book" if isinstance(msg, BookMsg) else "price_change"), set(result.resync_tokens)


def _sequence(epoch: str | None, seq: int | None) -> Cursor | None:
    """``(epoch, seq)`` if sequenced, else ``None`` (BS19): both present, valid for a payload."""
    if epoch is None or not epoch or seq is None or seq < 0:
        return None
    return epoch, seq


def _gate(state: _Token, entry: ChangeEntry) -> _Gate:
    """BS18/BS19 for one entry; advances or sets the cursor of an applied sequenced entry."""
    seq = _sequence(entry.epoch, entry.seq)
    cursor = state.cursor
    if cursor is None:
        if seq is not None:
            state.cursor = seq
        return _Gate.APPLY
    if seq is None:
        return _Gate.UNSEQUENCED
    if seq[0] != cursor[0]:
        return _Gate.EPOCH
    if seq[1] == cursor[1] + 1:
        state.cursor = seq
        return _Gate.APPLY
    if seq[1] <= cursor[1]:
        return _Gate.DUPLICATE
    return _Gate.GAP


def _flip(value: Decimal | None) -> Decimal | None:
    return None if value is None else _ONE - value


def _mirrors(a: ChangeEntry, b: ChangeEntry) -> bool:
    """CF22 per entry: ``b`` is ``a`` seen from the other outcome (BS21)."""
    return (
        a.side is not b.side
        and a.price + b.price == _ONE
        and a.size == b.size
        and b.best_bid == _flip(a.best_ask)
        and b.best_ask == _flip(a.best_bid)
    )


_Pair = tuple[ChangeEntry | None, ChangeEntry | None]


def _mirror_pairs(first: Sequence[ChangeEntry], second: Sequence[ChangeEntry]) -> list[_Pair]:
    """Pairs by ``seq`` if every entry is sequenced with unique seqs per token, else by
    position; ``None`` marks a missing partner."""
    keys_a = [_sequence(e.epoch, e.seq) for e in first]
    keys_b = [_sequence(e.epoch, e.seq) for e in second]
    by_a = {k: e for k, e in zip(keys_a, first, strict=True) if k is not None}
    by_b = {k: e for k, e in zip(keys_b, second, strict=True) if k is not None}
    if len(by_a) == len(first) and len(by_b) == len(second):
        order = list(dict.fromkeys([*by_a, *by_b]))
        return [(by_a.get(k), by_b.get(k)) for k in sorted(order, key=lambda k: k[1])]
    return list(zip_longest(first, second))


def _mirror_class(neg_risk: bool | None) -> str:
    if neg_risk is None:
        return "unknown"
    return "neg_risk" if neg_risk else "binary"


class SessionCore:
    """One shard connection's state machine. See the module docstring."""

    def __init__(
        self,
        shard_id: int,
        run_id: UUID,
        cfg: MarketDataConfig,
        seq: SeqCounter,
        clock: Clock,
        *,
        tokens: Iterable[str],
        stats: MarketDataStats,
        records_book: Callable[[str], bool] = _record_all,
        neg_risk_of: Callable[[str], bool | None] = _neg_risk_unknown,
    ) -> None:
        """``records_book`` says whether a token's band book is published (BS15; default:
        every token). ``neg_risk_of`` gives a token's market ``neg_risk`` for the mirror
        counters (default: unknown). Both are read when a token joins the core (here and in
        ``add_tokens``); ``set_token_flags`` replaces them later."""
        self.shard_id = shard_id
        self._run_id = run_id
        self._cfg = cfg
        self._seq = seq
        self._clock = clock
        self._stats = stats
        self._records_book = records_book
        self._neg_risk_of = neg_risk_of
        self._conn_id: str | None = None
        self._opened = False
        """Whether the opening frame was sent on the current connection (criterion 25)."""
        self._fatal: str | None = None
        self._mirror_seen: dict[str, Cursor] = {}
        """The last mirror-counted ``(epoch, seq)`` per market (BS21 de-duplication)."""
        self._tokens: dict[str, _Token] = {t: self._fresh() for t in tokens}
        self._flags: dict[str, TokenFlags] = {t: self._initial_flags(t) for t in self._tokens}
        """Each token's current flags; changed only by ``add_tokens`` and ``set_token_flags``."""

    def is_awaiting(self, token_id: str) -> bool:
        if self._conn_id is None:
            return True
        return self._tokens[token_id].awaiting_since is not None

    # --- connection lifecycle ---------------------------------------------------------------

    def on_connected(self, conn_id: str) -> Actions:
        now = self._clock.now()
        self._conn_id = conn_id
        for token in self._tokens:
            self._tokens[token] = self._fresh(awaiting_since=now)
        tokens = self._own_sorted(self._tokens)
        self._opened = bool(tokens)
        return Actions(
            send=opening_frames(tokens, self._cfg),
            publish=self._status(FeedStatusKind.CONNECTED, tokens, now),
        )

    def on_disconnected(self, reason: FeedReason, detail: str | None) -> Actions:
        if self._conn_id is None:
            return Actions()
        tokens = self._own_sorted(self._tokens)
        status = self._status(
            FeedStatusKind.DISCONNECTED, tokens, self._clock.now(), reason, detail
        )
        self._conn_id = None
        return Actions(publish=status)

    def on_stop(self) -> Actions:
        return self.on_disconnected(FeedReason.SHUTDOWN, None)

    def on_overflow(self, tokens: frozenset[str] | None) -> Actions:
        """Resync after inbound backpressure.

        - ``tokens`` given (BS9, OQ18): every named token of this core, awaiting ones included
          (an awaiting token's queued reply may be older than a dropped change; B1 discards it).
        - ``None`` (a dropped frame could not be classified): every token of this core.
        """
        targets = self._own_sorted(self._tokens if tokens is None else tokens)
        return self._resync(targets, FeedReason.BACKPRESSURE, self._clock.now())

    # --- token set --------------------------------------------------------------------------

    def add_tokens(self, tokens: Iterable[str]) -> Actions:
        new = sorted(set(tokens) - self._tokens.keys())
        self._flags.update((t, self._initial_flags(t)) for t in new)
        if self._conn_id is None:
            self._tokens.update((t, self._fresh()) for t in new)
            return Actions()
        now = self._clock.now()
        self._tokens.update((t, self._fresh(awaiting_since=now)) for t in new)
        frames = subscribe_frames if self._opened else opening_frames
        self._opened = self._opened or bool(new)
        return Actions(
            send=frames(new, self._cfg),
            publish=self._status(FeedStatusKind.SUBSCRIBED, new, now),
        )

    def remove_tokens(self, tokens: Iterable[str], reason: FeedReason) -> Actions:
        gone = self._own_sorted(set(tokens))
        for token in gone:
            del self._tokens[token]
            del self._flags[token]
        if self._conn_id is None:
            return Actions()
        return Actions(
            send=unsubscribe_frames(gone, self._cfg),
            publish=self._status(FeedStatusKind.UNSUBSCRIBED, gone, self._clock.now(), reason),
        )

    def set_token_flags(self, flags: Mapping[str, TokenFlags]) -> Actions:
        """Replace the flags of this core's tokens named in ``flags`` (M7 criterion 2a).

        Every token whose ``records_book`` flips (either way) is resynced in one
        ``RESYNC_REQUESTED(RECORDS_BOOK_CHANGED)`` with its unsubscribe and subscribe (OQ14); a
        ``neg_risk``-only change is applied silently. Tokens not on this core are ignored.
        """
        flipped: list[str] = []
        for token in self._own_sorted(flags):
            new = flags[token]
            if new.records_book != self._flags[token].records_book:
                flipped.append(token)
            self._flags[token] = new
        return self._resync(flipped, FeedReason.RECORDS_BOOK_CHANGED, self._clock.now())

    # --- frames -----------------------------------------------------------------------------

    def on_frame(self, msgs: Sequence[Msg], *, received_at: datetime) -> Actions:
        """Map and apply one frame's messages; events built from them carry ``received_at``."""
        for msg in msgs:
            _bump(self._stats.frames_by_type, _msg_type(msg))
        if self._conn_id is None:
            return Actions()
        if self._fatal is not None:
            return Actions(fatal=self._fatal)
        send: list[str] = []
        publish: list[EventBase] = []
        for msg in msgs:
            result = map_inputs(msg, subscribed=self._tokens, received_at=received_at)
            for reason, n in result.dropped.items():
                _bump(self._stats.dropped_by_reason, reason, n)
            kind, bad = _parse_errors(msg, result)
            if isinstance(msg, PriceChangeMsg):
                self._check_mirror(result.inputs)
            gaps: dict[_Gate, list[str]] = {}
            for item in result.inputs:
                publish.extend(self._apply(item, bad, received_at, gaps))
            publish.extend(result.events)
            for gate, gap_tokens in gaps.items():
                actions = self._resync(
                    self._own_sorted(gap_tokens),
                    FeedReason.SEQ_GAP,
                    self._after(received_at),
                    gate.value,
                )
                send.extend(actions.send)
                publish.extend(actions.publish)
            tokens, self._fatal = self._count_parse_errors(kind, bad)
            if self._fatal is not None:
                return Actions(send=tuple(send), publish=tuple(publish), fatal=self._fatal)
            actions = self._resync(tokens, FeedReason.PARSE_ERROR, self._after(received_at))
            send.extend(actions.send)
            publish.extend(actions.publish)
        return Actions(send=tuple(send), publish=tuple(publish))

    def _apply(
        self,
        item: Input,
        bad: Collection[str],
        received_at: datetime,
        gaps: dict[_Gate, list[str]],
    ) -> tuple[EventBase, ...]:
        if isinstance(item, BookInput):
            return self._apply_book(item, bad, received_at, gaps)
        return self._apply_changes(item, received_at, gaps)

    def _apply_book(
        self,
        book: BookInput,
        bad: Collection[str],
        received_at: datetime,
        gaps: dict[_Gate, list[str]],
    ) -> tuple[EventBase, ...]:
        """Replace the full book, set the cursor, and record it by BS7 (P5).

        A book received before an awaiting token's resync request is discarded first (B1).
        A token that is not awaiting and holds a cursor gets two checks against its full book:
        an unsequenced book (a late cached subscribe reply) is ignored and counted if equal
        (OQ15) or resyncs the token if it differs (OQ16); a sequenced book at the cursor that
        differs counts ``book_mismatch_at_seq`` and is still applied (OQ17).
        """
        token = book.token_id
        state = self._tokens[token]
        if state.awaiting_since is not None and received_at < state.awaiting_since:
            _bump(self._stats.dropped_by_reason, DROP_PRE_REQUEST_BOOK)  # not the reply (B1)
            return ()
        seq = _sequence(book.epoch, book.seq)
        awaiting = state.awaiting_since is not None
        diff = diff_levels(state.book, book.bids, book.asks)
        differs = isinstance(diff, int) and diff > 0
        if not awaiting and state.cursor is not None:
            if seq is None:
                if differs:
                    gaps.setdefault(_Gate.STALE_BOOK_DIFFERS, []).append(token)
                else:
                    _bump(self._stats.dropped_by_reason, DROP_STALE_UNSEQUENCED_BOOK)
                return ()
            if seq == state.cursor and differs:
                self._stats.book_mismatch_at_seq += 1
        width = self._cfg.band_width
        records = self._flags[token].records_book
        before = restrict(state.book, width) if records and state.book.has_base else None
        if isinstance(diff, int):
            self._stats.snapshot_diff_levels += diff
        state.book.apply_snapshot(book.bids, book.asks)  # size-0 levels are dropped
        state.awaiting_since = None
        state.retries = 0
        if token not in bad:
            state.parse_errors = 0
        state.cursor = seq
        if not records:
            _bump(self._stats.dropped_by_reason, DROP_BOOK_NOT_RECORDED)
            return ()
        band = restrict(state.book, width)
        last = state.recorded_at
        fresh = last is not None and received_at - last < self._cfg.snapshot_record_interval
        if not awaiting and band == before and fresh:
            _bump(self._stats.dropped_by_reason, DROP_SNAPSHOT_UNCHANGED)
            return ()
        state.recorded_at = received_at
        payload = BandSnapshotPayload(
            token_id=token,
            condition_id=book.condition_id,
            run_id=self._run_id,
            local_seq=self._seq.next(token),
            exchange_timestamp_ms=book.exchange_timestamp_ms,
            exchange_epoch=None if seq is None else seq[0],
            exchange_seq=None if seq is None else seq[1],
            band_width=width,
            bids=band.bids,
            asks=band.asks,
        )
        return (BandSnapshot.create(received_at, payload),)

    def _apply_changes(
        self, changes: ChangeInput, received_at: datetime, gaps: dict[_Gate, list[str]]
    ) -> tuple[EventBase, ...]:
        """The sequence gate, then ``band_step`` and at most one ``BandDelta`` (P1 to P4)."""
        token = changes.token_id
        state = self._tokens[token]
        entries = changes.entries
        if state.awaiting_since is not None:
            _bump(self._stats.dropped_by_reason, DROP_AWAITING_DELTA, len(entries))
            return ()
        applied: list[ChangeEntry] = []
        for i, entry in enumerate(entries):
            gate = _gate(state, entry)
            if gate is _Gate.APPLY:
                if _sequence(entry.epoch, entry.seq) is None:
                    _bump(self._stats.dropped_by_reason, DROP_UNSEQUENCED_ENTRY)
                applied.append(entry)
            elif gate is _Gate.DUPLICATE:
                _bump(self._stats.dropped_by_reason, DROP_DUPLICATE_ENTRY)
            else:
                gaps.setdefault(gate, []).append(token)
                rest = len(entries) - i - 1
                if rest:
                    _bump(self._stats.dropped_by_reason, DROP_AWAITING_DELTA, rest)
                break
        if not applied:
            return ()
        return self._band_delta(state, changes, applied, received_at)

    def _band_delta(
        self,
        state: _Token,
        changes: ChangeInput,
        applied: Sequence[ChangeEntry],
        received_at: datetime,
    ) -> tuple[EventBase, ...]:
        token = changes.token_id
        levels = [SideLevel(side=e.side, price=e.price, size=e.size) for e in applied]
        last = applied[-1]
        records = self._flags[token].records_book
        if records:
            step = band_step(state.book, levels, self._cfg.band_width)
            unique = len({(lv.side, to_micros(lv.price)) for lv in levels})
            if unique > len(step.changes):
                _bump(self._stats.dropped_by_reason, DROP_OUT_OF_BAND, unique - len(step.changes))
        else:
            step = None
            state.book.apply_side_levels(levels)
            _bump(self._stats.dropped_by_reason, DROP_BOOK_NOT_RECORDED)
        if step is None or not step.changes:
            return ()
        seq = _sequence(last.epoch, last.seq)
        payload = BandDeltaPayload(
            token_id=token,
            condition_id=changes.condition_id,
            run_id=self._run_id,
            local_seq=self._seq.next(token),
            exchange_timestamp_ms=changes.exchange_timestamp_ms,
            exchange_epoch=None if seq is None else seq[0],
            exchange_seq=None if seq is None else seq[1],
            best_bid=last.best_bid,  # W-SENTINEL values are passed through unchanged
            best_ask=last.best_ask,
            changes=step.changes,
            entered=step.entered,
        )
        return (BandDelta.create(received_at, payload),)

    def _check_mirror(self, inputs: Sequence[Input]) -> None:
        """BS21 over one ``price_change`` message's mapped inputs, before the sequence gate.

        The two tokens' entries are paired by ``seq`` when every entry is sequenced (a NEX
        mirrored pair shares one ``seq``), else by position. Each pair counts ``ok`` or
        ``violation``; an entry without a partner (including every entry of a message that maps
        to one token only) counts ``violation``. A pair or entry whose ``seq`` is at or below the
        last one counted for the market in the same epoch is skipped, so repeated frames add
        nothing.
        """
        changes = [i for i in inputs if isinstance(i, ChangeInput)]
        if not changes or len(changes) > 2:
            return
        market = changes[0].condition_id
        seen = self._mirror_seen.get(market)
        groups = [c.entries for c in changes]
        pairs = _mirror_pairs(groups[0], groups[1] if len(groups) == 2 else ())
        cls = _mirror_class(self._flags[changes[0].token_id].neg_risk)
        top = seen
        for a, b in pairs:
            found = (_sequence(e.epoch, e.seq) for e in (a, b) if e is not None)
            seqs = [q for q in found if q is not None]
            if seen is not None and any(q[0] == seen[0] and q[1] <= seen[1] for q in seqs):
                continue
            for q in seqs:
                if top is None or q[0] != top[0] or q[1] > top[1]:
                    top = q
            ok = a is not None and b is not None and _mirrors(a, b)
            counts = self._stats.mirror.setdefault(cls, {"ok": 0, "violation": 0})
            outcome: MirrorOutcome = "ok" if ok else "violation"
            counts[outcome] += 1
        if top is not None:
            self._mirror_seen[market] = top

    def _count_parse_errors(self, kind: str, bad: Collection[str]) -> tuple[list[str], str | None]:
        """Tokens to resync for a parse error, or the fatal detail when errors persist (MD12).

        A ``price_change`` error on an awaiting token neither counts nor resyncs: the token is
        already in a gap. A ``book`` error always counts, because it is the failed reply.
        """
        tokens = self._own_sorted(bad)
        if kind == "price_change":
            tokens = [t for t in tokens if self._tokens[t].awaiting_since is None]
        for token in tokens:
            state = self._tokens[token]
            state.parse_errors += 1
            if state.parse_errors > self._cfg.max_snapshot_retries:
                return [], f"{kind} parse errors persist for token {token}"
        return tokens, None

    # --- tick -------------------------------------------------------------------------------

    def on_tick(self, *, stream_time: datetime | None = None) -> Actions:
        """Resync tokens whose snapshot wait reached ``snapshot_timeout``, measured on
        ``stream_time`` (the runner's last processed ``received_at`` while frames are queued) or,
        when ``None``, on the clock (M6 review). Status ``ts`` is always the clock."""
        if self._conn_id is None:
            return Actions()
        now = self._clock.now()
        stream = now if stream_time is None else stream_time
        due: dict[FeedReason, list[str]] = {}
        for token in self._own_sorted(self._tokens):
            reason = self._tick_reason(token, self._tokens[token], stream)
            if reason is not None:
                due.setdefault(reason, []).append(token)
        send: list[str] = []
        publish: list[EventBase] = []
        for reason, tokens in due.items():
            actions = self._resync(tokens, reason, now)
            send.extend(actions.send)
            publish.extend(actions.publish)
        return Actions(send=tuple(send), publish=tuple(publish))

    def _tick_reason(self, token: str, state: _Token, stream: datetime) -> FeedReason | None:
        """``SNAPSHOT_TIMEOUT`` for a token that waited too long for its book, measured in stream
        time (``stream``), else ``None``."""
        since = state.awaiting_since
        if since is None or stream - since < self._cfg.snapshot_timeout:
            return None
        if state.retries < self._cfg.max_snapshot_retries:
            state.retries += 1
            return FeedReason.SNAPSHOT_TIMEOUT
        if state.retries == self._cfg.max_snapshot_retries:
            state.retries += 1
            self._stats.snapshot_retries_exhausted += 1
            _log.error(
                "shard %d: token %s got no snapshot after %d retries; in a gap until reconnect",
                self.shard_id,
                token,
                self._cfg.max_snapshot_retries,
            )
        return None

    # --- helpers ----------------------------------------------------------------------------

    def _resync(
        self,
        tokens: Sequence[str],
        reason: FeedReason,
        now: datetime,
        detail: str | None = None,
    ) -> Actions:
        """Declare ``tokens`` untrusted, unset their cursors and re-request their books.

        ``now`` is the status ``ts`` and becomes ``awaiting_since``, the request time that B1
        compares a book's ``received_at`` with (exact CF21 order on every clock).
        """
        if not tokens or self._conn_id is None:
            return Actions()
        for token in tokens:
            state = self._tokens[token]
            state.awaiting_since = now
            state.cursor = None
        _bump(self._stats.resyncs_by_reason, reason.value)
        return Actions(
            # Unsubscribe + subscribe per asset is the documented resync (RQ-B5).
            send=(*unsubscribe_frames(tokens, self._cfg), *subscribe_frames(tokens, self._cfg)),
            publish=self._status(FeedStatusKind.RESYNC_REQUESTED, tokens, now, reason, detail),
        )

    def _after(self, received_at: datetime) -> datetime:
        """The ``ts`` of a status raised by a frame: strictly after the frame's ``received_at``,
        so a replay merged by ``ts`` (status first on a tie, CF21) orders it after the frame's
        band events, even when the clock has not moved."""
        return max(self._clock.now(), received_at + _TICK)

    def _own_sorted(self, tokens: Collection[str]) -> list[str]:
        """Sorted, de-duplicated, and limited to this core's tokens (criterion 21)."""
        return sorted(t for t in set(tokens) if t in self._tokens)

    def _initial_flags(self, token: str) -> TokenFlags:
        return TokenFlags(records_book=self._records_book(token), neg_risk=self._neg_risk_of(token))

    def _fresh(self, awaiting_since: datetime | None = None) -> _Token:
        return _Token(book=TokenBook(), awaiting_since=awaiting_since)

    def _status(
        self,
        kind: FeedStatusKind,
        tokens: Sequence[str],
        now: datetime,
        reason: FeedReason | None = None,
        detail: str | None = None,
    ) -> tuple[EventBase, ...]:
        """One ``FeedStatus`` for a non-empty token set, else nothing (criterion 20)."""
        if not tokens:
            return ()
        payload = FeedStatusPayload(
            run_id=self._run_id,
            kind=kind,
            connection_id=self._conn_id,
            token_ids=tuple(tokens),
            reason=reason,
            detail=detail,
        )
        return (FeedStatus(ts=now, source=Component.MARKETDATA, payload=payload),)
