"""Local order book per token, best-bid/ask check and drift backstop (pure).

Plan: docs/plans/phase1-marketdata.md step S6 (MD7, W-ABS, W-BOOK, W-ORDER, W-SENTINEL).

- ``TokenBook`` holds one token's levels. Every snapshot replaces the whole book (W-BOOK).
  A change sets a level to its **absolute** size and size 0 removes it (W-ABS). Before the
  first snapshot there is no base and changes are ignored.
- ``check`` compares the model's best levels with the exchange's reported ``best_bid`` /
  ``best_ask``. A reported bid of ``0`` or ask of ``1`` (or ``None``) means that side is empty
  (W-SENTINEL). ``Crossed`` takes precedence over ``Mismatch``.
- ``diff_levels`` counts the (side, price) levels whose sizes differ from a snapshot, or
  returns ``NoBase`` when the book has no base.
- ``DriftBackstop`` (MD7) tracks one token's mismatch episode. It is due when an episode has
  stayed open for strictly longer than ``drift_backstop``; a snapshot or a ``Match`` ends the
  episode. ``min_resync_interval`` is not applied here (S10 does that).

No I/O, no clock: callers pass ``now``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TypeAlias

from pydantic import BaseModel, ConfigDict

from polymake.events import LevelChange, PriceLevel, Side

__all__ = [
    "BestPair",
    "CheckResult",
    "Crossed",
    "DriftBackstop",
    "Match",
    "Mismatch",
    "NoBase",
    "PriceSize",
    "TokenBook",
    "check",
    "diff_levels",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

_EMPTY_BID_SENTINEL = Decimal(0)
_EMPTY_ASK_SENTINEL = Decimal(1)

BestPair: TypeAlias = tuple[Decimal | None, Decimal | None]
"""``(best_bid, best_ask)``; ``None`` means that side is empty."""

PriceSize: TypeAlias = tuple[Decimal, Decimal]
"""One ``(price, size)`` level as returned by ``TokenBook.levels()``."""


class Match(BaseModel):
    """The model's best levels equal the exchange's (after the sentinel rule)."""

    model_config = _FROZEN


class Mismatch(BaseModel):
    """The model's best levels differ from the exchange's."""

    model_config = _FROZEN

    ours: BestPair
    theirs: BestPair


class Crossed(BaseModel):
    """The model's best bid is at or above its best ask, both present."""

    model_config = _FROZEN


class NoBase(BaseModel):
    """No snapshot has been applied yet, so there is nothing to compare."""

    model_config = _FROZEN


CheckResult: TypeAlias = Match | Mismatch | Crossed | NoBase


def _side_map(levels: Iterable[PriceLevel]) -> dict[Decimal, Decimal]:
    """Price to size; a later duplicate price wins and size 0 means no level."""
    out: dict[Decimal, Decimal] = {}
    for level in levels:
        if level.size == 0:
            out.pop(level.price, None)
        else:
            out[level.price] = level.size
    return out


class TokenBook:
    """One token's book. Starts with no base; a snapshot gives it one."""

    __slots__ = ("_asks", "_based", "_bids")

    def __init__(self) -> None:
        self._bids: dict[Decimal, Decimal] = {}
        self._asks: dict[Decimal, Decimal] = {}
        self._based = False

    @property
    def has_base(self) -> bool:
        return self._based

    def apply_snapshot(self, bids: Sequence[PriceLevel], asks: Sequence[PriceLevel]) -> None:
        """Replace the whole book (W-BOOK). Size-0 levels are dropped; inputs are not aliased."""
        self._bids = _side_map(bids)
        self._asks = _side_map(asks)
        self._based = True

    def apply_changes(self, changes: Iterable[LevelChange]) -> NoBase | None:
        """Set each level to its absolute size, in order; size 0 removes it (W-ABS).

        Before any snapshot the changes are ignored and ``NoBase`` is returned.
        """
        if not self._based:
            return NoBase()
        for change in changes:
            side = self._bids if change.side is Side.BUY else self._asks
            if change.size == 0:
                side.pop(change.price, None)
            else:
                side[change.price] = change.size
        return None

    def best_bid(self) -> Decimal | None:
        return max(self._bids) if self._bids else None

    def best_ask(self) -> Decimal | None:
        return min(self._asks) if self._asks else None

    def levels(self) -> tuple[tuple[PriceSize, ...], tuple[PriceSize, ...]]:
        """Bids ascending and asks descending (W-ORDER: the best level is last)."""
        bids = tuple(sorted(self._bids.items()))
        asks = tuple(sorted(self._asks.items(), reverse=True))
        return bids, asks

    def side_sizes(self, side: Side) -> Mapping[Decimal, Decimal]:
        """Read-only copy of one side's price to size map."""
        return dict(self._bids if side is Side.BUY else self._asks)


def _reported(bid: Decimal | None, ask: Decimal | None) -> BestPair:
    """Apply W-SENTINEL: a bid of 0 or an ask of 1 means that side is empty."""
    return (
        None if bid is None or bid == _EMPTY_BID_SENTINEL else bid,
        None if ask is None or ask == _EMPTY_ASK_SENTINEL else ask,
    )


def _is_crossed(ours: BestPair) -> bool:
    bid, ask = ours
    return bid is not None and ask is not None and bid >= ask


def check(
    book: TokenBook, reported_bid: Decimal | None, reported_ask: Decimal | None
) -> CheckResult:
    """Compare the model's best levels with the exchange's reported ones (pure)."""
    if not book.has_base:
        return NoBase()
    ours: BestPair = (book.best_bid(), book.best_ask())
    if _is_crossed(ours):
        return Crossed()
    theirs = _reported(reported_bid, reported_ask)
    if ours == theirs:
        return Match()
    return Mismatch(ours=ours, theirs=theirs)


def _diff_side(ours: Mapping[Decimal, Decimal], theirs: Mapping[Decimal, Decimal]) -> int:
    return sum(1 for price in ours.keys() | theirs.keys() if ours.get(price) != theirs.get(price))


def diff_levels(
    book: TokenBook, bids: Sequence[PriceLevel], asks: Sequence[PriceLevel]
) -> int | NoBase:
    """Number of (side, price) levels whose sizes differ; a level missing on one side counts.

    Returns ``NoBase`` when the book has no base. Size-0 levels in the input are no level.
    """
    if not book.has_base:
        return NoBase()
    return _diff_side(book.side_sizes(Side.BUY), _side_map(bids)) + _diff_side(
        book.side_sizes(Side.SELL), _side_map(asks)
    )


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")


class DriftBackstop:
    """One token's mismatch episode under MD7.

    ``observe`` opens an episode on the first ``Mismatch``/``Crossed`` and never moves its
    start; ``Match`` and ``on_snapshot`` end it; ``NoBase`` changes nothing. ``due`` is true
    iff an episode is open and has lasted strictly longer than ``drift_backstop``.

    ``mismatch_count``, ``crossed_count`` and ``last_kind`` are cumulative: ``clear()`` and
    ``on_snapshot()`` end the episode but never reset them, so a caller can read ``last_kind``
    as the resync reason before or after calling ``clear()``. Every ``now`` must be
    timezone-aware (``ValueError`` otherwise), and ``drift_backstop`` must be positive.
    """

    __slots__ = (
        "_drift_backstop",
        "_episode_start",
        "crossed_count",
        "last_kind",
        "mismatch_count",
    )

    def __init__(self, drift_backstop: timedelta) -> None:
        if drift_backstop <= timedelta(0):
            raise ValueError("drift_backstop must be positive")
        self._drift_backstop = drift_backstop
        self._episode_start: datetime | None = None
        self.last_kind: type[Mismatch] | type[Crossed] | None = None
        """Kind of the latest ``Mismatch``/``Crossed`` result, for the resync reason."""
        self.mismatch_count = 0
        self.crossed_count = 0

    def observe(self, result: CheckResult, now: datetime) -> None:
        _require_aware(now)
        if isinstance(result, Match):
            self._episode_start = None
            return
        if isinstance(result, NoBase):
            return
        if isinstance(result, Mismatch):
            self.mismatch_count += 1
            self.last_kind = Mismatch
        else:
            self.crossed_count += 1
            self.last_kind = Crossed
        if self._episode_start is None:
            self._episode_start = now

    def on_snapshot(self, now: datetime) -> None:
        """A snapshot replaced the book, so any open episode ends. Counters are kept."""
        _require_aware(now)
        self._episode_start = None

    def due(self, now: datetime) -> bool:
        _require_aware(now)
        start = self._episode_start
        return start is not None and now - start > self._drift_backstop

    def clear(self) -> None:
        """End any open episode; called when a resync is requested.

        Counters and ``last_kind`` are kept.
        """
        self._episode_start = None
