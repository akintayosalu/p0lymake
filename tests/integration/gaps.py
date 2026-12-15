"""Test-only CF21 gap rule over band events (plan docs/plans/phase1-book-storage.md, 2.5 and M5).

Pure functions over a replayed timeline. For a token T and run R, T's recorded band book is
*valid* from a ``book.band_snapshot`` of T in R until the first of:

- a ``feed.status`` naming T with ``resync_requested`` (any reason, ``seq_gap`` included),
  ``unsubscribed`` or ``disconnected``;
- a ``stopped`` or ``started`` status (run-wide);
- a band event of T with another ``run_id``;
- a ``local_seq`` discontinuity among T's recorded band events in R.

Everything else is a gap. Exchange sequence numbers are not used: stored ``exchange_seq``
values have holes from out-of-band changes (CF21).

The timeline is built by ``merge_timeline``: band events come from ``read_book`` and
everything else from ``replay``; they are merged by ``ts`` and, at equal ``ts``, the replayed
events (``feed.status`` among them) come first.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import NamedTuple
from uuid import UUID

from polymake.events import FeedStatus, FeedStatusKind
from polymake.events.base import EventBase
from polymake.events.book import BandDelta, BandSnapshot
from polymake.events.feed import FeedName

_PER_TOKEN = (
    FeedStatusKind.RESYNC_REQUESTED,
    FeedStatusKind.UNSUBSCRIBED,
    FeedStatusKind.DISCONNECTED,
)
_RUN_WIDE = (FeedStatusKind.STARTED, FeedStatusKind.STOPPED)


class Interval(NamedTuple):
    """Valid window as indices into the event list: ``start`` is the snapshot, ``end`` the
    terminating event (exclusive), or ``None`` if still valid at the end of the list."""

    start: int
    end: int | None
    end_kind: str
    """A ``FeedStatusKind`` value, ``"seq_break"``, ``"run_change"`` or ``"open"``."""


def merge_timeline(replayed: Sequence[EventBase], band: Iterable[EventBase]) -> list[EventBase]:
    """``replay`` output and ``read_book`` output merged by ``ts``; replayed first on a tie."""
    tagged = [(e.ts, 0, i, e) for i, e in enumerate(replayed)]
    tagged += [(e.ts, 1, i, e) for i, e in enumerate(band)]
    tagged.sort(key=lambda row: row[:3])
    return [row[3] for row in tagged]


def _scan(events: Sequence[EventBase]) -> tuple[dict[str, list[Interval]], list[str]]:
    out: dict[str, list[Interval]] = {}
    begun: dict[str, int] = {}
    last: dict[str, tuple[UUID, int]] = {}
    breaks: list[str] = []

    def close(token: str, idx: int, kind: str) -> None:
        if token in begun:
            out.setdefault(token, []).append(Interval(begun.pop(token), idx, kind))

    for idx, ev in enumerate(events):
        if isinstance(ev, BandSnapshot | BandDelta):
            p = ev.payload
            prev = last.get(p.token_id)
            if prev is not None and prev[0] != p.run_id:
                close(p.token_id, idx, "run_change")
            elif prev is not None and p.local_seq != prev[1] + 1:
                breaks.append(f"{p.token_id[:6]}: {prev[1]} -> {p.local_seq}")
                close(p.token_id, idx, "seq_break")
            last[p.token_id] = (p.run_id, p.local_seq)
            if isinstance(ev, BandSnapshot) and p.token_id not in begun:
                begun[p.token_id] = idx
        elif isinstance(ev, FeedStatus) and ev.payload.feed is FeedName.CLOB_MARKET:
            fp = ev.payload
            if fp.kind in _RUN_WIDE:
                for token in list(begun):
                    close(token, idx, fp.kind.value)
                if fp.kind is FeedStatusKind.STARTED:
                    last.clear()
            elif fp.kind in _PER_TOKEN:
                for token in fp.token_ids:
                    close(token, idx, fp.kind.value)
    for token, start in begun.items():
        out.setdefault(token, []).append(Interval(start, None, "open"))
    return out, breaks


def valid_intervals(events: Sequence[EventBase]) -> dict[str, list[Interval]]:
    """The valid windows per token, in event order."""
    return _scan(events)[0]


def gap_validity(events: Sequence[EventBase]) -> tuple[list[bool], list[str]]:
    """Per band event: is its token inside a valid window? Plus ``local_seq`` breaks."""
    intervals, breaks = _scan(events)
    valid: list[bool] = []
    for idx, ev in enumerate(events):
        if isinstance(ev, BandSnapshot | BandDelta):
            windows = intervals.get(ev.payload.token_id, [])
            valid.append(any(w.start <= idx and (w.end is None or idx < w.end) for w in windows))
    return valid, breaks
