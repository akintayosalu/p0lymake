"""CF21 replay edge cases for ``gaps.py`` (plan docs/plans/phase1-book-storage.md, 2.5 and M5).

- A resync ``feed.status`` raised while a frame is processed must sort after that frame's band
  events in a replay merged by ``ts`` (``feed.status`` first on a tie), even with a ``FixedClock``
  where ``clock.now() == received_at``: otherwise a pre-gap snapshot would look valid after the
  resync.
- A band event of a token with another ``run_id`` ends the old run's validity (``run_change``).
"""

from __future__ import annotations

import json
from datetime import timedelta
from uuid import UUID

from polymake.events import FeedStatus, FeedStatusKind
from polymake.events.base import EventBase
from polymake.events.book import BandDelta, BandSnapshot
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.frames import parse_frame
from polymake.marketdata.mapping import SeqCounter
from polymake.marketdata.session import SessionCore
from polymake.marketdata.stats import MarketDataStats
from tests.conftest import T0, FixedClock, make_band_delta, make_band_snapshot
from tests.integration.gaps import gap_validity, merge_timeline, valid_intervals
from tests.marketdata.ws_helpers import HEAT

MARKET = "0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184"
EPOCH = "6f1c2f7a-0a54-4b8e-9d1d-3a1f2c0e7b11"
RUN1, RUN2 = UUID(int=7), UUID(int=8)


def _book(seq: int) -> str:
    return json.dumps(
        {
            "market": MARKET,
            "asset_id": HEAT,
            "timestamp": "1795983219481",
            "hash": "",
            "bids": [{"price": "0.48", "size": "50"}, {"price": "0.49", "size": "100"}],
            "asks": [{"price": "0.51", "size": "100"}],
            "event_type": "book",
            "epoch": EPOCH,
            "seq": seq,
        }
    )


def _change(seq: int) -> str:
    entry = {
        "asset_id": HEAT,
        "price": "0.48",
        "size": "7",
        "side": "BUY",
        "hash": "",
        "best_bid": "0.49",
        "best_ask": "0.51",
        "epoch": EPOCH,
        "seq": seq,
    }
    return json.dumps(
        {
            "market": MARKET,
            "price_changes": [entry],
            "timestamp": "1795983222229",
            "event_type": "price_change",
        }
    )


def _timeline(events: list[EventBase]) -> list[EventBase]:
    """What a replay sees: ``feed.status`` from ``replay`` merged with band events by ``ts``."""
    band = [e for e in events if isinstance(e, BandSnapshot | BandDelta)]
    rest = [e for e in events if not isinstance(e, BandSnapshot | BandDelta)]
    return merge_timeline(rest, band)


def test_a_book_then_a_gap_in_the_same_batch_is_not_valid_after_the_resync() -> None:
    clock = FixedClock(T0)
    core = SessionCore(
        0,
        RUN1,
        MarketDataConfig(),
        SeqCounter(),
        clock,
        tokens=[HEAT],
        stats=MarketDataStats(started_at=T0),
    )
    events: list[EventBase] = list(core.on_connected("s0.c1").publish)
    received = T0 + timedelta(seconds=1)
    clock.set(received)
    # One batch: the book (cursor 1000), then an entry that skips to 1002 (a gap).
    msgs = [*parse_frame(_book(1000)), *parse_frame(_change(1002))]
    events.extend(core.on_frame(msgs, received_at=received).publish)

    snapshot = next(e for e in events if isinstance(e, BandSnapshot))
    status = next(
        e
        for e in events
        if isinstance(e, FeedStatus) and e.payload.kind is FeedStatusKind.RESYNC_REQUESTED
    )
    assert snapshot.ts == received
    assert status.ts > snapshot.ts  # strictly after, so the merge cannot order it first

    timeline = _timeline(events)
    (interval,) = valid_intervals(timeline)[HEAT]
    assert interval.end_kind == "resync_requested"  # not left open after the resync
    assert gap_validity(timeline)[1] == []


def test_merge_timeline_puts_status_first_on_a_tie() -> None:
    """The rule the test above relies on: a tie goes to the replayed ``feed.status``."""
    snap = make_band_snapshot(token_id=HEAT, run_id=RUN1, ts=T0)
    clock = FixedClock(T0)
    core = SessionCore(
        0,
        RUN1,
        MarketDataConfig(),
        SeqCounter(),
        clock,
        tokens=[HEAT],
        stats=MarketDataStats(started_at=T0),
    )
    (connected,) = core.on_connected("s0.c1").publish
    assert connected.ts == snap.ts
    assert merge_timeline([connected], [snap]) == [connected, snap]


def test_a_band_event_of_a_new_run_ends_the_old_run_validity() -> None:
    events: list[EventBase] = [
        make_band_snapshot(token_id=HEAT, run_id=RUN1, local_seq=1, ts=T0),
        make_band_delta(token_id=HEAT, run_id=RUN1, local_seq=2, ts=T0 + timedelta(seconds=1)),
        # No STARTED, DISCONNECTED or STOPPED between: only the run id changes.
        make_band_delta(token_id=HEAT, run_id=RUN2, local_seq=1, ts=T0 + timedelta(seconds=2)),
        make_band_snapshot(token_id=HEAT, run_id=RUN2, local_seq=2, ts=T0 + timedelta(seconds=3)),
    ]
    first, second = valid_intervals(events)[HEAT]
    assert (first.start, first.end, first.end_kind) == (0, 2, "run_change")
    assert (second.start, second.end, second.end_kind) == (3, None, "open")
    valid, breaks = gap_validity(events)
    assert breaks == []  # a new run restarting at 1 is a boundary, not a discontinuity
    assert valid == [True, True, False, True]
