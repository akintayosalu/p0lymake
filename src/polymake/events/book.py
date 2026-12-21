"""Band book events and their replay fold.

Plan: docs/plans/phase1-book-storage.md sections 2.2 and 2.5 (BS2, BS4, BS5, BS18,
BS19; P1 to P5, BR1 to BR4, CF21) with the worked example in section 4.

Market data publishes only these book events: a ``BandSnapshot`` holds the depth
within ``band_width`` of each side's best price, and a ``BandDelta`` holds the
recorded changes plus the levels that entered the band. ``BandBook`` is the one
shared definition of how they replay. ``book_at`` and ``complement`` give a token's book
as known strictly before a time (plan docs/plans/phase3-signals.md section 2.3).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Final, Literal, Self
from uuid import NAMESPACE_DNS, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from polymake.events.base import EventBase
from polymake.events.feed import FeedName, FeedStatus, FeedStatusKind
from polymake.events.primitives import (
    Component,
    MicroPrice,
    MicroSize,
    Side,
    from_micros,
    to_micros,
)

__all__ = [
    "BAND_LOOKBACK",
    "BAND_NS",
    "BREAKING_KINDS",
    "BandBook",
    "BandDelta",
    "BandDeltaPayload",
    "BandEvent",
    "BandSnapshot",
    "BandSnapshotPayload",
    "PriceLevel",
    "SideLevel",
    "band_event_id",
    "book_at",
    "complement",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

BAND_NS: Final[UUID] = uuid5(NAMESPACE_DNS, "band.polymake")
"""Namespace of derived band event ids (BS5). Stored ids depend on it: never change it."""


def band_event_id(token_id: str, run_id: UUID, local_seq: int) -> UUID:
    """The derived ``event_id`` of a band event (BS5): unique per (token, run, local_seq)."""
    return uuid5(BAND_NS, f"{token_id}:{run_id}:{local_seq}")


# --- levels --------------------------------------------------------------------


class PriceLevel(BaseModel):
    """One price level of a book side."""

    model_config = _FROZEN

    price: MicroPrice
    size: MicroSize


class SideLevel(BaseModel):
    """A level with its side; ``size == 0`` removes it."""

    model_config = _FROZEN

    side: Side
    price: MicroPrice
    size: MicroSize


# --- payloads ------------------------------------------------------------------


class _BandMeta(BaseModel):
    """Fields shared by band snapshots and deltas."""

    model_config = _FROZEN

    token_id: str
    condition_id: str
    run_id: UUID
    """Market data's run UUID (as on the ``STARTED`` ``FeedStatus``)."""
    local_seq: int = Field(ge=1, strict=True)
    """Per token per run, from 1, shared by snapshots and deltas (BS3)."""
    exchange_timestamp_ms: int | None = Field(default=None, ge=0, strict=True)
    exchange_epoch: str | None = Field(default=None, min_length=1)
    exchange_seq: int | None = Field(default=None, ge=0, strict=True)
    """Polymarket's per-market ``seq`` (NEX, F11); both or neither with the epoch.
    ``None`` when unsequenced. Has holes, so it is never a gap test (CF21)."""

    @model_validator(mode="after")
    def _check_exchange_sequence(self) -> Self:
        if (self.exchange_epoch is None) != (self.exchange_seq is None):
            raise ValueError("exchange_epoch and exchange_seq must both be set or both be None")
        return self


def _unique_side_price(levels: tuple[SideLevel, ...]) -> list[str]:
    seen: set[tuple[Side, Decimal]] = set()
    problems: list[str] = []
    for level in levels:
        key = (level.side, level.price)
        if key in seen:
            problems.append(f"duplicate (side, price) {level.side.value} {level.price}")
        seen.add(key)
    return problems


def _canonical_key(level: SideLevel) -> tuple[int, int]:
    """Bids first by price ascending, then asks by price descending (OQ13)."""
    micros = to_micros(level.price)
    return (0, micros) if level.side is Side.BUY else (1, -micros)


class BandDeltaPayload(_BandMeta):
    """Recorded changes of one token for one frame (P1 to P4).

    ``exchange_epoch``/``exchange_seq`` are the last applied entry's. ``best_bid`` and
    ``best_ask`` are the exchange-reported values, sentinels (0 and 1) passed through.
    ``changes`` hold absolute sizes (0 removes); ``entered`` are levels that came into
    the band at their current size (> 0). ``(side, price)`` is unique across both.

    ``changes`` and ``entered`` are each put in canonical order (OQ13): bids by price
    ascending, then asks by price descending, the order of ``BandSnapshotPayload`` and
    ``BandBook``. So equal deltas compare and serialise equal whatever order the
    producer used. The two tuples are never merged.
    """

    best_bid: MicroPrice | None = None
    best_ask: MicroPrice | None = None
    changes: tuple[SideLevel, ...] = Field(min_length=1)
    entered: tuple[SideLevel, ...] = ()

    @field_validator("changes", "entered", mode="after")
    @classmethod
    def _canonical_order(cls, levels: tuple[SideLevel, ...]) -> tuple[SideLevel, ...]:
        return tuple(sorted(levels, key=_canonical_key))

    @model_validator(mode="after")
    def _check_levels(self) -> Self:
        problems = _unique_side_price(self.changes + self.entered)
        problems += [f"entered level {e.price} has size 0" for e in self.entered if e.size == 0]
        if problems:
            raise ValueError("; ".join(problems))
        return self


class BandSnapshotPayload(_BandMeta):
    """``restrict`` of a token's book (P5): every level within ``band_width`` of its
    side's best price, inclusive.

    ``bids`` are strictly ascending and ``asks`` strictly descending (exchange order,
    best last). Sizes are > 0. Either side may be empty. ``exchange_epoch``/
    ``exchange_seq`` are the book's, or ``None`` for an unsequenced subscribe reply.
    """

    band_width: MicroPrice = Field(gt=0)
    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]

    @model_validator(mode="after")
    def _check_band(self) -> Self:
        problems = _snapshot_problems(self.bids, self.asks, self.band_width)
        if problems:
            raise ValueError("; ".join(problems))
        return self


def _snapshot_problems(
    bids: tuple[PriceLevel, ...], asks: tuple[PriceLevel, ...], width: Decimal
) -> list[str]:
    problems: list[str] = []
    if any(a.price >= b.price for a, b in pairwise(bids)):
        problems.append("bids must be strictly ascending by price")
    if any(a.price <= b.price for a, b in pairwise(asks)):
        problems.append("asks must be strictly descending by price")
    problems += [f"level {lv.price} has size 0" for lv in bids + asks if lv.size == 0]
    # Band edges in integer micros, as in BandBook: exact whatever the decimal context.
    w = to_micros(width)
    if bids:
        floor = max(to_micros(lv.price) for lv in bids) - w
        problems += [
            f"bid {lv.price} is below the band {from_micros(floor)}"
            for lv in bids
            if to_micros(lv.price) < floor
        ]
    if asks:
        ceiling = min(to_micros(lv.price) for lv in asks) + w
        problems += [
            f"ask {lv.price} is above the band {from_micros(ceiling)}"
            for lv in asks
            if to_micros(lv.price) > ceiling
        ]
    return problems


# --- events --------------------------------------------------------------------


def _envelope_problems(event: BandSnapshot | BandDelta) -> list[str]:
    """BS5: derived id, ``source`` market data, no correlation or causation id."""
    p = event.payload
    problems: list[str] = []
    if event.event_id != band_event_id(p.token_id, p.run_id, p.local_seq):
        problems.append("event_id must be band_event_id(token_id, run_id, local_seq)")
    if event.source is not Component.MARKETDATA:
        problems.append(f"source must be 'marketdata', got '{event.source}'")
    if event.correlation_id is not None:
        problems.append("correlation_id must be None")
    if event.causation_id is not None:
        problems.append("causation_id must be None")
    return problems


class BandSnapshot(EventBase):
    """A token's band book (P5); starts a CF21-valid interval. See ``BandDelta``."""

    type: Literal["book.band_snapshot"] = "book.band_snapshot"
    schema_version: Literal[1] = 1
    payload: BandSnapshotPayload

    @model_validator(mode="after")
    def _check_envelope(self) -> Self:
        problems = _envelope_problems(self)
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @classmethod
    def create(cls, ts: datetime, payload: BandSnapshotPayload) -> Self:
        """Build with the derived ``event_id`` and ``source`` market data (BS5)."""
        return cls(
            event_id=band_event_id(payload.token_id, payload.run_id, payload.local_seq),
            ts=ts,
            source=Component.MARKETDATA,
            payload=payload,
        )


class BandDelta(EventBase):
    """Recorded band changes of one token for one frame. Semantics (normative, 2.5):

    W is the band width and F the full book. On a non-empty side, band(F) keeps bids
    ``p >= best_bid - W`` and asks ``p <= best_ask + W``, inclusive and exact; on an
    empty side the band holds every price. ``restrict(F)`` is F limited to band(F).

    **Sequence gate** (BS18, BS19), before the producer rule: per asset, entries are
    checked in frame order against the cursor ``(epoch, seq)``. ``seq == cursor + 1``
    (or no cursor yet) is applied; ``seq <= cursor`` in the same epoch is a duplicate
    and ignored; a gap, an epoch change, or a missing ``seq`` once the cursor is set
    resyncs the asset (``RESYNC_REQUESTED(SEQ_GAP)``) and drops its remaining entries.
    Only applied entries reach P1.

    Producer rule (per book-recorded token, per frame, not awaiting a snapshot):

    - P1: collapse applied changes per (side, price), last wins; F' = F with them.
    - P2: a change is recorded iff its price is in band(F').
    - P3: entered = levels of F' in band(F') but not in band(F), excluding recorded
      changes, at their current size.
    - P4: nothing recorded means nothing published and no ``local_seq`` used;
      otherwise one ``BandDelta`` with the next ``local_seq`` and the last applied
      entry's ``(epoch, seq)``.
    - P5: a ``BandSnapshot`` holds restrict(book), ``band_width = W`` and the book's
      ``(epoch, seq)`` or None.

    Replay rule (``BandBook``):

    - BR1: a snapshot replaces both sides and sets W, ``run_id`` and the base.
    - BR2: a delta with another ``run_id``, or with no base, clears the base and is
      ignored.
    - BR3: apply ``changes``, set ``entered``, then prune bids below
      ``max(bids) - W`` and asks above ``min(asks) + W``.
    - BR4: inside a CF21-valid interval the state equals restrict(exchange book).

    **CF21 (gap rule):** token T is valid in run R from a ``BandSnapshot`` of T in R
    until the first of: a ``FeedStatus`` of R naming T with ``RESYNC_REQUESTED`` (any
    reason, ``SEQ_GAP`` included), ``UNSUBSCRIBED`` or ``DISCONNECTED``; ``STOPPED`` or
    ``STARTED``; a band event of T with another ``run_id``; a ``local_seq``
    discontinuity among T's recorded band events in R. Exchange gaps are detected live
    and recorded as ``RESYNC_REQUESTED(SEQ_GAP)``. Stored ``exchange_seq`` values have
    holes from out-of-band changes and must not be used as a gap test in replay. Book
    rows and ``FeedStatus`` events are merged by ``ts``; at equal ``ts`` the status sorts first.
    """

    type: Literal["book.band_delta"] = "book.band_delta"
    schema_version: Literal[1] = 1
    payload: BandDeltaPayload

    @model_validator(mode="after")
    def _check_envelope(self) -> Self:
        problems = _envelope_problems(self)
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @classmethod
    def create(cls, ts: datetime, payload: BandDeltaPayload) -> Self:
        """Build with the derived ``event_id`` and ``source`` market data (BS5)."""
        return cls(
            event_id=band_event_id(payload.token_id, payload.run_id, payload.local_seq),
            ts=ts,
            source=Component.MARKETDATA,
            payload=payload,
        )


BandEvent = BandSnapshot | BandDelta
"""Any band book event."""


# --- replay fold ---------------------------------------------------------------


class BandBook:
    """Pure replay fold of one token's band events (BR1 to BR4).

    Feed it one token's band events in store order. It does not apply CF21 itself
    beyond BR2: the caller ends valid intervals on ``FeedStatus`` events and ``local_seq``
    breaks (for example by starting a new ``BandBook``).
    """

    def __init__(self) -> None:
        self._bids: dict[int, PriceLevel] = {}
        self._asks: dict[int, PriceLevel] = {}
        self._width = 0
        self._run_id: UUID | None = None

    @property
    def has_base(self) -> bool:
        """True after a snapshot, until a delta of another run clears it (BR2)."""
        return self._run_id is not None

    @property
    def run_id(self) -> UUID | None:
        """The run of the current base, or ``None`` without one."""
        return self._run_id

    def apply(self, event: BandEvent) -> None:
        if isinstance(event, BandSnapshot):
            self._apply_snapshot(event.payload)
        else:
            self._apply_delta(event.payload)

    def bids(self) -> tuple[PriceLevel, ...]:
        """Bid levels, ascending by price (best last, as in ``BandSnapshotPayload``)."""
        return tuple(self._bids[k] for k in sorted(self._bids))

    def asks(self) -> tuple[PriceLevel, ...]:
        """Ask levels, descending by price (best last, as in ``BandSnapshotPayload``)."""
        return tuple(self._asks[k] for k in sorted(self._asks, reverse=True))

    def best_bid(self) -> Decimal | None:
        return self._bids[max(self._bids)].price if self._bids else None

    def best_ask(self) -> Decimal | None:
        return self._asks[min(self._asks)].price if self._asks else None

    def _apply_snapshot(self, p: BandSnapshotPayload) -> None:  # BR1
        self._bids = {to_micros(lv.price): lv for lv in p.bids}
        self._asks = {to_micros(lv.price): lv for lv in p.asks}
        self._width = to_micros(p.band_width)
        self._run_id = p.run_id

    def _apply_delta(self, p: BandDeltaPayload) -> None:
        if self._run_id is None or p.run_id != self._run_id:  # BR2
            self._clear()
            return
        for level in p.changes + p.entered:  # BR3
            side = self._bids if level.side is Side.BUY else self._asks
            key = to_micros(level.price)
            side.pop(key, None)
            if level.size != 0:
                side[key] = PriceLevel(price=level.price, size=level.size)
        self._prune()

    def _prune(self) -> None:
        if self._bids:
            floor = max(self._bids) - self._width
            self._bids = {k: v for k, v in self._bids.items() if k >= floor}
        if self._asks:
            ceiling = min(self._asks) + self._width
            self._asks = {k: v for k, v in self._asks.items() if k <= ceiling}

    def _clear(self) -> None:
        self._bids = {}
        self._asks = {}
        self._width = 0
        self._run_id = None


# --- book as known at a time (CF21) -------------------------------------------

BAND_LOOKBACK = timedelta(hours=2)
"""Only band events and feed statuses in ``[at - 2 h, at)`` are folded: a quiet book can
go long without a snapshot."""
BREAKING_KINDS: frozenset[FeedStatusKind] = frozenset(
    {
        FeedStatusKind.RESYNC_REQUESTED,
        FeedStatusKind.UNSUBSCRIBED,
        FeedStatusKind.DISCONNECTED,
        FeedStatusKind.STOPPED,
        FeedStatusKind.STARTED,
    }
)
"""Feed status kinds that end a token's CF21-valid interval when they name the token
(``STARTED`` and ``STOPPED`` name no tokens and end every token's interval)."""


def _breaks(status: FeedStatus, token_id: str) -> bool:
    p = status.payload
    if p.feed is not FeedName.CLOB_MARKET or p.kind not in BREAKING_KINDS:
        return False
    return not p.token_ids or token_id in p.token_ids


def book_at(
    band_events: Iterable[BandEvent],
    *,
    at: datetime,
    feed_events: Iterable[FeedStatus],
) -> BandBook | None:
    """One token's band book as known strictly before ``at``, honouring CF21.

    Band events and feed statuses in ``[at - 2 h, at)`` are merged by ``ts`` (statuses
    first on a tie, band events otherwise in the given store order). Every snapshot seeds
    a fresh book. The book is discarded until the next snapshot on a ``local_seq`` break
    within a run, a band event of another run, or a breaking feed status naming the token
    (or all tokens). The token is the first band event's; other tokens are ignored.
    ``None`` without a valid base.
    """
    start = at - BAND_LOOKBACK
    band = [e for e in band_events if start <= e.ts < at]
    if not band:
        return None
    token_id = band[0].payload.token_id
    timeline: list[tuple[datetime, int, int, BandEvent | FeedStatus]] = [
        (s.ts, 0, i, s)
        for i, s in enumerate(feed_events)
        if start <= s.ts < at and _breaks(s, token_id)
    ]
    timeline += [(e.ts, 1, i, e) for i, e in enumerate(band) if e.payload.token_id == token_id]
    timeline.sort(key=lambda row: row[:3])

    book: BandBook | None = None
    last: tuple[UUID, int] | None = None  # (run_id, local_seq) of the previous band event
    for _, _, _, e in timeline:
        if isinstance(e, FeedStatus):
            book = None
            continue
        p = e.payload
        if last is not None and (p.run_id != last[0] or p.local_seq != last[1] + 1):
            book = None
        last = (p.run_id, p.local_seq)
        if isinstance(e, BandSnapshot):
            book = BandBook()
        if book is not None:
            book.apply(e)
    if book is None or not book.has_base:
        return None
    return book


def complement(book: BandBook) -> tuple[tuple[PriceLevel, ...], tuple[PriceLevel, ...]]:
    """``(bids, asks)`` of the other outcome of a binary market: price ``1 - p``, sides
    swapped, best last as in ``BandBook``."""
    bids = tuple(PriceLevel(price=1 - lv.price, size=lv.size) for lv in book.asks())
    asks = tuple(PriceLevel(price=1 - lv.price, size=lv.size) for lv in book.bids())
    return bids, asks
