"""M5a: the session core publishes band events (plan docs/plans/phase1-book-storage.md, M5).

Covers M5 acceptance criteria 1 to 10 (criteria 18 to 20 live in ``test_connection.py``,
``tests/integration/`` and ``tests/runner/``). The OQ15 tests at the end are M5b (a late
unsequenced book does not replace a sequenced one).

Frames are NEX-shaped (F11): real fixture frames, or frames built here in the documented shape
with ``epoch``/``seq``. Criterion 2 runs on a synthetic variant of ``session_nba_ml.jsonl``
(``epoch``/``seq`` added in test code, see ``tests/fixtures/README.md``) and on the real
post-cutover ``nex_session.jsonl`` (F1).

Interface assumed (the plan names these but not their exact shape):

- ``SessionCore(..., records_book: Callable[[str], bool] = <all tokens>)``, keyword-only.
- ``on_frame(msgs, *, received_at: datetime)``; event ``ts`` is ``received_at`` (BS6).
- ``on_overflow(tokens: frozenset[str] | None)``.
- Counters ``out_of_band``, ``awaiting_delta``, ``snapshot_unchanged``, ``book_not_recorded``,
  ``duplicate_entry`` and ``unsequenced_entry`` are read with ``counter()``: a plain ``int``
  attribute of ``MarketDataStats`` or, failing that, a key of ``dropped_by_reason`` (the runner
  plan R2 lists them under "md_dropped"). ``mirror_ok``/``mirror_violation`` are read with
  ``total()``: an ``int`` or a per-class dict, summed (the class key is not asserted).
- A frame entry is *sequenced* iff it has a ``seq`` and an ``epoch``; anything else is
  unsequenced (BS19). That is this file's reading of "seq None means unsequenced whatever the
  epoch" and of "decide what a ``seq`` with no ``epoch`` means".
- The 10 minute snapshot refresh (BS7) is measured from the last *recorded* snapshot of the
  token; "band differs" compares with the token's current band (after deltas), which BR4
  requires.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import pytest

from polymake.events import (
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
    Side,
    TradeObserved,
    dump_event,
    parse_event,
)
from polymake.events.base import EventBase
from polymake.events.book import (
    BandBook,
    BandDelta,
    BandDeltaPayload,
    BandSnapshot,
    BandSnapshotPayload,
    PriceLevel,
    SideLevel,
)
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.frames import parse_frame
from polymake.marketdata.mapping import SeqCounter
from polymake.marketdata.protocol import subscribe_frames, unsubscribe_frames
from polymake.marketdata.session import Actions, SessionCore
from polymake.marketdata.stats import MarketDataStats

from ..conftest import T0, FixedClock
from . import ws_helpers as h

A, B = h.HEAT, h.CAVS
C = "7" * 20  # a token of another market, in the same core
MARKET = "0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184"
MARKET_C = "0xc0c0c0"
RUN1, RUN2 = UUID(int=7), UUID(int=8)
CONN = "s0.c1"
EP_P = "6f1c2f7a-0a54-4b8e-9d1d-3a1f2c0e7b11"
EP_Q = "0b7d4c9e-52f8-4c2a-8a77-91e0d5c3a4f2"
MS = 1795983222229
W = Decimal("0.05")
US = timedelta(microseconds=1)
K = FeedStatusKind
D = Decimal

# The section 4 books (market not negRisk; A is recorded, B is derived).
A_BIDS = (("0.40", "500"), ("0.44", "300"), ("0.48", "200"), ("0.50", "100"))
A_ASKS = (("0.52", "150"), ("0.55", "100"), ("0.60", "400"))
B_BIDS = (("0.40", "400"), ("0.45", "100"), ("0.48", "150"))
B_ASKS = (("0.50", "100"), ("0.52", "200"), ("0.56", "300"), ("0.60", "500"))


def sec(n: float) -> timedelta:
    return timedelta(seconds=n)


# --- frame builders (NEX shape, F11) --------------------------------------------------------


def book_text(
    token: str,
    bids: Sequence[tuple[str, str]],
    asks: Sequence[tuple[str, str]],
    *,
    seq: int | None = None,
    epoch: str | None = None,
    market: str = MARKET,
    ms: int = MS,
) -> str:
    obj: dict[str, Any] = {
        "market": market,
        "asset_id": token,
        "timestamp": str(ms),
        "hash": "",
        "bids": [{"price": p, "size": s} for p, s in bids],
        "asks": [{"price": p, "size": s} for p, s in asks],
        "event_type": "book",
    }
    if epoch is not None:
        obj["epoch"] = epoch
    if seq is not None:
        obj["seq"] = seq
    return json.dumps(obj)


def entry(
    token: str,
    side: str,
    price: str,
    size: str,
    *,
    seq: int | None,
    best_bid: str,
    best_ask: str,
    epoch: str | None = EP_P,
) -> dict[str, Any]:
    e: dict[str, Any] = {
        "asset_id": token,
        "price": price,
        "size": size,
        "side": side,
        "hash": "",
        "best_bid": best_bid,
        "best_ask": best_ask,
    }
    if epoch is not None:
        e["epoch"] = epoch
    if seq is not None:
        e["seq"] = seq
    return e


def change_text(*entries: dict[str, Any], market: str = MARKET, ms: int = MS) -> str:
    return json.dumps(
        {
            "market": market,
            "price_changes": list(entries),
            "timestamp": str(ms),
            "event_type": "price_change",
        }
    )


def _one_minus(value: str) -> str:
    return str(D(1) - D(value))


def pair(
    seq: int | None,
    side: str,
    price: str,
    size: str,
    *,
    a_bid: str,
    a_ask: str,
    epoch: str | None = EP_P,
) -> list[dict[str, Any]]:
    """A's change and its mirror on B (1 - p, opposite side, same size, best prices mirrored)."""
    other = "SELL" if side == "BUY" else "BUY"
    return [
        entry(A, side, price, size, seq=seq, best_bid=a_bid, best_ask=a_ask, epoch=epoch),
        entry(
            B,
            other,
            _one_minus(price),
            size,
            seq=seq,
            best_bid=_one_minus(a_ask),
            best_ask=_one_minus(a_bid),
            epoch=epoch,
        ),
    ]


def trade_text(token: str) -> str:
    obj = h.obj(h.trade_frame())
    obj["asset_id"] = token
    obj["market"] = MARKET
    return json.dumps(obj)


# --- expected events (built independently of the session) ----------------------------------


def _levels(rows: Iterable[tuple[str, str]]) -> tuple[PriceLevel, ...]:
    return tuple(PriceLevel(price=D(p), size=D(s)) for p, s in rows)


def _side_levels(rows: Iterable[tuple[str, str, str]]) -> tuple[SideLevel, ...]:
    return tuple(SideLevel(side=Side(s), price=D(p), size=D(z)) for s, p, z in rows)


def exp_snapshot(
    at: datetime,
    local_seq: int,
    bids: Sequence[tuple[str, str]],
    asks: Sequence[tuple[str, str]],
    *,
    seq: int | None,
    epoch: str | None = EP_P,
    token: str = A,
    run: UUID = RUN1,
    market: str = MARKET,
    ms: int = MS,
) -> BandSnapshot:
    """``bids`` ascending and ``asks`` descending, exactly as published (OQ13)."""
    return BandSnapshot.create(
        at,
        BandSnapshotPayload(
            token_id=token,
            condition_id=market,
            run_id=run,
            local_seq=local_seq,
            exchange_timestamp_ms=ms,
            exchange_epoch=epoch if seq is not None else None,
            exchange_seq=seq,
            band_width=W,
            bids=_levels(bids),
            asks=_levels(asks),
        ),
    )


def exp_delta(
    at: datetime,
    local_seq: int,
    changes: Sequence[tuple[str, str, str]],
    entered: Sequence[tuple[str, str, str]] = (),
    *,
    seq: int | None,
    best_bid: str,
    best_ask: str,
    epoch: str | None = EP_P,
    token: str = A,
    run: UUID = RUN1,
    ms: int = MS,
) -> BandDelta:
    return BandDelta.create(
        at,
        BandDeltaPayload(
            token_id=token,
            condition_id=MARKET,
            run_id=run,
            local_seq=local_seq,
            exchange_timestamp_ms=ms,
            exchange_epoch=epoch if seq is not None else None,
            exchange_seq=seq,
            best_bid=D(best_bid),
            best_ask=D(best_ask),
            changes=_side_levels(changes),
            entered=_side_levels(entered),
        ),
    )


# --- counters -------------------------------------------------------------------------------


def counter(stats: MarketDataStats, name: str) -> int:
    """A band counter: an ``int`` field of the stats, else a ``dropped_by_reason`` key."""
    value: Any = getattr(stats, name, None)
    if isinstance(value, int):
        return value
    return stats.dropped_by_reason.get(name, 0)


def total(stats: MarketDataStats, name: str) -> int:
    """``mirror_ok``/``mirror_violation``: an ``int``, or a dict by ``neg_risk`` class."""
    value: Any = getattr(stats, name)
    if isinstance(value, int):
        return value
    return sum(cast("dict[str, int]", value).values())


# --- rig ------------------------------------------------------------------------------------


@dataclass
class Rig:
    core: SessionCore
    clock: FixedClock
    stats: MarketDataStats
    cfg: MarketDataConfig
    events: list[EventBase] = field(default_factory=lambda: list[EventBase]())
    sent: list[str] = field(default_factory=lambda: list[str]())

    def take(self, actions: Actions) -> Actions:
        self.events.extend(actions.publish)
        self.sent.extend(actions.send)
        return actions

    def connect(self, at: datetime = T0, conn: str = CONN) -> Actions:
        self.clock.set(at)
        return self.take(self.core.on_connected(conn))

    def frame(self, *texts: str, at: datetime) -> Actions:
        """Parse and feed one batch of frames, received (and clocked) at ``at``."""
        self.clock.set(at)
        msgs = [m for text in texts for m in parse_frame(text)]
        return self.take(self.core.on_frame(msgs, received_at=at))

    def overflow(self, tokens: frozenset[str] | None, at: datetime) -> Actions:
        self.clock.set(at)
        return self.take(self.core.on_overflow(tokens))

    def disconnect(self, at: datetime) -> Actions:
        self.clock.set(at)
        return self.take(self.core.on_disconnected(FeedReason.SERVER_CLOSE, "1006"))

    def band(self, token: str | None = None) -> list[BandSnapshot | BandDelta]:
        return [
            e
            for e in self.events
            if isinstance(e, BandSnapshot | BandDelta)
            and (token is None or e.payload.token_id == token)
        ]

    def resyncs(self) -> list[FeedStatusPayload]:
        return [
            e.payload
            for e in self.events
            if isinstance(e, FeedStatus) and e.payload.kind is K.RESYNC_REQUESTED
        ]


def make_rig(
    *,
    tokens: Iterable[str] = (A, B),
    records_book: Callable[[str], bool] | None = None,
    run_id: UUID = RUN1,
    cfg: MarketDataConfig | None = None,
    seq: SeqCounter | None = None,
) -> Rig:
    the_cfg = cfg or MarketDataConfig()
    clock = FixedClock(T0)
    stats = MarketDataStats(started_at=T0)
    kwargs: dict[str, Any] = {} if records_book is None else {"records_book": records_book}
    core = SessionCore(
        0, run_id, the_cfg, seq or SeqCounter(), clock, tokens=tokens, stats=stats, **kwargs
    )
    return Rig(core=core, clock=clock, stats=stats, cfg=the_cfg)


def a_only(token: str) -> bool:
    return token == A


def section4(*, cursor_seq: int = 1000) -> Rig:
    """A recorded, B derived; both books arrive sequenced at ``(P, cursor_seq)`` at T0 + 1 s."""
    rig = make_rig(records_book=a_only)
    rig.connect(T0)
    rig.frame(
        book_text(A, A_BIDS, A_ASKS, seq=cursor_seq, epoch=EP_P),
        book_text(B, B_BIDS, B_ASKS, seq=cursor_seq, epoch=EP_P),
        at=T0 + sec(1),
    )
    return rig


T1, T2, T3, T4, T5, T6 = (T0 + sec(n) for n in (2, 3, 4, 5, 6, 7))


# =============================================================================================
# Criterion 1: the unsequenced subscribe reply, cursors ("", 0), the first sequenced entry
# =============================================================================================


def test_c1_unsequenced_reply_gives_snapshots_without_exchange_seq() -> None:
    rig = make_rig()  # default records_book: every token
    rig.connect(T0)
    actions = rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T0 + sec(1))
    assert list(actions.publish) == [
        exp_snapshot(
            T0 + sec(1), 1, [("0.48", "200"), ("0.5", "100")], [("0.55", "100"), ("0.52", "150")],
            seq=None, token=A,
        ),
        exp_snapshot(
            T0 + sec(1), 1, [("0.45", "100"), ("0.48", "150")], [("0.52", "200"), ("0.5", "100")],
            seq=None, token=B,
        ),
    ]  # fmt: skip
    for e in actions.publish:
        assert isinstance(e, BandSnapshot)
        assert e.payload.exchange_seq is None and e.payload.exchange_epoch is None
        assert e.ts == T0 + sec(1)  # receive time (BS6)
    assert not rig.core.is_awaiting(A) and not rig.core.is_awaiting(B)


def test_c1_first_sequenced_entry_after_the_unsequenced_reply_is_adopted() -> None:
    rig = make_rig(records_book=a_only)
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T0 + sec(1))
    # The cursor is ("", 0): seq 5000 is neither cursor + 1 nor a duplicate, and is adopted.
    actions = rig.frame(
        change_text(*pair(5000, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T1
    )
    assert rig.resyncs() == []
    assert list(actions.publish) == [
        exp_delta(T1, 2, [("BUY", "0.48", "250")], seq=5000, best_bid="0.5", best_ask="0.52")
    ]
    # From now on the gate is strict: 5001 applies, 5003 is a gap.
    rig.frame(change_text(*pair(5001, "BUY", "0.48", "251", a_bid="0.5", a_ask="0.52")), at=T2)
    assert rig.resyncs() == []
    rig.frame(change_text(*pair(5003, "BUY", "0.48", "252", a_bid="0.5", a_ask="0.52")), at=T3)
    (p,) = rig.resyncs()
    assert (p.reason, p.detail) == (FeedReason.SEQ_GAP, "gap")


def test_c1_a_sequenced_book_sets_the_cursor() -> None:
    rig = section4(cursor_seq=1000)
    (snap,) = rig.band()
    assert isinstance(snap, BandSnapshot)
    assert (snap.payload.exchange_epoch, snap.payload.exchange_seq) == (EP_P, 1000)
    rig.frame(change_text(*pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T1)
    assert rig.resyncs() == []
    assert len(rig.band()) == 2
    rig.frame(change_text(*pair(1003, "BUY", "0.48", "260", a_bid="0.5", a_ask="0.52")), at=T2)
    assert [p.detail for p in rig.resyncs()] == ["gap"]


@pytest.mark.parametrize("seq", [1000, 999, 1])
def test_c1_seq_at_or_below_the_cursor_is_a_duplicate(seq: int) -> None:
    rig = section4(cursor_seq=1000)
    before = counter(rig.stats, "duplicate_entry")
    actions = rig.frame(
        change_text(*pair(seq, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T1
    )
    assert actions.publish == () and actions.send == ()
    assert counter(rig.stats, "duplicate_entry") == before + 2  # one per token entry
    assert rig.resyncs() == []


# =============================================================================================
# Criterion 3: section 4 of the plan, for A and B
# =============================================================================================


def test_c3_section4_walkthrough() -> None:
    rig = section4()
    s1 = exp_snapshot(
        T0 + sec(1), 1, [("0.48", "200"), ("0.5", "100")], [("0.55", "100"), ("0.52", "150")],
        seq=1000,
    )  # fmt: skip
    assert rig.band() == [s1]  # B's snapshot is applied, not recorded

    # Frame 1: two mirrored pairs (seq 1001 in band, 1002 out of band).
    f1 = change_text(
        *pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52"),
        *pair(1002, "BUY", "0.40", "650", a_bid="0.5", a_ask="0.52"),
    )
    a1 = rig.frame(f1, at=T1)
    assert list(a1.publish) == [
        exp_delta(T1, 2, [("BUY", "0.48", "250")], seq=1002, best_bid="0.5", best_ask="0.52")
    ]
    assert total(rig.stats, "mirror_ok") == 2 and total(rig.stats, "mirror_violation") == 0

    # Frame 2: A BUY 0.50 -> 0; the band floor falls to 0.43 and 0.44 x 300 enters.
    f2 = change_text(*pair(1003, "BUY", "0.50", "0", a_bid="0.48", a_ask="0.52"))
    a2 = rig.frame(f2, at=T2)
    assert list(a2.publish) == [
        exp_delta(
            T2, 3, [("BUY", "0.5", "0")], [("BUY", "0.44", "300")],
            seq=1003, best_bid="0.48", best_ask="0.52",
        )
    ]  # fmt: skip
    assert total(rig.stats, "mirror_ok") == 3

    # Replaying A gives restrict(F'): bids 0.44 x 300, 0.48 x 250.
    fold = BandBook()
    for e in rig.band():
        fold.apply(e)
    assert fold.bids() == _levels([("0.44", "300"), ("0.48", "250")])
    assert fold.asks() == _levels([("0.55", "100"), ("0.52", "150")])

    # A trade on B is published as printed, with no band rows and no mirroring.
    a3 = rig.frame(trade_text(B), at=T3)
    (trade,) = a3.publish
    assert isinstance(trade, TradeObserved)
    assert trade.payload.token_id == B and trade.ts == T3
    assert len(rig.band()) == 3

    # A frame repeating seq 1003 is ignored: nothing is published, +2 duplicate_entry.
    dup_before = counter(rig.stats, "duplicate_entry")
    dup = rig.frame(f2, at=T4)
    assert (dup.publish, dup.send) == ((), ())
    assert counter(rig.stats, "duplicate_entry") == dup_before + 2

    # Frame 3: seq 1004 is out of band for A. Nothing is published; the cursor moves.
    oob_before = counter(rig.stats, "out_of_band")
    f3 = change_text(*pair(1004, "BUY", "0.40", "700", a_bid="0.48", a_ask="0.52"))
    a4 = rig.frame(f3, at=T4 + sec(0.5))
    assert (a4.publish, a4.send) == ((), ())
    assert counter(rig.stats, "out_of_band") >= oob_before + 1
    assert len(rig.band()) == 3

    # Sequence gap: seq 1006 after cursor 1004.
    gap_text = change_text(*pair(1006, "BUY", "0.48", "300", a_bid="0.48", a_ask="0.52"))
    gap = rig.frame(gap_text, at=T5)
    (status,) = gap.publish
    assert isinstance(status, FeedStatus)
    assert status.payload.kind is K.RESYNC_REQUESTED
    assert status.payload.token_ids == tuple(sorted((A, B)))
    assert status.payload.reason is FeedReason.SEQ_GAP
    assert status.payload.detail == "gap"
    assert status.payload.connection_id == CONN
    assert status.payload.run_id == RUN1
    assert gap.send == (
        *unsubscribe_frames(sorted((A, B)), rig.cfg),
        *subscribe_frames(sorted((A, B)), rig.cfg),
    )
    assert rig.stats.resyncs_by_reason.get("seq_gap", 0) == 1
    assert rig.core.is_awaiting(A) and rig.core.is_awaiting(B)

    # Entries for the awaiting tokens are dropped until their books arrive.
    dropped = rig.frame(
        change_text(*pair(1007, "BUY", "0.48", "310", a_bid="0.48", a_ask="0.52")),
        at=T5 + sec(0.5),
    )
    assert (dropped.publish, dropped.send) == ((), ())
    assert counter(rig.stats, "awaiting_delta") >= 1
    assert len(rig.resyncs()) == 1

    # The unsequenced reply: A is recorded, B is applied without being recorded.
    reply = rig.frame(
        book_text(
            A, [("0.40", "700"), ("0.44", "320"), ("0.48", "250")],
            [("0.52", "150"), ("0.55", "100"), ("0.60", "400")],
        ),
        book_text(
            B, [("0.40", "400"), ("0.45", "100"), ("0.48", "150")],
            [("0.52", "250"), ("0.56", "320"), ("0.60", "700")],
        ),
        at=T6,
    )  # fmt: skip
    assert list(reply.publish) == [
        exp_snapshot(
            T6, 4, [("0.44", "320"), ("0.48", "250")], [("0.55", "100"), ("0.52", "150")],
            seq=None,
        )
    ]  # fmt: skip
    assert not rig.core.is_awaiting(A) and not rig.core.is_awaiting(B)

    # The next entry (seq 1020) is adopted (F11).
    after = rig.frame(
        change_text(*pair(1020, "BUY", "0.48", "260", a_bid="0.48", a_ask="0.52")), at=T6 + sec(1)
    )
    assert list(after.publish) == [
        exp_delta(
            T6 + sec(1), 5, [("BUY", "0.48", "260")], seq=1020, best_bid="0.48", best_ask="0.52"
        )
    ]
    assert len(rig.resyncs()) == 1


def test_c3_a_gap_resyncs_only_the_tokens_of_the_gap() -> None:
    rig = make_rig(tokens=(A, B, C), records_book=lambda t: t != B)
    rig.connect(T0)
    rig.frame(
        book_text(A, A_BIDS, A_ASKS, seq=1000, epoch=EP_P),
        book_text(B, B_BIDS, B_ASKS, seq=1000, epoch=EP_P),
        book_text(C, A_BIDS, A_ASKS, seq=50, epoch=EP_Q, market=MARKET_C),
        at=T0 + sec(1),
    )
    actions = rig.frame(
        change_text(*pair(1002, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T1
    )
    (p,) = rig.resyncs()
    assert p.token_ids == tuple(sorted((A, B)))
    assert actions.send == (
        *unsubscribe_frames(sorted((A, B)), rig.cfg),
        *subscribe_frames(sorted((A, B)), rig.cfg),
    )
    assert C not in "".join(actions.send)
    assert not rig.core.is_awaiting(C)


def test_c3_a_gap_inside_one_frame_applies_the_earlier_entries_then_resyncs() -> None:
    rig = make_rig(tokens=(A,))
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS, seq=1000, epoch=EP_P), at=T0 + sec(1))
    entries = [
        entry(A, "BUY", "0.48", "250", seq=1001, best_bid="0.5", best_ask="0.52"),
        entry(A, "BUY", "0.48", "260", seq=1002, best_bid="0.5", best_ask="0.52"),
        entry(A, "BUY", "0.48", "270", seq=1004, best_bid="0.5", best_ask="0.52"),
        entry(A, "BUY", "0.48", "280", seq=1005, best_bid="0.5", best_ask="0.52"),
    ]
    actions = rig.frame(change_text(*entries), at=T1)
    delta, status = actions.publish
    # P1: the applied entries collapse (last wins); P4: the last applied entry's sequence.
    assert delta == exp_delta(
        T1, 2, [("BUY", "0.48", "260")], seq=1002, best_bid="0.5", best_ask="0.52", ms=MS
    )
    assert isinstance(status, FeedStatus)
    assert (status.payload.reason, status.payload.detail) == (FeedReason.SEQ_GAP, "gap")
    assert status.payload.token_ids == (A,)
    assert rig.core.is_awaiting(A)


def test_c3_a_frame_with_only_out_of_band_changes_uses_no_local_seq() -> None:
    """P4: nothing recorded means nothing published and no ``local_seq`` consumed."""
    rig = section4()
    rig.frame(change_text(*pair(1001, "BUY", "0.40", "650", a_bid="0.5", a_ask="0.52")), at=T1)
    assert len(rig.band()) == 1
    rig.frame(change_text(*pair(1002, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T2)
    assert [e.payload.local_seq for e in rig.band()] == [1, 2]


# =============================================================================================
# Criterion 4: epoch change
# =============================================================================================


@pytest.mark.parametrize("seq", [1001, 1, 5000])
def test_c4_epoch_change_with_the_cursor_set_is_a_seq_gap(seq: int) -> None:
    rig = section4()
    actions = rig.frame(
        change_text(*pair(seq, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52", epoch=EP_Q)),
        at=T1,
    )
    (p,) = rig.resyncs()
    assert (p.reason, p.detail) == (FeedReason.SEQ_GAP, "epoch")
    assert p.token_ids == tuple(sorted((A, B)))
    assert not [e for e in actions.publish if isinstance(e, BandDelta)]
    assert rig.core.is_awaiting(A)


def test_c4_a_book_in_a_new_epoch_replaces_the_book_and_sets_the_cursor() -> None:
    rig = section4()
    rig.frame(
        book_text(A, A_BIDS, A_ASKS, seq=7, epoch=EP_Q),
        book_text(B, B_BIDS, B_ASKS, seq=7, epoch=EP_Q),
        at=T1,
    )
    assert rig.resyncs() == []
    rig.frame(
        change_text(*pair(8, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52", epoch=EP_Q)), at=T2
    )
    assert rig.resyncs() == []
    assert rig.band()[-1].payload.exchange_epoch == EP_Q


# =============================================================================================
# Criterion 5 and the M4 review additions: unsequenced entries (BS19, OQ12)
# =============================================================================================


def test_c5_unsequenced_entry_without_a_cursor_is_applied() -> None:
    rig = make_rig(records_book=a_only)
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T0 + sec(1))
    before = counter(rig.stats, "unsequenced_entry")
    actions = rig.frame(
        change_text(*pair(None, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52", epoch=None)),
        at=T1,
    )
    assert list(actions.publish) == [
        exp_delta(T1, 2, [("BUY", "0.48", "250")], seq=None, best_bid="0.5", best_ask="0.52")
    ]
    assert counter(rig.stats, "unsequenced_entry") == before + 2  # A's and B's entry
    assert rig.resyncs() == []


@pytest.mark.parametrize(
    ("seq", "epoch"),
    [(None, None), (None, EP_P), (1001, None)],
    ids=["neither", "epoch-without-seq", "seq-without-epoch"],
)
def test_c5_unsequenced_entry_with_a_cursor_is_a_seq_gap(
    seq: int | None, epoch: str | None
) -> None:
    rig = section4()
    actions = rig.frame(
        change_text(*pair(seq, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52", epoch=epoch)),
        at=T1,
    )
    (p,) = rig.resyncs()
    assert (p.reason, p.detail) == (FeedReason.SEQ_GAP, "unsequenced")
    assert p.token_ids == tuple(sorted((A, B)))
    assert not [e for e in actions.publish if isinstance(e, BandDelta)]


@pytest.mark.parametrize(
    ("seq", "epoch"),
    [(None, EP_P), (1001, None)],
    ids=["epoch-without-seq", "seq-without-epoch"],
)
def test_c5_half_sequenced_entry_without_a_cursor_is_unsequenced_and_never_invalid(
    seq: int | None, epoch: str | None
) -> None:
    """``seq`` None is unsequenced whatever the epoch, and a ``seq`` with no ``epoch`` is
    treated the same way, so the payload's both-or-neither rule can never fail in the core."""
    rig = make_rig(records_book=a_only)
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T0 + sec(1))
    actions = rig.frame(
        change_text(*pair(seq, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52", epoch=epoch)),
        at=T1,
    )
    (delta,) = actions.publish
    assert isinstance(delta, BandDelta)
    assert delta.payload.exchange_seq is None and delta.payload.exchange_epoch is None
    assert counter(rig.stats, "unsequenced_entry") >= 1
    assert rig.resyncs() == []
    # No cursor was set: the first fully sequenced entry is still adopted.
    rig.frame(change_text(*pair(900, "BUY", "0.48", "251", a_bid="0.5", a_ask="0.52")), at=T2)
    assert rig.resyncs() == []
    assert rig.band()[-1].payload.exchange_seq == 900


@pytest.mark.parametrize(
    ("seq", "epoch"),
    [(None, EP_P), (1000, None), (None, None)],
    ids=["epoch-without-seq", "seq-without-epoch", "neither"],
)
def test_c5_half_sequenced_book_gives_an_unsequenced_snapshot_and_leaves_the_cursor_unset(
    seq: int | None, epoch: str | None
) -> None:
    rig = make_rig(records_book=a_only)
    rig.connect(T0)
    actions = rig.frame(
        book_text(A, A_BIDS, A_ASKS, seq=seq, epoch=epoch), book_text(B, B_BIDS, B_ASKS), at=T1
    )
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot)
    assert snap.payload.exchange_seq is None and snap.payload.exchange_epoch is None
    rig.frame(change_text(*pair(4242, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T2)
    assert rig.resyncs() == []  # adopted, not a gap


# =============================================================================================
# Criterion 6: the snapshot rule (BS7)
# =============================================================================================

BOOK_BIDS = [("0.48", "50"), ("0.49", "100")]
BOOK_ASKS = [("0.51", "100")]


def one_token_rig(**kw: Any) -> Rig:
    rig = make_rig(tokens=(A,), **kw)
    rig.connect(T0)
    return rig


def test_c6_unchanged_book_is_skipped_for_ten_minutes_then_recorded() -> None:
    rig = one_token_rig()
    t_rec = T0 + sec(1)
    first = rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=t_rec)
    assert [e.payload.local_seq for e in first.publish if isinstance(e, BandSnapshot)] == [1]
    assert counter(rig.stats, "snapshot_unchanged") == 0

    for age in (sec(1), timedelta(minutes=5), timedelta(minutes=10) - US):
        skipped = rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=t_rec + age)
        assert skipped.publish == ()
    assert counter(rig.stats, "snapshot_unchanged") == 3
    assert not rig.core.is_awaiting(A)  # still applied

    at_ten = rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=t_rec + timedelta(minutes=10))
    (snap,) = at_ten.publish
    assert isinstance(snap, BandSnapshot) and snap.payload.local_seq == 2

    # The refresh clock restarts from the snapshot just recorded.
    assert (
        rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=t_rec + timedelta(minutes=15)).publish
        == ()
    )
    again = rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=t_rec + timedelta(minutes=20))
    assert [e.payload.local_seq for e in again.publish if isinstance(e, BandSnapshot)] == [3]


def test_c6_a_differing_band_is_recorded_at_once() -> None:
    rig = one_token_rig()
    rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=T0 + sec(1))
    actions = rig.frame(book_text(A, [("0.48", "50"), ("0.49", "120")], BOOK_ASKS), at=T0 + sec(2))
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot) and snap.payload.local_seq == 2
    assert snap.payload.bids == _levels([("0.48", "50"), ("0.49", "120")])


def test_c6_a_change_outside_the_band_does_not_count_as_a_difference() -> None:
    rig = one_token_rig()
    rig.frame(book_text(A, [("0.20", "5"), *BOOK_BIDS], BOOK_ASKS), at=T0 + sec(1))
    actions = rig.frame(book_text(A, [("0.20", "99"), *BOOK_BIDS], BOOK_ASKS), at=T0 + sec(2))
    assert actions.publish == ()
    assert counter(rig.stats, "snapshot_unchanged") == 1


def test_c6_a_book_that_differs_from_the_current_band_is_recorded_after_deltas() -> None:
    """Compared with the band as replay holds it (BR4), not with the last snapshot."""
    rig = one_token_rig()
    rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=T0 + sec(1))
    rig.frame(
        change_text(
            entry(A, "BUY", "0.48", "7", seq=None, best_bid="0.49", best_ask="0.51", epoch=None)
        ),
        at=T0 + sec(2),
    )
    assert len(rig.band()) == 2
    actions = rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=T0 + sec(3))
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot) and snap.payload.local_seq == 3
    assert snap.payload.bids == _levels(BOOK_BIDS)


def test_c6_a_token_awaiting_its_book_is_always_recorded() -> None:
    rig = one_token_rig()
    rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=T0 + sec(1))
    rig.overflow(frozenset({A}), T0 + sec(2))
    assert rig.core.is_awaiting(A)
    actions = rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=T0 + sec(3))
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot) and snap.payload.local_seq == 2


def test_c6_an_unchanged_sequenced_book_still_sets_the_cursor() -> None:
    rig = one_token_rig()
    rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=T0 + sec(1))
    skipped = rig.frame(
        book_text(A, BOOK_BIDS, BOOK_ASKS, seq=1000, epoch=EP_P), at=T0 + timedelta(minutes=5)
    )
    assert skipped.publish == ()
    ok = rig.frame(
        change_text(entry(A, "BUY", "0.48", "7", seq=1001, best_bid="0.49", best_ask="0.51")),
        at=T0 + timedelta(minutes=5, seconds=1),
    )
    assert rig.resyncs() == []
    (delta,) = ok.publish
    assert isinstance(delta, BandDelta) and delta.payload.exchange_seq == 1001
    rig.frame(
        change_text(entry(A, "BUY", "0.48", "8", seq=1003, best_bid="0.49", best_ask="0.51")),
        at=T0 + timedelta(minutes=5, seconds=2),
    )
    assert [p.detail for p in rig.resyncs()] == ["gap"]


def test_c6_the_refresh_interval_comes_from_the_config() -> None:
    cfg = MarketDataConfig(snapshot_record_interval=timedelta(minutes=2))
    rig = one_token_rig(cfg=cfg)
    rig.frame(book_text(A, BOOK_BIDS, BOOK_ASKS), at=T0 + sec(1))
    assert (
        rig.frame(
            book_text(A, BOOK_BIDS, BOOK_ASKS), at=T0 + sec(1) + timedelta(minutes=2) - US
        ).publish
        == ()
    )
    assert (
        len(
            rig.frame(
                book_text(A, BOOK_BIDS, BOOK_ASKS), at=T0 + sec(1) + timedelta(minutes=2)
            ).publish
        )
        == 1
    )


# --- levels of size 0 are dropped before restrict/snapshot (M4 review) ------------------------


def test_c6_size_zero_levels_are_not_part_of_the_book() -> None:
    rig = one_token_rig()
    actions = rig.frame(
        book_text(
            A,
            [("0.44", "50"), ("0.49", "100"), ("0.50", "0")],
            [("0.51", "0"), ("0.52", "100"), ("0.57", "10")],
        ),
        at=T0 + sec(1),
    )
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot)
    # With the real bests (bid 0.49, ask 0.52) the band is [0.44, 0.49] and [0.52, 0.57].
    assert snap.payload.bids == _levels([("0.44", "50"), ("0.49", "100")])
    assert snap.payload.asks == _levels([("0.57", "10"), ("0.52", "100")])
    assert all(lv.size > 0 for lv in (*snap.payload.bids, *snap.payload.asks))


def test_c6_a_book_of_only_size_zero_levels_gives_an_empty_snapshot() -> None:
    rig = one_token_rig()
    actions = rig.frame(book_text(A, [("0.40", "0")], [("0.60", "0")]), at=T0 + sec(1))
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot)
    assert snap.payload.bids == () and snap.payload.asks == ()


def test_c6_a_one_sided_book_snapshot_limits_the_side_it_has() -> None:
    rig = one_token_rig()
    actions = rig.frame(book_text(A, [], [("0.10", "5"), ("0.90", "5")]), at=T0 + sec(1))
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot)
    assert snap.payload.bids == ()
    assert snap.payload.asks == _levels([("0.10", "5")])  # best 0.10, ceiling 0.15


# =============================================================================================
# Criterion 7: records_book = False
# =============================================================================================


def test_c7_unrecorded_token_publishes_no_band_events_but_clears_awaiting() -> None:
    rig = make_rig(records_book=a_only)
    rig.connect(T0)
    assert rig.core.is_awaiting(B)
    actions = rig.frame(book_text(B, B_BIDS, B_ASKS), at=T0 + sec(1))
    assert actions.publish == ()
    assert not rig.core.is_awaiting(B)
    assert rig.core.is_awaiting(A)
    assert counter(rig.stats, "book_not_recorded") >= 1


def test_c7_unrecorded_token_publishes_no_deltas_and_keeps_its_cursor() -> None:
    rig = section4()
    quiet = rig.frame(
        change_text(
            entry(B, "SELL", "0.52", "250", seq=1001, best_bid="0.48", best_ask="0.5"),
        ),
        at=T1,
    )
    assert quiet.publish == ()
    assert rig.band(B) == []
    # B's cursor is (P, 1001): 1003 is a gap for B alone; A's cursor is untouched.
    rig.frame(
        change_text(entry(B, "SELL", "0.52", "251", seq=1003, best_bid="0.48", best_ask="0.5")),
        at=T2,
    )
    (p,) = rig.resyncs()
    assert p.token_ids == (B,) and p.detail == "gap"
    assert not rig.core.is_awaiting(A)
    ok = rig.frame(
        change_text(entry(A, "BUY", "0.48", "250", seq=1001, best_bid="0.5", best_ask="0.52")),
        at=T3,
    )
    (delta,) = ok.publish
    assert isinstance(delta, BandDelta) and delta.payload.token_id == A


def test_c7_trades_of_an_unrecorded_token_are_published() -> None:
    rig = section4()
    (trade,) = rig.frame(trade_text(B), at=T1).publish
    assert isinstance(trade, TradeObserved) and trade.payload.token_id == B
    (trade_a,) = rig.frame(trade_text(A), at=T2).publish
    assert isinstance(trade_a, TradeObserved) and trade_a.payload.token_id == A


def test_c7_local_seq_is_per_recorded_token() -> None:
    rig = make_rig(tokens=(A, B), records_book=a_only)
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T1)
    assert [e.payload.token_id for e in rig.band()] == [A]
    assert [e.payload.local_seq for e in rig.band()] == [1]


def test_c7_the_default_records_every_token() -> None:
    rig = make_rig()
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T1)
    assert {e.payload.token_id for e in rig.band()} == {A, B}


# =============================================================================================
# Criterion 8: targeted overflow
# =============================================================================================


def overflow_rig() -> Rig:
    """A and B hold their books; C is still awaiting its own."""
    rig = make_rig(tokens=(A, B, C))
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T0 + sec(1))
    assert rig.core.is_awaiting(C)
    return rig


def test_c8_a_named_token_is_resynced_alone() -> None:
    rig = overflow_rig()
    actions = rig.overflow(frozenset({A}), T1)
    (p,) = rig.resyncs()
    assert p.token_ids == (A,)
    assert p.reason is FeedReason.BACKPRESSURE
    assert p.kind is K.RESYNC_REQUESTED and p.connection_id == CONN
    assert actions.send == (*unsubscribe_frames([A], rig.cfg), *subscribe_frames([A], rig.cfg))
    assert rig.core.is_awaiting(A) and not rig.core.is_awaiting(B)
    assert rig.stats.resyncs_by_reason.get("backpressure", 0) == 1


def test_c8_none_covers_every_token_including_awaiting_ones() -> None:
    """``on_overflow(None)`` (a dropped frame could not be classified) re-requests every token,
    awaiting ones included."""
    rig = overflow_rig()
    actions = rig.overflow(None, T1)
    (p,) = rig.resyncs()
    assert p.token_ids == tuple(sorted((A, B, C)))
    assert actions.send == (
        *unsubscribe_frames(sorted((A, B, C)), rig.cfg),
        *subscribe_frames(sorted((A, B, C)), rig.cfg),
    )
    assert rig.core.is_awaiting(A) and rig.core.is_awaiting(B) and rig.core.is_awaiting(C)
    assert rig.stats.resyncs_by_reason.get("backpressure", 0) == 1
    # The re-requested reply clears the awaiting state again.
    rig.frame(book_text(C, A_BIDS, A_ASKS, market=MARKET_C), at=T2)
    assert not rig.core.is_awaiting(C)


def test_c8_none_with_every_token_awaiting_still_re_requests() -> None:
    rig = make_rig(tokens=(A, B))
    rig.connect(T0)
    actions = rig.overflow(None, T1)
    (p,) = rig.resyncs()
    assert p.token_ids == tuple(sorted((A, B)))
    assert len(actions.send) == 2


def test_c8_awaiting_tokens_are_resynced_when_named() -> None:
    """OQ18: an awaiting token's queued reply may be older than a dropped change."""
    rig = overflow_rig()
    actions = rig.overflow(frozenset({A, C}), T1)
    (p,) = rig.resyncs()
    assert p.token_ids == tuple(sorted((A, C)))
    assert p.reason is FeedReason.BACKPRESSURE
    assert actions.send == (
        *unsubscribe_frames(sorted((A, C)), rig.cfg),
        *subscribe_frames(sorted((A, C)), rig.cfg),
    )
    assert rig.core.is_awaiting(A) and rig.core.is_awaiting(C)
    awaiting_only = rig.overflow(frozenset({C}), T2)
    assert C in "".join(awaiting_only.send)
    assert len(rig.resyncs()) == 2


def test_c8_foreign_and_empty_sets_do_nothing() -> None:
    rig = overflow_rig()
    quiet: tuple[frozenset[str], ...] = (frozenset(), frozenset({"9" * 20}))
    for tokens in quiet:
        actions = rig.overflow(tokens, T1)
        assert (actions.send, actions.publish) == ((), ())
    assert rig.resyncs() == []
    assert not rig.core.is_awaiting(A)


def test_c8_a_second_overflow_requests_awaiting_tokens_again() -> None:
    rig = overflow_rig()
    rig.overflow(frozenset({A}), T1)
    again = rig.overflow(frozenset({A}), T2)
    assert A in "".join(again.send)
    assert len(rig.resyncs()) == 2
    assert rig.stats.resyncs_by_reason.get("backpressure", 0) == 2


def test_c8_a_resynced_token_drops_entries_until_its_book_then_continues_local_seq() -> None:
    rig = overflow_rig()
    rig.overflow(frozenset({A}), T1)
    dropped = rig.frame(
        change_text(
            entry(A, "BUY", "0.48", "250", seq=None, best_bid="0.5", best_ask="0.52", epoch=None)
        ),
        at=T2,
    )
    assert dropped.publish == ()
    assert counter(rig.stats, "awaiting_delta") >= 1
    back = rig.frame(book_text(A, A_BIDS, A_ASKS), at=T3)
    (snap,) = back.publish
    assert isinstance(snap, BandSnapshot) and snap.payload.local_seq == 2


# --- M6 review B1: a book received before the resync request is not its reply ----------------


def test_b1_tick_resync_discards_the_old_queued_reply_then_applies_the_real_one() -> None:
    rig = make_rig(tokens=(A, B))
    rig.connect(T0)
    # The first reply sat in the inbound queue (received at T0 + 1 s, processed late).
    rig.clock.set(T0 + sec(60))
    rig.take(rig.core.on_tick())  # SNAPSHOT_TIMEOUT resync at T0 + 60 s
    (p,) = rig.resyncs()
    assert p.reason is FeedReason.SNAPSHOT_TIMEOUT
    n = len(rig.events)
    old = rig.frame(book_text(A, A_BIDS, A_ASKS), at=T0 + sec(1))
    assert old.publish == () and rig.events[n:] == []
    assert rig.core.is_awaiting(A)
    assert counter(rig.stats, "pre_request_book") == 1
    real = rig.frame(book_text(A, A_BIDS, A_ASKS), at=T0 + sec(61))
    (snap,) = [e for e in real.publish if isinstance(e, BandSnapshot)]
    assert snap.payload.token_id == A
    assert not rig.core.is_awaiting(A)


def test_b1_overflow_resync_discards_an_older_queued_post_trade_book() -> None:
    rig = overflow_rig()
    rig.overflow(frozenset({A}), T2)
    older = rig.frame(book_text(A, A_BIDS, A_ASKS), at=T1)  # received before the request
    assert older.publish == ()
    assert rig.core.is_awaiting(A)
    assert counter(rig.stats, "pre_request_book") == 1
    fresh = rig.frame(book_text(A, A_BIDS, A_ASKS), at=T3)
    assert any(isinstance(e, BandSnapshot) for e in fresh.publish)
    assert not rig.core.is_awaiting(A)


def test_b1_a_book_received_exactly_at_the_request_time_is_applied() -> None:
    """Strict ``<``: CF21 ties sort the status first, so the book is the reply."""
    rig = overflow_rig()
    rig.overflow(frozenset({A}), T2)
    tie = rig.frame(book_text(A, A_BIDS, A_ASKS), at=T2)
    assert any(isinstance(e, BandSnapshot) for e in tie.publish)
    assert not rig.core.is_awaiting(A)
    assert counter(rig.stats, "pre_request_book") == 0


# =============================================================================================
# Criterion 9: reconnect and a new run
# =============================================================================================


def test_c9_reconnect_resets_the_cursors_and_local_seq_continues() -> None:
    rig = section4()
    rig.frame(change_text(*pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T1)
    rig.disconnect(T2)
    rig.connect(T3, "s0.c2")
    # Entries before the books are dropped (every token awaits again).
    early = rig.frame(
        change_text(*pair(1002, "BUY", "0.48", "251", a_bid="0.5", a_ask="0.52")), at=T3 + sec(1)
    )
    assert early.publish == ()
    # The reply is unsequenced, so the cursors are ("", 0): an older seq is adopted, not a gap.
    reply = rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T4)
    (snap,) = reply.publish
    assert isinstance(snap, BandSnapshot) and snap.payload.local_seq == 3
    assert snap.payload.exchange_seq is None
    ok = rig.frame(
        change_text(*pair(5, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T4 + sec(1)
    )
    assert rig.resyncs() == []
    (delta,) = ok.publish
    assert isinstance(delta, BandDelta)
    assert (delta.payload.local_seq, delta.payload.exchange_seq) == (4, 5)


def test_c9_a_sequenced_book_after_reconnect_also_resets_the_cursor() -> None:
    rig = section4()
    rig.disconnect(T1)
    rig.connect(T2, "s0.c2")
    rig.frame(
        book_text(A, A_BIDS, A_ASKS, seq=10, epoch=EP_Q),
        book_text(B, B_BIDS, B_ASKS, seq=10, epoch=EP_Q),
        at=T3,
    )
    rig.frame(
        change_text(*pair(11, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52", epoch=EP_Q)), at=T4
    )
    assert rig.resyncs() == []


def test_c9_a_new_run_starts_local_seq_at_one() -> None:
    first = section4()
    assert first.band()[-1].payload.local_seq == 1
    second = make_rig(records_book=a_only, run_id=RUN2, seq=SeqCounter())
    second.connect(T0 + timedelta(hours=1))
    actions = second.frame(
        book_text(A, A_BIDS, A_ASKS),
        book_text(B, B_BIDS, B_ASKS),
        at=T0 + timedelta(hours=1, seconds=1),
    )
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot)
    assert (snap.payload.run_id, snap.payload.local_seq) == (RUN2, 1)
    assert snap.event_id != first.band()[0].event_id


# =============================================================================================
# Criterion 10: band events round-trip, feed.status meets FS1 to FS5
# =============================================================================================


def test_c10_every_published_event_round_trips_and_statuses_are_valid() -> None:
    rig = section4()
    rig.frame(
        change_text(
            *pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52"),
            *pair(1002, "BUY", "0.50", "0", a_bid="0.48", a_ask="0.52"),
        ),
        at=T1,
    )
    rig.frame(change_text(*pair(1009, "BUY", "0.48", "250", a_bid="0.48", a_ask="0.52")), at=T2)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T3)
    rig.disconnect(T4)
    kinds = {type(e) for e in rig.events}
    assert {BandSnapshot, BandDelta, FeedStatus} <= kinds
    for e in rig.events:
        assert parse_event(dump_event(e)) == e
        if isinstance(e, FeedStatus):
            p = e.payload
            assert FeedStatusPayload.model_validate(p.model_dump()) == p
            assert list(p.token_ids) == sorted(set(p.token_ids))  # FS3
            assert p.connection_id is not None and p.token_ids  # FS2
            if p.kind is K.RESYNC_REQUESTED:  # FS4, FS5
                assert p.reason is FeedReason.SEQ_GAP and p.detail in {
                    "gap",
                    "epoch",
                    "unsequenced",
                }


def test_c10_band_events_have_receive_time_ts_and_derived_ids() -> None:
    rig = section4()
    rig.frame(change_text(*pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T1)
    snap, delta = rig.band()
    assert (snap.ts, delta.ts) == (T0 + sec(1), T1)
    assert snap.event_id != delta.event_id
    assert snap.source == delta.source


# =============================================================================================
# Criterion 2: a whole session, synthetic NEX variant of session_nba_ml.jsonl
# =============================================================================================


def nex_variant(frames: Sequence[str]) -> list[str]:
    """Add ``epoch``/``seq`` to the old-engine frames the way NEX documents them (F11).

    The opening array stays unsequenced (the subscribe reply). Each ``price_change`` entry gets
    the next ``seq`` of its token within the frame, so the two tokens' entries of a pair share a
    ``seq``; an unprompted ``book`` carries the last ``seq`` assigned (it includes everything
    before it).
    """
    out: list[str] = []
    counter_ = 1000
    for i, text in enumerate(frames):
        if not text.startswith("{"):  # PONG, and the opening array (the unsequenced reply)
            out.append(text)
            continue
        obj: Any = json.loads(text)
        if obj.get("event_type") == "price_change":
            seen: dict[str, int] = {}
            top = 0
            for e in obj["price_changes"]:
                n = seen.get(e["asset_id"], 0)
                seen[e["asset_id"]] = n + 1
                e["epoch"] = EP_P
                e["seq"] = counter_ + 1 + n
                top = max(top, n + 1)
            counter_ += top
            out.append(json.dumps(obj))
        elif obj.get("event_type") == "book" and i > 0:
            obj["epoch"] = EP_P
            obj["seq"] = counter_
            out.append(json.dumps(obj))
        else:
            out.append(text)
    return out


class RefBook:
    """Plain-dict reference: the full book per token and its band (2.5), no src code."""

    def __init__(self) -> None:
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}

    def set_book(self, bids: Iterable[dict[str, str]], asks: Iterable[dict[str, str]]) -> None:
        self.bids = {D(x["price"]): D(x["size"]) for x in bids if D(x["size"]) > 0}
        self.asks = {D(x["price"]): D(x["size"]) for x in asks if D(x["size"]) > 0}

    def change(self, side: str, price: str, size: str) -> None:
        book = self.bids if side == "BUY" else self.asks
        if D(size) == 0:
            book.pop(D(price), None)
        else:
            book[D(price)] = D(size)

    def band(self) -> tuple[dict[Decimal, Decimal], dict[Decimal, Decimal]]:
        bid_floor = max(self.bids) - W if self.bids else None
        ask_ceil = min(self.asks) + W if self.asks else None
        return (
            {p: s for p, s in self.bids.items() if bid_floor is None or p >= bid_floor},
            {p: s for p, s in self.asks.items() if ask_ceil is None or p <= ask_ceil},
        )


def _ref_apply(refs: dict[str, RefBook], text: str) -> None:
    if not text.startswith(("{", "[")):
        return
    obj: Any = json.loads(text)
    items: list[Any] = cast("list[Any]", obj) if isinstance(obj, list) else [obj]
    for item in items:
        kind = item.get("event_type")
        if kind == "book":
            refs.setdefault(item["asset_id"], RefBook()).set_book(item["bids"], item["asks"])
        elif kind == "price_change":
            for e in item["price_changes"]:
                refs.setdefault(e["asset_id"], RefBook()).change(e["side"], e["price"], e["size"])


def _book_state(fold: BandBook) -> tuple[dict[Decimal, Decimal], dict[Decimal, Decimal]]:
    return (
        {lv.price: lv.size for lv in fold.bids()},
        {lv.price: lv.size for lv in fold.asks()},
    )


def test_c2_synthetic_nex_session_is_exact_contiguous_and_gap_free() -> None:
    frames = nex_variant(h.recv_data("session_nba_ml.jsonl"))
    assert any('"seq"' in f for f in frames)
    rig = make_rig()  # both tokens record
    rig.connect(T0)
    refs: dict[str, RefBook] = {}
    folds = {A: BandBook(), B: BandBook()}
    consumed = 0
    for i, text in enumerate(frames):
        rig.frame(text, at=T0 + timedelta(milliseconds=100 * (i + 1)))
        _ref_apply(refs, text)
        for e in rig.events[consumed:]:
            if isinstance(e, BandSnapshot | BandDelta):
                folds[e.payload.token_id].apply(e)
        consumed = len(rig.events)
        for token, fold in folds.items():  # BR4, after every frame
            if fold.has_base:
                assert _book_state(fold) == refs[token].band(), (i, token[:6])

    assert rig.resyncs() == []  # no SEQ_GAP
    assert rig.stats.resyncs_by_reason.get("seq_gap", 0) == 0
    for token in (A, B):
        seqs = [e.payload.local_seq for e in rig.band(token)]
        assert len(seqs) > 100 and seqs == list(range(1, len(seqs) + 1))
        exch = [e.payload.exchange_seq for e in rig.band(token) if e.payload.exchange_seq]
        assert exch == sorted(exch)  # exchange seqs only increase
    assert total(rig.stats, "mirror_ok") + total(rig.stats, "mirror_violation") > 0


def test_c2_nex_session_fixture_has_no_gaps_and_no_mirror_violations() -> None:
    """F1: the real post-cutover session (``nex_session.jsonl``, Spurs vs. Cavaliers, no negRisk).

    W-MIRROR (NEX) is settled for this market (README: 0 violations in 983,820 deltas), so the
    mirror counters must show no violation as well.
    """
    spurs, cavs = h.NEX_SPURS, h.NEX_CAVS
    frames = h.recv_data("nex_session.jsonl")
    assert any('"seq"' in f for f in frames)
    rig = make_rig(tokens=(spurs, cavs))  # both tokens record
    rig.connect(T0)
    refs: dict[str, RefBook] = {}
    folds = {spurs: BandBook(), cavs: BandBook()}
    consumed = 0
    for i, text in enumerate(frames):
        rig.frame(text, at=T0 + timedelta(milliseconds=100 * (i + 1)))
        _ref_apply(refs, text)
        for e in rig.events[consumed:]:
            if isinstance(e, BandSnapshot | BandDelta):
                folds[e.payload.token_id].apply(e)
        consumed = len(rig.events)
        for token, fold in folds.items():  # BR4, after every frame
            if fold.has_base:
                assert _book_state(fold) == refs[token].band(), (i, token[:6])

    assert rig.resyncs() == []  # no SEQ_GAP
    assert rig.stats.resyncs_by_reason.get("seq_gap", 0) == 0
    for token in (spurs, cavs):
        seqs = [e.payload.local_seq for e in rig.band(token)]
        assert len(seqs) > 100 and seqs == list(range(1, len(seqs) + 1))
        exch = [e.payload.exchange_seq for e in rig.band(token) if e.payload.exchange_seq]
        assert exch and exch == sorted(exch)  # exchange seqs only increase
    assert total(rig.stats, "mirror_ok") > 0
    assert total(rig.stats, "mirror_violation") == 0


def test_c2_old_engine_session_publishes_unsequenced_band_events_only() -> None:
    rig = make_rig()
    rig.connect(T0)
    for i, text in enumerate(h.recv_data("session_nba_ml.jsonl")[:300]):
        rig.frame(text, at=T0 + timedelta(milliseconds=100 * (i + 1)))
    assert rig.resyncs() == []
    assert rig.band()
    assert all(e.payload.exchange_seq is None for e in rig.band())
    assert counter(rig.stats, "unsequenced_entry") > 0


# =============================================================================================
# Review follow-up (2): mirror pairing by seq, unmatched entries, no re-count of duplicates
# =============================================================================================


def mirror_counts(rig: Rig) -> tuple[int, int]:
    return total(rig.stats, "mirror_ok"), total(rig.stats, "mirror_violation")


def test_mirror_pairs_by_seq_when_the_second_token_comes_first() -> None:
    rig = section4()
    p1 = pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")
    p2 = pair(1002, "BUY", "0.40", "650", a_bid="0.5", a_ask="0.52")
    rig.frame(change_text(p1[1], p2[1], p1[0], p2[0]), at=T1)  # B's entries before A's
    assert mirror_counts(rig) == (2, 0)


def test_mirror_pairs_by_seq_not_by_position_when_entry_order_differs() -> None:
    """B lists its entries in the opposite order from A's. Pairing by position would give two
    violations; a NEX pair shares one ``seq``, so every entry has its partner."""
    rig = section4()
    p1 = pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")
    p2 = pair(1002, "BUY", "0.40", "650", a_bid="0.5", a_ask="0.52")
    rig.frame(change_text(p1[0], p2[0], p2[1], p1[1]), at=T1)
    assert mirror_counts(rig) == (2, 0)


def test_mirror_pairs_by_position_when_the_entries_are_unsequenced() -> None:
    rig = make_rig(records_book=a_only)
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T0 + sec(1))
    p1 = pair(None, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52", epoch=None)
    p2 = pair(None, "BUY", "0.40", "650", a_bid="0.5", a_ask="0.52", epoch=None)
    rig.frame(change_text(p1[0], p2[0], p1[1], p2[1]), at=T1)
    assert mirror_counts(rig) == (2, 0)


def test_mirror_entry_without_a_partner_is_a_violation() -> None:
    rig = section4()
    p1 = pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")
    lone = entry(A, "BUY", "0.40", "650", seq=1002, best_bid="0.5", best_ask="0.52")
    rig.frame(change_text(p1[0], p1[1], lone), at=T1)
    assert mirror_counts(rig) == (1, 1)


def test_mirror_entry_of_the_other_token_without_a_partner_is_a_violation() -> None:
    rig = section4()
    lone = entry(B, "SELL", "0.52", "250", seq=1001, best_bid="0.48", best_ask="0.5")
    rig.frame(change_text(lone), at=T1)
    ok, bad = mirror_counts(rig)
    assert (ok, bad) == (0, 1)


def test_mirror_a_pair_that_does_not_mirror_is_a_violation() -> None:
    rig = section4()
    p = pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")
    p[1]["size"] = "251"
    rig.frame(change_text(*p), at=T1)
    assert mirror_counts(rig) == (0, 1)


def test_mirror_duplicate_frames_are_not_counted_again() -> None:
    rig = section4()
    f = change_text(*pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52"))
    rig.frame(f, at=T1)
    assert mirror_counts(rig) == (1, 0)
    rig.frame(f, at=T2)  # already applied: ignored as duplicate_entry
    rig.frame(f, at=T3)
    assert mirror_counts(rig) == (1, 0)
    assert counter(rig.stats, "duplicate_entry") == 4


def test_mirror_section4_repeated_1003_adds_no_mirror_ok() -> None:
    rig = section4()
    rig.frame(
        change_text(
            *pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52"),
            *pair(1002, "BUY", "0.40", "650", a_bid="0.5", a_ask="0.52"),
        ),
        at=T1,
    )
    f2 = change_text(*pair(1003, "BUY", "0.50", "0", a_bid="0.48", a_ask="0.52"))
    rig.frame(f2, at=T2)
    assert mirror_counts(rig) == (3, 0)
    rig.frame(f2, at=T3)
    assert mirror_counts(rig) == (3, 0)


# =============================================================================================
# Review follow-up (4): a resync status raised in a frame is stamped after that frame
# =============================================================================================


def test_resync_status_is_strictly_after_the_frame_it_was_raised_in() -> None:
    rig = section4()  # FixedClock: clock.now() == received_at while the frame is processed
    actions = rig.frame(
        change_text(*pair(1002, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T1
    )
    (status,) = actions.publish
    assert isinstance(status, FeedStatus) and status.payload.reason is FeedReason.SEQ_GAP
    assert rig.clock.now() == T1
    assert status.ts > T1


def test_resync_status_after_band_events_of_the_same_frame_is_strictly_later() -> None:
    rig = make_rig(tokens=(A,))
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS, seq=1000, epoch=EP_P), at=T0 + sec(1))
    entries = [
        entry(A, "BUY", "0.48", "250", seq=1001, best_bid="0.5", best_ask="0.52"),
        entry(A, "BUY", "0.48", "270", seq=1004, best_bid="0.5", best_ask="0.52"),
    ]
    delta, status = rig.frame(change_text(*entries), at=T1).publish
    assert isinstance(delta, BandDelta) and delta.ts == T1  # band events keep the receive time
    assert isinstance(status, FeedStatus) and status.ts > delta.ts


def test_parse_error_resync_status_is_strictly_after_the_frame() -> None:
    rig = section4()
    bad = change_text(entry(A, "BUY", "1.5", "5", seq=1001, best_bid="0.5", best_ask="0.52"))
    actions = rig.frame(bad, at=T1)
    (status,) = [e for e in actions.publish if isinstance(e, FeedStatus)]
    assert status.payload.reason is FeedReason.PARSE_ERROR
    assert status.ts > T1


def test_epoch_and_unsequenced_resyncs_are_stamped_after_the_frame() -> None:
    for seq, epoch, detail in ((1001, EP_Q, "epoch"), (None, None, "unsequenced")):
        rig = section4()
        rig.frame(
            change_text(*pair(seq, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52", epoch=epoch)),
            at=T1,
        )
        (p,) = rig.resyncs()
        assert p.detail == detail
        status = next(e for e in rig.events if isinstance(e, FeedStatus) and e.payload is p)
        assert status.ts > T1


# =============================================================================================
# OQ15 (M5b): a late unsequenced book does not replace a sequenced one
# =============================================================================================

STALE = "stale_unsequenced_book"
OTHER_BIDS = (("0.46", "999"), ("0.49", "888"))  # differs from A_BIDS inside the band
OTHER_ASKS = (("0.51", "777"),)


def test_oq15_identical_unsequenced_book_with_a_cursor_is_only_counted() -> None:
    rig = section4()  # A and B hold cursor (P, 1000) and are not awaiting
    before = len(rig.events)
    actions = rig.frame(book_text(A, A_BIDS, A_ASKS), at=T1)
    assert actions.publish == ()
    assert len(rig.events) == before
    assert counter(rig.stats, STALE) == 1
    assert counter(rig.stats, "snapshot_unchanged") == 0
    assert not rig.core.is_awaiting(A)
    assert rig.resyncs() == []


def test_oq15_identical_unsequenced_book_does_not_unset_the_cursor() -> None:
    rig = section4()
    rig.frame(book_text(A, A_BIDS, A_ASKS), at=T1)
    # The cursor is still (P, 1000): an unsequenced entry is a SEQ_GAP (it would be applied
    # if the book had unset the cursor).
    rig.frame(
        change_text(*pair(None, "BUY", "0.48", "251", a_bid="0.5", a_ask="0.52", epoch=None)),
        at=T2,
    )
    (p,) = rig.resyncs()
    assert (p.reason, p.detail) == (FeedReason.SEQ_GAP, "unsequenced")
    assert A in p.token_ids


def test_oq15_the_delta_after_a_dropped_book_applies_to_the_sequenced_book() -> None:
    rig = section4()
    rig.frame(book_text(A, A_BIDS, A_ASKS), at=T1)
    actions = rig.frame(
        change_text(*pair(1001, "BUY", "0.48", "250", a_bid="0.5", a_ask="0.52")), at=T2
    )
    assert rig.resyncs() == []
    (delta,) = [e for e in actions.publish if isinstance(e, BandDelta)]
    assert delta.payload.best_bid == D("0.5") and delta.payload.best_ask == D("0.52")
    assert [(c.side, c.price, c.size) for c in delta.payload.changes] == [
        (Side.BUY, D("0.48"), D("250"))
    ]


def test_oq15_is_counted_once_per_dropped_book() -> None:
    rig = section4()
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T1)
    rig.frame(book_text(A, A_BIDS, A_ASKS), at=T2)
    assert counter(rig.stats, STALE) == 3
    assert rig.resyncs() == []


# =============================================================================================
# OQ16 (M5b review): a differing stale unsequenced book resyncs
# =============================================================================================


def test_oq16_differing_unsequenced_book_with_a_cursor_resyncs_that_token() -> None:
    rig = section4()
    actions = rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS), at=T1)
    (p,) = rig.resyncs()
    assert (p.reason, p.detail) == (FeedReason.SEQ_GAP, "stale_book_differs")
    assert p.token_ids == (A,)
    assert rig.core.is_awaiting(A) and not rig.core.is_awaiting(B)
    assert [e for e in actions.publish if isinstance(e, BandSnapshot | BandDelta)] == []
    assert counter(rig.stats, STALE) == 0
    assert actions.send == (
        *unsubscribe_frames([A], rig.cfg),
        *subscribe_frames([A], rig.cfg),
    )


def test_oq16_the_reply_book_is_then_applied_and_the_cursor_is_unset() -> None:
    rig = section4()
    rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS), at=T1)
    reply = rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS), at=T2)
    (snap,) = [e for e in reply.publish if isinstance(e, BandSnapshot)]
    assert snap.payload.bids == _levels(OTHER_BIDS) and snap.payload.exchange_seq is None
    assert not rig.core.is_awaiting(A)
    assert counter(rig.stats, STALE) == 0
    # The cursor is unset: an unsequenced entry for A is not a gap.
    rig.frame(
        change_text(
            entry(A, "BUY", "0.46", "5", seq=None, best_bid="0.49", best_ask="0.51", epoch=None)
        ),
        at=T3,
    )
    assert [p.detail for p in rig.resyncs()] == ["stale_book_differs"]


def test_oq16_a_differing_book_without_a_cursor_does_not_resync() -> None:
    rig = make_rig(records_book=a_only)
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T0 + sec(1))
    rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS), at=T1)
    assert rig.resyncs() == []


# =============================================================================================
# OQ17 (M5b review): a sequenced book at the cursor that differs is counted
# =============================================================================================


def test_oq17_differing_book_at_the_cursor_seq_is_counted_and_still_replaces() -> None:
    rig = section4()
    actions = rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS, seq=1000, epoch=EP_P), at=T1)
    assert rig.stats.book_mismatch_at_seq == 1
    assert rig.resyncs() == []
    (snap,) = [e for e in actions.publish if isinstance(e, BandSnapshot)]
    assert snap.payload.bids == _levels(OTHER_BIDS) and snap.payload.exchange_seq == 1000
    assert not rig.core.is_awaiting(A)


def test_oq17_an_equal_book_at_the_cursor_seq_is_not_counted() -> None:
    rig = section4()
    rig.frame(book_text(A, A_BIDS, A_ASKS, seq=1000, epoch=EP_P), at=T1)
    assert rig.stats.book_mismatch_at_seq == 0
    assert rig.resyncs() == []


def test_oq17_a_differing_book_at_another_seq_or_epoch_is_not_counted() -> None:
    rig = section4()
    rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS, seq=1010, epoch=EP_P), at=T1)
    rig.frame(book_text(A, A_BIDS, A_ASKS, seq=1010, epoch=EP_Q), at=T2)
    assert rig.stats.book_mismatch_at_seq == 0


def test_oq17_a_differing_book_while_awaiting_is_not_counted() -> None:
    rig = section4()
    rig.overflow(frozenset({A}), T1)
    rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS, seq=1000, epoch=EP_P), at=T2)
    assert rig.stats.book_mismatch_at_seq == 0


def test_oq15_a_book_while_awaiting_is_applied_as_before() -> None:
    rig = section4()
    rig.overflow(frozenset({A}), T1)
    assert rig.core.is_awaiting(A)
    actions = rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS), at=T2)
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot)
    assert snap.payload.exchange_seq is None
    assert snap.payload.bids == _levels(OTHER_BIDS)
    assert not rig.core.is_awaiting(A)
    assert counter(rig.stats, STALE) == 0
    # The unsequenced book unset the cursor: an unsequenced entry is applied, not a gap.
    rig.frame(
        change_text(
            entry(A, "BUY", "0.46", "5", seq=None, best_bid="0.49", best_ask="0.51", epoch=None)
        ),
        at=T3,
    )
    assert [p for p in rig.resyncs() if p.detail == "unsequenced"] == []
    assert counter(rig.stats, "unsequenced_entry") == 1


def test_oq15_unsequenced_book_without_a_cursor_is_applied() -> None:
    rig = make_rig(records_book=a_only)
    rig.connect(T0)
    rig.frame(book_text(A, A_BIDS, A_ASKS), book_text(B, B_BIDS, B_ASKS), at=T0 + sec(1))
    actions = rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS), at=T1)  # no cursor, not awaiting
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot) and snap.payload.bids == _levels(OTHER_BIDS)
    assert counter(rig.stats, STALE) == 0


def test_oq15_a_sequenced_book_with_a_cursor_still_replaces_the_book() -> None:
    rig = section4()
    actions = rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS, seq=1010, epoch=EP_P), at=T1)
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot) and snap.payload.exchange_seq == 1010
    assert counter(rig.stats, STALE) == 0


def test_oq15_reconnect_clears_the_cursor_so_the_reply_is_applied() -> None:
    rig = section4()
    rig.disconnect(T1)
    rig.connect(T2, conn="s0.c2")
    actions = rig.frame(book_text(A, OTHER_BIDS, OTHER_ASKS), at=T3)
    (snap,) = actions.publish
    assert isinstance(snap, BandSnapshot) and snap.payload.bids == _levels(OTHER_BIDS)
    assert counter(rig.stats, STALE) == 0
