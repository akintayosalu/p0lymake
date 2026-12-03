"""Session core: one connection's tokens, books and gap bookkeeping (no I/O).

Plan: docs/plans/phase1-marketdata.md step S10 (MD7, MD8, MD12, CF2, CF13, FS1 to FS5).

Every method returns ``Actions``: frames to send and events to publish, in order. The runner
(S11) carries them out. Pure apart from the injected clock and ``SeqCounter``.

- A snapshot replaces the token's book and ends its awaiting state and any drift episode.
- A delta for a token that is not awaiting is applied and checked; mismatches are counted and
  fed to the token's ``DriftBackstop`` but never resync on their own (MD7).
- ``on_tick`` resyncs tokens whose backstop is due (at most once per ``min_resync_interval``)
  and tokens that waited ``snapshot_timeout`` for a snapshot (up to ``max_snapshot_retries``;
  the exhaustion ERROR is logged once per token per connection).
- Parse errors resync their tokens at once. Each token counts consecutive parse errors until a
  clean snapshot; a ``price_change`` error on an awaiting token is ignored. Past
  ``max_snapshot_retries`` the core returns ``Actions(fatal=...)`` from then on (MD12).
- While disconnected every token counts as awaiting and frames are ignored; ``on_connected``
  starts every token afresh (new book, backstop, retry and parse-error counts).
- ``stats.resyncs_by_reason`` counts once per ``RESYNC_REQUESTED`` event, not per token;
  ``stats.frames_by_type`` counts every parsed message by its exchange ``event_type`` (S11 c19).
- A ``FeedStatus`` whose token set would be empty is never published (criterion 20).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from polymake.contracts.clock import Clock
from polymake.events import (
    BookDelta,
    BookSnapshot,
    Component,
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
)
from polymake.events.base import EventBase
from polymake.marketdata.book import Crossed, DriftBackstop, Mismatch, TokenBook, check, diff_levels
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
from polymake.marketdata.mapping import MapResult, SeqCounter, map_message
from polymake.marketdata.protocol import opening_frames, subscribe_frames, unsubscribe_frames
from polymake.marketdata.stats import MarketDataStats

__all__ = ["Actions", "SessionCore"]

_log = logging.getLogger(__name__)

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


@dataclass(frozen=True, slots=True)
class Actions:
    send: tuple[str, ...] = ()
    publish: tuple[EventBase, ...] = ()
    fatal: str | None = None
    """Set when parse errors persist (MD12); the service then stops market data."""


@dataclass(slots=True)
class _Token:
    book: TokenBook
    backstop: DriftBackstop
    awaiting_since: datetime | None = None
    """``None`` once a snapshot arrived on the current connection."""
    retries: int = 0
    """Snapshot-timeout resyncs since the last snapshot; ``max + 1`` means exhausted."""
    parse_errors: int = 0
    """Consecutive parse errors since the last clean snapshot (MD12)."""
    last_resync: datetime | None = None


def _bump(counts: dict[str, int], key: str, n: int = 1) -> None:
    counts[key] = counts.get(key, 0) + n


def _msg_type(msg: Msg) -> str:
    """The ``frames_by_type`` key: the exchange ``event_type``, ``pong`` or ``malformed``."""
    if isinstance(msg, UnknownMsg | Malformed):
        return msg.event_type or "malformed"
    return _MSG_TYPES[type(msg)]


def _parse_errors(msg: Msg, result: MapResult) -> tuple[str, set[str]]:
    """The message's event type and the asset ids it had parse errors for."""
    if isinstance(msg, Malformed):
        kind = msg.event_type or ""
        return kind, set(msg.asset_ids) if kind in _BOOK_EVENT_TYPES else set()
    return ("book" if isinstance(msg, BookMsg) else "price_change"), set(result.resync_tokens)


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
    ) -> None:
        self.shard_id = shard_id
        self._run_id = run_id
        self._cfg = cfg
        self._seq = seq
        self._clock = clock
        self._stats = stats
        self._conn_id: str | None = None
        self._opened = False
        """Whether the opening frame was sent on the current connection (criterion 25)."""
        self._fatal: str | None = None
        self._tokens: dict[str, _Token] = {t: self._fresh() for t in tokens}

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

    def on_overflow(self) -> Actions:
        """MD8: resync every token, ignoring ``min_resync_interval``."""
        tokens = self._own_sorted(self._tokens)
        return self._resync(tokens, FeedReason.BACKPRESSURE, self._clock.now())

    # --- token set --------------------------------------------------------------------------

    def add_tokens(self, tokens: Iterable[str]) -> Actions:
        new = sorted(set(tokens) - self._tokens.keys())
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
        if self._conn_id is None:
            return Actions()
        return Actions(
            send=unsubscribe_frames(gone, self._cfg),
            publish=self._status(FeedStatusKind.UNSUBSCRIBED, gone, self._clock.now(), reason),
        )

    # --- frames -----------------------------------------------------------------------------

    def on_frame(self, msgs: Sequence[Msg]) -> Actions:
        for msg in msgs:
            _bump(self._stats.frames_by_type, _msg_type(msg))
        if self._conn_id is None:
            return Actions()
        if self._fatal is not None:
            return Actions(fatal=self._fatal)
        send: list[str] = []
        publish: list[EventBase] = []
        for msg in msgs:
            result = map_message(msg, subscribed=self._tokens, seq=self._seq, clock=self._clock)
            for reason, n in result.dropped.items():
                _bump(self._stats.dropped_by_reason, reason, n)
            kind, bad = _parse_errors(msg, result)
            for event in result.events:
                self._apply(event, bad)
            publish.extend(result.events)
            tokens, self._fatal = self._count_parse_errors(kind, bad)
            if self._fatal is not None:
                return Actions(send=tuple(send), publish=tuple(publish), fatal=self._fatal)
            actions = self._resync(tokens, FeedReason.PARSE_ERROR, self._clock.now())
            send.extend(actions.send)
            publish.extend(actions.publish)
        return Actions(send=tuple(send), publish=tuple(publish))

    def _apply(self, event: EventBase, bad: Collection[str]) -> None:
        if isinstance(event, BookSnapshot):
            p = event.payload
            state = self._tokens[p.token_id]
            diff = diff_levels(state.book, p.bids, p.asks)
            if isinstance(diff, int):
                self._stats.snapshot_diff_levels += diff
            state.book.apply_snapshot(p.bids, p.asks)
            state.backstop.on_snapshot(event.ts)
            state.awaiting_since = None
            state.retries = 0
            if p.token_id not in bad:
                state.parse_errors = 0
        elif isinstance(event, BookDelta):
            p = event.payload
            state = self._tokens[p.token_id]
            if state.awaiting_since is not None:
                return
            state.book.apply_changes(p.changes)
            result = check(state.book, p.best_bid, p.best_ask)
            state.backstop.observe(result, event.ts)
            if isinstance(result, Mismatch):
                self._stats.bbo_mismatch_total += 1
                _bump(self._stats.bbo_mismatch_by_token, p.token_id)
            elif isinstance(result, Crossed):
                self._stats.crossed_total += 1
                _bump(self._stats.crossed_by_token, p.token_id)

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

    def on_tick(self) -> Actions:
        if self._conn_id is None:
            return Actions()
        now = self._clock.now()
        due: dict[FeedReason, list[str]] = {}
        for token in self._own_sorted(self._tokens):
            reason = self._tick_reason(token, self._tokens[token], now)
            if reason is not None:
                due.setdefault(reason, []).append(token)
        send: list[str] = []
        publish: list[EventBase] = []
        for reason, tokens in due.items():
            actions = self._resync(tokens, reason, now)
            send.extend(actions.send)
            publish.extend(actions.publish)
        return Actions(send=tuple(send), publish=tuple(publish))

    def _tick_reason(self, token: str, state: _Token, now: datetime) -> FeedReason | None:
        if state.awaiting_since is not None:
            if now - state.awaiting_since < self._cfg.snapshot_timeout:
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
        if not state.backstop.due(now):
            return None
        last = state.last_resync
        if last is not None and now - last < self._cfg.min_resync_interval:
            return None
        if state.backstop.last_kind is Crossed:
            return FeedReason.CROSSED_BOOK
        return FeedReason.BBO_MISMATCH

    # --- helpers ----------------------------------------------------------------------------

    def _resync(self, tokens: Sequence[str], reason: FeedReason, now: datetime) -> Actions:
        """Declare ``tokens`` untrusted and re-request their snapshots."""
        if not tokens or self._conn_id is None:
            return Actions()
        for token in tokens:
            state = self._tokens[token]
            state.awaiting_since = now
            state.last_resync = now
            state.backstop.clear()
        _bump(self._stats.resyncs_by_reason, reason.value)
        return Actions(
            # W-RESUB (run 2) decides whether the unsubscribe is needed; until then send both.
            send=(*unsubscribe_frames(tokens, self._cfg), *subscribe_frames(tokens, self._cfg)),
            publish=self._status(FeedStatusKind.RESYNC_REQUESTED, tokens, now, reason),
        )

    def _own_sorted(self, tokens: Collection[str]) -> list[str]:
        """Sorted, de-duplicated, and limited to this core's tokens (criterion 21)."""
        return sorted(t for t in set(tokens) if t in self._tokens)

    def _fresh(self, awaiting_since: datetime | None = None) -> _Token:
        return _Token(
            book=TokenBook(),
            backstop=DriftBackstop(self._cfg.drift_backstop),
            awaiting_since=awaiting_since,
        )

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
