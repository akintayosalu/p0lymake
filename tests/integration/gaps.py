"""Test-only CF13 gap rule (plan docs/plans/phase1-marketdata.md, S14; CF13).

Pure functions over replayed events. For a token T, within one market-data run, T's book
is *valid* from a ``book.snapshot`` for T until the first of: a ``feed.status`` (feed
``clob_market``) naming T with kind ``resync_requested``, ``unsubscribed`` or
``disconnected``; a ``stopped`` or ``started`` status; or a ``local_seq`` discontinuity for
T. Everything else is a gap. ``STARTED`` also resets the ``local_seq`` expectation.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple

from polymake.events import BookDelta, BookSnapshot, FeedStatus, FeedStatusKind
from polymake.events.base import EventBase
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
    """A ``FeedStatusKind`` value, ``"seq_break"`` or ``"open"``."""


def _scan(events: Sequence[EventBase]) -> tuple[dict[str, list[Interval]], list[str]]:
    out: dict[str, list[Interval]] = {}
    begun: dict[str, int] = {}
    last: dict[str, int] = {}
    breaks: list[str] = []

    def close(token: str, idx: int, kind: str) -> None:
        if token in begun:
            out.setdefault(token, []).append(Interval(begun.pop(token), idx, kind))

    for idx, ev in enumerate(events):
        if isinstance(ev, BookSnapshot | BookDelta):
            p = ev.payload
            prev = last.get(p.token_id)
            if prev is not None and p.local_seq != prev + 1:
                breaks.append(f"{p.token_id[:6]}: {prev} -> {p.local_seq}")
                close(p.token_id, idx, "seq_break")
            last[p.token_id] = p.local_seq
            if isinstance(ev, BookSnapshot) and p.token_id not in begun:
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
    """Per book event: is its token inside a valid window? Plus ``local_seq`` breaks."""
    intervals, breaks = _scan(events)
    valid: list[bool] = []
    for idx, ev in enumerate(events):
        if isinstance(ev, BookSnapshot | BookDelta):
            windows = intervals.get(ev.payload.token_id, [])
            valid.append(any(w.start <= idx and (w.end is None or idx < w.end) for w in windows))
    return valid, breaks
