"""Feed status events: connection and subscription state of a market-data feed.

Plan: docs/plans/phase1-marketdata.md section 2.1 (resolves foundation CF1; rule CF13).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from polymake.events.base import EventBase

__all__ = [
    "FeedName",
    "FeedReason",
    "FeedStatus",
    "FeedStatusKind",
    "FeedStatusPayload",
]


class FeedName(StrEnum):
    """Which feed a status is about. Later feeds (sports WS) add members."""

    CLOB_MARKET = "clob_market"


class FeedStatusKind(StrEnum):
    STARTED = "started"
    """A market-data run began (``run_id`` is new)."""
    CONNECTED = "connected"
    """Connection open; ``token_ids`` is everything it subscribes on connect."""
    SUBSCRIBED = "subscribed"
    """Tokens added mid-stream on an open connection."""
    RESYNC_REQUESTED = "resync_requested"
    """Tokens declared untrusted; a fresh snapshot is requested."""
    UNSUBSCRIBED = "unsubscribed"
    """Tokens removed (lifecycle or scope)."""
    DISCONNECTED = "disconnected"
    """Connection lost or closed; all its tokens are in a gap."""
    STOPPED = "stopped"
    """The run ended cleanly."""


class FeedReason(StrEnum):
    """Why a status happened. Each reason belongs to exactly one kind's group (FS5)."""

    # DISCONNECTED (SHUTDOWN is also the only reason STOPPED may carry)
    SERVER_CLOSE = "server_close"
    CLIENT_CLOSE = "client_close"
    ERROR = "error"
    PING_TIMEOUT = "ping_timeout"
    SHUTDOWN = "shutdown"
    # RESYNC_REQUESTED
    BBO_MISMATCH = "bbo_mismatch"
    CROSSED_BOOK = "crossed_book"
    PARSE_ERROR = "parse_error"
    BACKPRESSURE = "backpressure"
    SNAPSHOT_TIMEOUT = "snapshot_timeout"
    # UNSUBSCRIBED
    LIFECYCLE = "lifecycle"
    SCOPE = "scope"


_UNSCOPED_KINDS: frozenset[FeedStatusKind] = frozenset(
    {FeedStatusKind.STARTED, FeedStatusKind.STOPPED}
)

_ALLOWED_REASONS: dict[FeedStatusKind, frozenset[FeedReason]] = {
    FeedStatusKind.STARTED: frozenset(),
    FeedStatusKind.CONNECTED: frozenset(),
    FeedStatusKind.SUBSCRIBED: frozenset(),
    FeedStatusKind.RESYNC_REQUESTED: frozenset(
        {
            FeedReason.BBO_MISMATCH,
            FeedReason.CROSSED_BOOK,
            FeedReason.PARSE_ERROR,
            FeedReason.BACKPRESSURE,
            FeedReason.SNAPSHOT_TIMEOUT,
        }
    ),
    FeedStatusKind.UNSUBSCRIBED: frozenset({FeedReason.LIFECYCLE, FeedReason.SCOPE}),
    FeedStatusKind.DISCONNECTED: frozenset(
        {
            FeedReason.SERVER_CLOSE,
            FeedReason.CLIENT_CLOSE,
            FeedReason.ERROR,
            FeedReason.PING_TIMEOUT,
            FeedReason.SHUTDOWN,
        }
    ),
    FeedStatusKind.STOPPED: frozenset({FeedReason.SHUTDOWN}),
}
"""Reasons each kind may carry (FS5)."""

_REASON_REQUIRED: frozenset[FeedStatusKind] = frozenset(
    {FeedStatusKind.RESYNC_REQUESTED, FeedStatusKind.UNSUBSCRIBED, FeedStatusKind.DISCONNECTED}
)
"""Kinds that must carry a reason (FS4). ``STOPPED``'s reason is optional."""


class FeedStatusPayload(BaseModel):
    """Feed state change. Not externally sourced, so there is no ``raw``.

    ``connection_id`` (e.g. ``"s3.c2"``) and ``detail`` (e.g. a close code ``"1006"``)
    are informational and never branched on. ``token_ids`` is the per-token scope
    (CF1) and must be strictly ascending in plain string order; the producer sorts.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    feed: FeedName = FeedName.CLOB_MARKET
    run_id: UUID
    kind: FeedStatusKind
    connection_id: str | None = None
    token_ids: tuple[str, ...] = ()
    reason: FeedReason | None = None
    detail: str | None = None

    @model_validator(mode="after")
    def _check_shape(self) -> FeedStatusPayload:
        problems = _feed_status_problems(self)
        if problems:
            raise ValueError("; ".join(problems))
        return self


def _feed_status_problems(p: FeedStatusPayload) -> list[str]:
    """Return every rule violation (FS1 to FS5) for a feed status payload."""
    problems: list[str] = []
    # FS1 / FS2
    if p.kind in _UNSCOPED_KINDS:
        if p.connection_id is not None:
            problems.append(f"FS1: connection_id must be None for '{p.kind}'")
        if p.token_ids:
            problems.append(f"FS1: token_ids must be empty for '{p.kind}'")
    else:
        if p.connection_id is None:
            problems.append(f"FS2: connection_id is required for '{p.kind}'")
        if not p.token_ids:
            problems.append(f"FS2: at least one token id is required for '{p.kind}'")
    # FS3
    if any(a >= b for a, b in zip(p.token_ids, p.token_ids[1:], strict=False)):
        problems.append("FS3: token_ids must be strictly ascending (sorted, no duplicates)")
    # FS4
    if p.reason is None:
        if p.kind in _REASON_REQUIRED:
            problems.append(f"FS4: reason is required for '{p.kind}'")
    elif p.reason not in _ALLOWED_REASONS[p.kind]:
        # FS5 (covers FS4's "must be None" kinds, whose allowed set is empty)
        if _ALLOWED_REASONS[p.kind]:
            problems.append(f"FS5: reason '{p.reason}' does not belong to kind '{p.kind}'")
        else:
            problems.append(f"FS4: reason must be None for '{p.kind}'")
    return problems


class FeedStatus(EventBase):
    """Market-data feed status (CF1). How gaps are read from the store (CF13):

    Every feed status below is one **for the same** ``feed`` as T's book events
    (``clob_market``); other feeds' statuses never affect CLOB book validity. For a
    token T, within one market-data run (between a ``STARTED`` and the next
    ``STARTED`` of that feed), T's recorded book is **valid** from a
    ``book.snapshot`` for T until the first of these:

    - a feed status whose ``token_ids`` contains T and whose ``kind`` is
      ``RESYNC_REQUESTED``, ``UNSUBSCRIBED`` or ``DISCONNECTED``;
    - a feed status ``STOPPED`` or ``STARTED``;
    - a ``local_seq`` discontinuity for T: the next book event's ``local_seq`` is not
      the previous one plus 1. This catches events lost after publishing, for
      example ``failed`` or ``abandoned`` in the recorder (CF7).

    At every other time T is **in a gap**. That includes the time between
    ``CONNECTED``/``SUBSCRIBED`` and T's first snapshot. Book events and trades
    recorded during a gap are still kept, but a book rebuilt from them is not
    trusted. A run with no ``STOPPED`` before the next ``STARTED`` ended in a crash.

    "Valid" means "not inside a recorded gap". It does **not** mean "verified".
    Under MD7 a book may disagree with the exchange's best bid/ask for up to
    ``drift_backstop`` before a gap is recorded. Every ``book.delta`` keeps the
    exchange's ``best_bid``/``best_ask``, so replay can find those intervals itself.

    There is no separate "resynced" event: ``RESYNC_REQUESTED`` is ended by the
    token's next ``book.snapshot``, which is the authoritative end of the gap.
    """

    type: Literal["feed.status"] = "feed.status"
    schema_version: Literal[1] = 1
    payload: FeedStatusPayload
