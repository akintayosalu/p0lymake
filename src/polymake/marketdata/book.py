"""Local order book per token and the band functions (pure).

Plans: docs/plans/phase1-marketdata.md step S6 (W-ABS, W-BOOK, W-ORDER) and
docs/plans/phase1-book-storage.md steps M3 and M5 (2.5, P1 to P3; BS20 deleted the drift check).

- ``TokenBook`` holds one token's levels. Every snapshot replaces the whole book (W-BOOK).
  A change sets a level to its **absolute** size and size 0 removes it (W-ABS). Before the
  first snapshot there is no base and changes are ignored.
- ``diff_levels`` counts the (side, price) levels whose sizes differ from a snapshot, or
  returns ``NoBase`` when the book has no base.
- ``restrict`` and ``band_step`` (book-storage plan 2.5, P1 to P3, step M3) give the band of a
  book and one frame's recorded changes and entered levels. Band edges are compared in integer
  micros, so they are exact whatever the decimal context.

No I/O, no clock.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import NamedTuple, TypeAlias

from pydantic import BaseModel, ConfigDict

from polymake.events.book import PriceLevel, SideLevel
from polymake.events.primitives import Side, to_micros

__all__ = [
    "BandLevels",
    "BandStep",
    "NoBase",
    "PriceSize",
    "TokenBook",
    "band_step",
    "diff_levels",
    "restrict",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

PriceSize: TypeAlias = tuple[Decimal, Decimal]
"""One ``(price, size)`` level as returned by ``TokenBook.levels()``."""


class NoBase(BaseModel):
    """No snapshot has been applied yet, so there is nothing to compare."""

    model_config = _FROZEN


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

    def apply_side_levels(self, changes: Iterable[SideLevel]) -> NoBase | None:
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


# --- band functions (book-storage plan 2.5, P1 to P3) -------------------------------------


class BandLevels(NamedTuple):
    """``restrict(F)``: each side limited to its band, in ``BandSnapshotPayload`` order."""

    bids: tuple[PriceLevel, ...]
    """Ascending by price (best last)."""
    asks: tuple[PriceLevel, ...]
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


def _restrict_side(side: Side, levels: Sequence[PriceSize], width: int) -> tuple[PriceLevel, ...]:
    if not levels:
        return ()
    edge = _edge(side, levels[-1][0], width)  # levels() puts the best last
    return tuple(
        PriceLevel(price=price, size=size)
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
    are ignored, as in ``apply_side_levels``, and nothing is returned. ``width`` must be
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
