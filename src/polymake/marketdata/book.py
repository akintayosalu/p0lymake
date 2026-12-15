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
- ``restrict`` and ``band_step`` (book-storage plan 2.5, P1 to P3, step M3) give the band of a
  book and one frame's recorded changes and entered levels. Band edges are compared in integer
  micros, so they are exact whatever the decimal context.

No I/O, no clock: callers pass ``now``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import NamedTuple, TypeAlias

from pydantic import BaseModel, ConfigDict

from polymake.events import LevelChange, PriceLevel, Side
from polymake.events.book import PriceLevel as BandPriceLevel
from polymake.events.book import SideLevel
from polymake.events.primitives import to_micros

__all__ = [
    "AnyLevel",
    "BandLevels",
    "BandStep",
    "BestPair",
    "CheckResult",
    "Crossed",
    "DriftBackstop",
    "Match",
    "Mismatch",
    "NoBase",
    "PriceSize",
    "TokenBook",
    "band_step",
    "check",
    "diff_levels",
    "restrict",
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


AnyLevel: TypeAlias = PriceLevel | BandPriceLevel
"""A book level: the legacy one or ``events.book.PriceLevel`` (both have price and size)."""


def _side_map(levels: Iterable[AnyLevel]) -> dict[Decimal, Decimal]:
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

    def apply_snapshot(self, bids: Sequence[AnyLevel], asks: Sequence[AnyLevel]) -> None:
        """Replace the whole book (W-BOOK). Size-0 levels are dropped; inputs are not aliased."""
        self._bids = _side_map(bids)
        self._asks = _side_map(asks)
        self._based = True

    def apply_changes(self, changes: Iterable[LevelChange]) -> NoBase | None:
        """Set each level to its absolute size, in order; size 0 removes it (W-ABS).

        Before any snapshot the changes are ignored and ``NoBase`` is returned.
        """
        return self._set_levels(changes)

    def apply_side_levels(self, changes: Iterable[SideLevel]) -> NoBase | None:
        """``apply_changes`` for ``events.book.SideLevel`` changes (used by ``band_step``)."""
        return self._set_levels(changes)

    def _set_levels(self, changes: Iterable[LevelChange | SideLevel]) -> NoBase | None:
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


# --- band functions (book-storage plan 2.5, P1 to P3) -------------------------------------


class BandLevels(NamedTuple):
    """``restrict(F)``: each side limited to its band, in ``BandSnapshotPayload`` order."""

    bids: tuple[BandPriceLevel, ...]
    """Ascending by price (best last)."""
    asks: tuple[BandPriceLevel, ...]
    """Descending by price (best last)."""


class BandStep(NamedTuple):
    """One frame's band result: the ``changes`` and ``entered`` of a ``BandDeltaPayload``.

    Both are in canonical order: bids ascending by price, then asks descending (as in
    ``BandSnapshotPayload``), whatever the order of the frame.
    """

    changes: tuple[SideLevel, ...]
    """Recorded changes (P2): absolute sizes, 0 removes; one per (side, price)."""
    entered: tuple[SideLevel, ...]
    """Levels that came into the band (P3) at their current size (> 0)."""


def _width_micros(width: Decimal) -> int:
    w = to_micros(width)
    if w <= 0:
        raise ValueError(f"band width must be positive, got {width}")
    return w


def _edge(side: Side, best: Decimal | None, width: int) -> int | None:
    """The band edge in micros (bid floor or ask ceiling); ``None`` on an empty side."""
    if best is None:
        return None
    b = to_micros(best)
    return b - width if side is Side.BUY else b + width


def _in_band(side: Side, price: int, edge: int | None) -> bool:
    """Inclusive and exact; an empty side (``edge is None``) holds every price."""
    if edge is None:
        return True
    return price >= edge if side is Side.BUY else price <= edge


def _edges(book: TokenBook, width: int) -> dict[Side, int | None]:
    return {
        Side.BUY: _edge(Side.BUY, book.best_bid(), width),
        Side.SELL: _edge(Side.SELL, book.best_ask(), width),
    }


def _restrict_side(
    side: Side, levels: Sequence[PriceSize], width: int
) -> tuple[BandPriceLevel, ...]:
    if not levels:
        return ()
    edge = _edge(side, levels[-1][0], width)  # levels() puts the best last
    return tuple(
        BandPriceLevel(price=price, size=size)
        for price, size in levels
        if _in_band(side, to_micros(price), edge)
    )


def restrict(book: TokenBook, width: Decimal) -> BandLevels:
    """``restrict(F)`` (2.5): bids ``p >= best_bid - W`` and asks ``p <= best_ask + W``.

    Pure: the book is not changed. ``width`` must be positive (``ValueError`` otherwise).
    """
    w = _width_micros(width)
    bids, asks = book.levels()
    return BandLevels(
        bids=_restrict_side(Side.BUY, bids, w), asks=_restrict_side(Side.SELL, asks, w)
    )


def _canonical_key(key: tuple[Side, int]) -> tuple[int, int]:
    side, price = key
    return (0, price) if side is Side.BUY else (1, -price)


def _entered(
    book: TokenBook,
    side: Side,
    old_edge: int | None,
    new_edge: int | None,
    recorded: Mapping[tuple[Side, int], SideLevel],
) -> list[SideLevel]:
    """P3 for one side: levels of F' in band(F') and not in band(F), not recorded.

    An empty side in F held every price and an empty side in F' has no levels, so only a
    band that widened outwards (a lower bid floor, a higher ask ceiling) can let levels in.
    """
    if old_edge is None or new_edge is None:
        return []
    if (new_edge >= old_edge) if side is Side.BUY else (new_edge <= old_edge):
        return []
    bids, asks = book.levels()
    out: list[SideLevel] = []
    for price, size in bids if side is Side.BUY else asks:
        micros = to_micros(price)
        if (
            _in_band(side, micros, new_edge)
            and not _in_band(side, micros, old_edge)
            and (side, micros) not in recorded
        ):
            out.append(SideLevel(side=side, price=price, size=size))
    return out


def band_step(book: TokenBook, changes: Sequence[SideLevel], width: Decimal) -> BandStep:
    """Apply one frame's changes to ``book`` and return what the band records (P1 to P3).

    - P1: changes collapse per (side, price), last one wins, and every one of them is applied
      to the full book (absolute sizes, 0 removes), in band or not.
    - P2: a change is recorded iff its price is in band(F'), F' being the book after P1.
    - P3: entered = levels of F' in band(F') but not in band(F), excluding recorded changes,
      at their current size.

    Prices are compared in integer micros (exact). Before the book has a base the changes
    are ignored, as in ``apply_changes``, and nothing is returned. ``width`` must be
    positive (``ValueError`` otherwise).
    """
    w = _width_micros(width)
    collapsed: dict[tuple[Side, int], SideLevel] = {}
    for change in changes:
        collapsed[(change.side, to_micros(change.price))] = change  # P1: last one wins
    if not collapsed or not book.has_base:
        return BandStep(changes=(), entered=())
    before = _edges(book, w)
    book.apply_side_levels(collapsed.values())
    after = _edges(book, w)
    recorded = {key: c for key, c in collapsed.items() if _in_band(key[0], key[1], after[key[0]])}
    entered = [
        level
        for side in (Side.BUY, Side.SELL)
        for level in _entered(book, side, before[side], after[side], recorded)
    ]
    return BandStep(
        changes=tuple(recorded[key] for key in sorted(recorded, key=_canonical_key)),
        entered=tuple(entered),
    )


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
    book: TokenBook, bids: Sequence[AnyLevel], asks: Sequence[AnyLevel]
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
