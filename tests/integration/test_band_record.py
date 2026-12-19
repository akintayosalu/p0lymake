"""I1: band exactness end to end (tests only).

Plan: docs/plans/phase1-book-storage.md step I1 (criteria 1 to 4), with 2.5 (BR1 to BR4, CF21,
CF22), section 3 and OQ1, OQ1b, OQ13 and OQ15 to OQ18. The market's ``neg_risk`` is set
directly on ``MarketInfo``, so Gamma parsing (OQ1c) is not exercised here.

The real path runs on ``tests/fixtures/clob_ws/nex_session.jsonl`` (post-cutover, one binary NBA
moneyline, negRisk false, 918 sequenced ``price_change`` frames, 5 trades, sequenced post-trade
books, one unsequenced subscribe reply): ``ScriptedWsTransport`` -> ``MarketDataService`` (the real
``ConnectionRunner`` and ``SessionCore``) -> ``InProcessBus`` -> ``Recorder`` -> a real format-2
``SqliteEventStore`` in ``tmp_path``. Under the default config and with negRisk false only
``outcomes[0]`` (Spurs) records its band book; Cavaliers is the non-recorded token (CF22).

Time is virtual (``TickVTime``, 1 microsecond per ``now()``); real time is only a hang guard.
The reference book is rebuilt here from the raw frames with plain dicts, independent of src.

Per-frame exactness is checked on the *sequence of band states*: after every stored band event
the ``BandBook`` fold must equal ``restrict(reference)`` at the matching frame. A frame that does
not change the band publishes nothing, so the fold's sequence of states, with consecutive
repeats collapsed, must equal the reference's sequence of band states, with repeats collapsed.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

from polymake.contracts.store import WrittenStats
from polymake.events import (
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    MarketDiscovered,
    MarketLifecycleChanged,
    TradeObserved,
)
from polymake.events.base import EventBase
from polymake.events.book import BandBook, BandDelta, BandEvent, BandSnapshot
from polymake.events.market import LifecyclePayload
from polymake.events.primitives import Component, LifecycleState
from polymake.marketdata.universe import Universe, rehydrate_universe
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import T0, FixedClock, t
from tests.integration.gaps import gap_validity, merge_timeline, valid_intervals
from tests.integration.test_marketdata_record import rig
from tests.marketdata._universe_helpers import discovered, info
from tests.marketdata.fakes import AwaitSend, Recv, Step, VTime
from tests.marketdata.ws_helpers import NEX_CAVS, NEX_SPURS, arr, obj, recv_data

D = Decimal
W = D("0.05")
K = FeedStatusKind
RUN1, RUN2 = UUID(int=21), UUID(int=22)
MARKET_ID = "nba-spurs-cavs"
CONDITION = "0xcfaa352a2fa15a51ba8f6cbe3b08d1ba5f520cec395b18c3836ca650cb60b303"
BOTH = tuple(sorted((NEX_SPURS, NEX_CAVS)))
MAX_BYTES_PER_DELTA = 85

State = tuple[dict[Decimal, Decimal], dict[Decimal, Decimal]]


# --- frames ---------------------------------------------------------------------------------


def nex_frames() -> list[str]:
    return recv_data("nex_session.jsonl")


def is_opening(text: str) -> bool:
    return text.startswith("{") and json.loads(text).get("type") == "market"


def is_resync_subscribe(text: str) -> bool:
    return text.startswith("{") and json.loads(text).get("operation") == "subscribe"


def sentinel() -> str:
    """A real post-cutover book frame for a token nobody subscribed (dropped, and counted)."""
    for f in nex_frames():
        if f.startswith("{") and obj(f).get("event_type") == "book":
            return json.dumps({**obj(f), "asset_id": "0"})
    raise AssertionError("no book frame in nex_session.jsonl")


def script(frames: Sequence[str | Step]) -> list[Step]:
    """Opening handshake, the frames (or steps), then the sentinel that proves all were read."""
    body = [Recv(f) if isinstance(f, str) else f for f in frames]
    return [AwaitSend(is_opening), *body, Recv(sentinel())]


# --- independent reference book -------------------------------------------------------------


class Ref:
    """Plain-dict full book of one token, rebuilt from raw frames (no src code)."""

    def __init__(self) -> None:
        self.has_book = False
        self.bids: dict[Decimal, Decimal] = {}
        self.asks: dict[Decimal, Decimal] = {}

    def set_book(self, bids: Sequence[dict[str, str]], asks: Sequence[dict[str, str]]) -> None:
        self.has_book = True
        self.bids = {D(x["price"]): D(x["size"]) for x in bids if D(x["size"]) > 0}
        self.asks = {D(x["price"]): D(x["size"]) for x in asks if D(x["size"]) > 0}

    def change(self, side: str, price: str, size: str) -> None:
        book = self.bids if side == "BUY" else self.asks
        if D(size) == 0:
            book.pop(D(price), None)
        else:
            book[D(price)] = D(size)

    def band(self) -> State:
        bid_floor = max(self.bids) - W if self.bids else None
        ask_ceil = min(self.asks) + W if self.asks else None
        return (
            {p: s for p, s in self.bids.items() if bid_floor is None or p >= bid_floor},
            {p: s for p, s in self.asks.items() if ask_ceil is None or p <= ask_ceil},
        )


def apply_ref(refs: dict[str, Ref], text: str) -> None:
    if not text.startswith(("{", "[")):
        return
    parsed: Any = json.loads(text)
    items: list[Any] = cast("list[Any]", parsed) if isinstance(parsed, list) else [parsed]
    for item in items:
        kind = item.get("event_type")
        if kind == "book":
            refs[item["asset_id"]].set_book(item["bids"], item["asks"])
        elif kind == "price_change":
            for e in item["price_changes"]:
                refs[e["asset_id"]].change(e["side"], e["price"], e["size"])


def new_refs() -> dict[str, Ref]:
    return {NEX_SPURS: Ref(), NEX_CAVS: Ref()}


def mirror(state: State) -> State:
    """CF22: the other outcome's book: prices ``1 - p``, same sizes, sides swapped."""
    bids, asks = state
    return ({1 - p: s for p, s in asks.items()}, {1 - p: s for p, s in bids.items()})


def ref_band_states(frames: Sequence[str], token: str = NEX_SPURS) -> list[State]:
    """The token's reference band after every frame (once it has a book), repeats collapsed."""
    refs = new_refs()
    states: list[State] = []
    for text in frames:
        apply_ref(refs, text)
        if refs[token].has_book:
            band = refs[token].band()
            if not states or states[-1] != band:
                states.append(band)
    return states


def collapse(states: Sequence[State]) -> list[State]:
    out: list[State] = []
    for state in states:
        if not out or out[-1] != state:
            out.append(state)
    return out


def fold_state(fold: BandBook) -> State:
    return (
        {lv.price: lv.size for lv in fold.bids()},
        {lv.price: lv.size for lv in fold.asks()},
    )


def fold_states(events: Sequence[BandEvent]) -> list[State]:
    """``BandBook`` state after each stored band event (BR1 to BR4), repeats collapsed."""
    fold = BandBook()
    out: list[State] = []
    for e in events:
        fold.apply(e)
        state = fold_state(fold)
        if not out or out[-1] != state:
            out.append(state)
    return out


# --- running the real path ------------------------------------------------------------------


@dataclass
class Captured:
    written: dict[str, WrittenStats]
    book_dups: int = -1
    conflicts: int = -1


def capturing_store(box: Captured) -> type[SqliteEventStore]:
    """A store class that copies its ``WrittenStats`` and duplicate counters into ``box``."""

    class Capturing(SqliteEventStore):
        async def close(self) -> None:
            box.written = dict(self.written_by_type)
            box.book_dups = self.book_duplicates
            box.conflicts = self.duplicate_conflicts
            await super().close()

    return Capturing


@dataclass
class Run:
    path: Path
    written: dict[str, WrittenStats]
    book_dups: int
    conflicts: int
    stats_events: dict[str, int]
    resyncs: dict[str, int]
    mirror_ok: int
    mirror_violation: int
    sent: list[str]
    health: dict[str, int]
    dropped: dict[str, int]


def lifecycle(from_state: str | None, to_state: str, vt: VTime) -> MarketLifecycleChanged:
    payload = LifecyclePayload(
        market_id=MARKET_ID,
        condition_id=CONDITION,
        from_state=None if from_state is None else LifecycleState(from_state),
        to_state=LifecycleState(to_state),
    )
    return MarketLifecycleChanged(ts=vt.now(), source=Component.DISCOVERY, payload=payload)


async def play(
    path: Path,
    steps: Sequence[str | Step],
    *,
    run_id: UUID = RUN1,
    start: datetime = T0,
    announce: bool = True,
    universe: Universe | None = None,
) -> Run:
    box = Captured({})
    store_cls = capturing_store(box)
    async with rig(
        path, [script(steps)], run_id=run_id, start=start, store_cls=store_cls, universe=universe
    ) as r:
        if announce:
            market = info(MARKET_ID, tokens=(NEX_SPURS, NEX_CAVS), neg_risk=False)
            market = market.model_copy(update={"condition_id": CONDITION})
            await r.bus.publish(discovered(market, ts=r.vt.now()))
            await r.bus.publish(lifecycle(None, "discovered", r.vt))
            await r.bus.publish(lifecycle("discovered", "watching", r.vt))
        await r.until(lambda: r.drops() >= 1)  # the sentinel was read, so every frame was
        stats = r.svc.stats
        events_by_type = dict(stats.events_by_type)
        resyncs = dict(stats.resyncs_by_reason)
        mirror_ok = sum(c["ok"] for c in stats.mirror.values())
        mirror_violation = sum(c["violation"] for c in stats.mirror.values())
        sent = list(r.transport.conns[0].sent)
        health = {"book_mismatch_at_seq": stats.book_mismatch_at_seq}
        dropped = dict(stats.dropped_by_reason)
    return Run(
        path,
        box.written,
        box.book_dups,
        box.conflicts,
        events_by_type,
        resyncs,
        mirror_ok,
        mirror_violation,
        sent,
        health,
        dropped,
    )


async def read_all(path: Path) -> tuple[list[EventBase], list[BandEvent], list[BandEvent]]:
    """``replay`` (minus discovery), and ``read_book`` of Spurs and of Cavaliers."""
    store = await SqliteEventStore.open(path, clock=FixedClock(T0))
    try:
        replayed: list[EventBase] = [se.event async for se in store.replay()]
        spurs = [e async for e in store.read_book(NEX_SPURS)]
        cavs = [e async for e in store.read_book(NEX_CAVS)]
    finally:
        await store.close()
    return replayed, spurs, cavs


def non_discovery(events: Sequence[EventBase]) -> list[EventBase]:
    return [e for e in events if not isinstance(e, MarketDiscovered | MarketLifecycleChanged)]


@dataclass
class Result:
    run: Run
    replayed: list[EventBase]
    spurs: list[BandEvent]
    cavs: list[BandEvent]

    @property
    def timeline(self) -> list[EventBase]:
        return merge_timeline(self.replayed, self.spurs)


async def play_and_read(path: Path, steps: Sequence[str | Step], **kw: Any) -> Result:
    run = await play(path, steps, **kw)
    replayed, spurs, cavs = await read_all(path)
    return Result(run, replayed, spurs, cavs)


@pytest.fixture(scope="module")
def baseline(tmp_path_factory: pytest.TempPathFactory) -> Result:
    path = tmp_path_factory.mktemp("band") / "s.db"
    return asyncio.run(play_and_read(path, nex_frames()))


# --- criterion 1: what is stored where ------------------------------------------------------


def test_c1_events_table_has_the_run_and_the_trades_of_both_tokens(baseline: Result) -> None:
    ev = non_discovery(baseline.replayed)
    kinds = [e.payload.kind for e in ev if isinstance(e, FeedStatus)]
    assert kinds == [K.STARTED, K.CONNECTED, K.DISCONNECTED, K.STOPPED]  # no resync in a clean run
    started, connected, disconnected, stopped = ev[0], ev[1], ev[-2], ev[-1]
    assert isinstance(started, FeedStatus) and started.payload.kind is K.STARTED
    assert isinstance(connected, FeedStatus) and connected.payload.kind is K.CONNECTED
    assert connected.payload.token_ids == BOTH
    assert isinstance(disconnected, FeedStatus)
    assert (disconnected.payload.kind, disconnected.payload.reason) == (
        K.DISCONNECTED,
        FeedReason.SHUTDOWN,
    )
    assert isinstance(stopped, FeedStatus) and stopped.payload.kind is K.STOPPED
    middle = ev[2:-2]
    assert middle and all(isinstance(e, TradeObserved) for e in middle)
    trades = [e for e in middle if isinstance(e, TradeObserved)]
    assert len(trades) == 5
    assert {e.payload.token_id for e in trades} == {NEX_SPURS, NEX_CAVS}
    assert baseline.run.conflicts == 0 and baseline.run.book_dups == 0


def test_c1_events_table_holds_no_band_event(baseline: Result) -> None:
    con = sqlite3.connect(f"file:{baseline.run.path}?mode=ro", uri=True)
    try:
        types = {str(r[0]) for r in con.execute("SELECT DISTINCT type FROM events")}
    finally:
        con.close()
    assert not {x for x in types if x.startswith("book.")}
    assert types == {
        "feed.status",
        "trade.observed",
        "market.discovered",
        "market.lifecycle_changed",
    }


def test_c1_read_book_has_band_events_only_for_the_recorded_token(baseline: Result) -> None:
    assert baseline.cavs == []  # outcomes[1] of a negRisk-false market does not record (BS15)
    assert len(baseline.spurs) > 100
    assert all(e.payload.token_id == NEX_SPURS for e in baseline.spurs)
    assert isinstance(baseline.spurs[0], BandSnapshot)
    assert baseline.spurs[0].payload.exchange_seq is None  # the unsequenced subscribe reply


def test_c1_local_seq_is_contiguous_with_one_run_and_exchange_seq_increases(
    baseline: Result,
) -> None:
    seqs = [e.payload.local_seq for e in baseline.spurs]
    assert seqs == list(range(1, len(seqs) + 1))
    assert {e.payload.run_id for e in baseline.spurs} == {RUN1}
    exch = [e.payload.exchange_seq for e in baseline.spurs if e.payload.exchange_seq is not None]
    assert exch
    assert all(a < b for a, b in itertools.pairwise(exch)), "exchange_seq must increase"
    ts = [e.ts for e in baseline.spurs]
    assert ts == sorted(ts)


UNHEALTHY_DROPS = (
    "stale_unsequenced_book",
    "pre_request_book",
    "unsequenced_entry",
    "duplicate_entry",
    "awaiting_delta",
)


def assert_healthy_drops(dropped: dict[str, int]) -> None:
    """Only the sentinel is an unexpected-token drop, and no sequencing anomaly is counted.
    ``book_not_recorded``, ``out_of_band``, ``pong`` and ``snapshot_unchanged`` are normal."""
    assert dropped.get("unsubscribed_asset") == 1  # the sentinel only
    assert {k: v for k, v in dropped.items() if k in UNHEALTHY_DROPS or "error" in k} == {}


def test_c1_live_health_counters_are_clean(baseline: Result) -> None:
    assert baseline.run.health == {"book_mismatch_at_seq": 0}
    assert_healthy_drops(baseline.run.dropped)


def test_c1_a_clean_run_has_no_gap_and_no_resync(baseline: Result) -> None:
    assert baseline.run.resyncs == {}
    (iv,) = valid_intervals(baseline.timeline)[NEX_SPURS]
    assert iv.end_kind == "disconnected"
    assert gap_validity(baseline.timeline)[1] == []


# --- criterion 2: exactness -----------------------------------------------------------------


def test_c2_band_fold_equals_restrict_of_the_reference_after_every_frame(
    baseline: Result,
) -> None:
    expected = ref_band_states(nex_frames())
    got = fold_states(baseline.spurs)
    assert len(expected) > 100
    assert got == expected


def test_c2_every_stored_event_is_a_state_the_reference_reaches_in_order(
    baseline: Result,
) -> None:
    """Event by event, not only collapsed: each delta changes the fold, and the fold lands on
    the reference's next distinct band state."""
    expected = ref_band_states(nex_frames())
    fold = BandBook()
    i = -1
    for e in baseline.spurs:
        before = fold_state(fold)
        fold.apply(e)
        now = fold_state(fold)
        if isinstance(e, BandDelta):
            assert now != before  # fixture fact: every recorded delta changes the band
        if i < 0 or now != expected[i]:
            i += 1
        assert now == expected[i], (e.payload.local_seq, i)
    assert i == len(expected) - 1


def test_c2_best_prices_on_each_event_match_the_fold(baseline: Result) -> None:
    fold = BandBook()
    checked = 0
    for e in baseline.spurs:
        fold.apply(e)
        if isinstance(e, BandDelta) and e.payload.best_bid is not None:
            assert (e.payload.best_bid, e.payload.best_ask) == (fold.best_bid(), fold.best_ask())
            checked += 1
    assert checked > 100


def test_c2_cf22_the_unrecorded_token_is_the_mirror_of_the_recorded_one() -> None:
    frames = nex_frames()
    refs = new_refs()
    checked = 0
    for text in frames:
        apply_ref(refs, text)
        a, b = refs[NEX_SPURS], refs[NEX_CAVS]
        if a.has_book and b.has_book:
            assert (b.bids, b.asks) == mirror((a.bids, a.asks))  # full books
            assert b.band() == mirror(a.band())  # and so the bands
            checked += 1
    assert checked > 900


def test_c2_cf22_recorded_band_mirrors_the_unrecorded_token_at_the_end(baseline: Result) -> None:
    refs = new_refs()
    for text in nex_frames():
        apply_ref(refs, text)
    fold = BandBook()
    for e in baseline.spurs:
        fold.apply(e)
    assert mirror(fold_state(fold)) == refs[NEX_CAVS].band()


def test_c2_the_live_mirror_check_saw_the_pairs_and_no_violation(baseline: Result) -> None:
    assert baseline.run.mirror_ok > 100
    assert baseline.run.mirror_violation == 0


# --- criterion 3: seq jump and restart ------------------------------------------------------


def price_change_indexes(frames: Sequence[str]) -> list[int]:
    return [
        i
        for i, f in enumerate(frames)
        if f.startswith("{") and obj(f).get("event_type") == "price_change"
    ]


def jumped(text: str, by: int) -> str:
    frame = obj(text)
    for entry in frame["price_changes"]:
        entry["seq"] += by
    return json.dumps(frame)


def reply_for(refs: dict[str, Ref]) -> str:
    """A subscribe reply (unsequenced array) for both tokens from the reference books."""
    template = arr(nex_frames()[0])
    assert {b["asset_id"] for b in template} == {NEX_SPURS, NEX_CAVS}
    out: list[dict[str, Any]] = []
    for book in template:
        ref = refs[book["asset_id"]]
        out.append(
            {
                **book,
                "bids": [{"price": str(p), "size": str(s)} for p, s in sorted(ref.bids.items())],
                "asks": [
                    {"price": str(p), "size": str(s)}
                    for p, s in sorted(ref.asks.items(), reverse=True)
                ],
            }
        )
    assert all("seq" not in b for b in out)
    return json.dumps(out)


def jump_steps(frames: Sequence[str], k: int) -> list[str | Step]:
    """Frame ``k`` carries ``seq + 5``; the service resyncs and gets a reply of the real book."""
    refs = new_refs()
    for text in frames[: k + 1]:
        apply_ref(refs, text)  # the exchange's true state after frame k
    return [
        *frames[:k],
        jumped(frames[k], 5),
        AwaitSend(is_resync_subscribe),
        reply_for(refs),
        *frames[k + 1 :],
    ]


def _jump_at() -> int:
    """The first price_change frame from the 401st on that changes Spurs's band."""
    frames = nex_frames()
    refs = new_refs()
    candidates = set(price_change_indexes(frames)[400:])
    for i, text in enumerate(frames):
        before = refs[NEX_SPURS].band() if refs[NEX_SPURS].has_book else None
        apply_ref(refs, text)
        if i in candidates and before is not None and refs[NEX_SPURS].band() != before:
            return i
    raise AssertionError("no band-changing frame")


JUMP_AT = _jump_at()


@pytest.fixture(scope="module")
def jump(tmp_path_factory: pytest.TempPathFactory) -> Result:
    frames = nex_frames()
    k = JUMP_AT
    path = tmp_path_factory.mktemp("jump") / "s.db"
    return asyncio.run(play_and_read(path, jump_steps(frames, k)))


def test_c3_a_seq_jump_gives_a_seq_gap_resync(jump: Result) -> None:
    assert jump.run.resyncs == {"seq_gap": 1}
    resyncs = [
        e
        for e in jump.replayed
        if isinstance(e, FeedStatus) and e.payload.kind is K.RESYNC_REQUESTED
    ]
    (rs,) = resyncs
    assert rs.payload.reason is FeedReason.SEQ_GAP
    assert rs.payload.detail == "gap"
    assert set(rs.payload.token_ids) == {NEX_SPURS, NEX_CAVS}
    ops = [json.loads(s).get("operation") for s in jump.run.sent if s.startswith("{")]
    assert ops.count("unsubscribe") == 1 and ops.count("subscribe") == 1


def test_c3_live_health_counters_after_the_jump(jump: Result) -> None:
    assert jump.run.health == {"book_mismatch_at_seq": 0}
    assert_healthy_drops(jump.run.dropped)


def test_c3_the_jumped_frame_changes_the_recorded_band() -> None:
    frames = nex_frames()
    k = JUMP_AT
    refs = new_refs()
    for text in frames[:k]:
        apply_ref(refs, text)
    before = refs[NEX_SPURS].band()
    apply_ref(refs, frames[k])
    assert refs[NEX_SPURS].band() != before


def test_c3_a_seq_jump_gives_exactly_one_gap_in_gaps_py(jump: Result) -> None:
    timeline = jump.timeline
    first, second = valid_intervals(timeline)[NEX_SPURS]
    assert first.end_kind == "resync_requested"
    assert second.end_kind == "disconnected"
    assert second.start > cast("int", first.end)
    assert isinstance(timeline[second.start], BandSnapshot)  # the window reopens on a snapshot
    assert gap_validity(timeline)[1] == []  # local_seq is never reset, so no seq_break
    valid, _ = gap_validity(timeline)
    assert valid.count(False) == 0  # no band event sits inside the gap: the window is closed


def test_c3_the_band_is_exact_across_the_resync(jump: Result) -> None:
    seqs = [e.payload.local_seq for e in jump.spurs]
    assert seqs == list(range(1, len(seqs) + 1))
    assert fold_states(jump.spurs) == ref_band_states(nex_frames())
    snapshots = [e for e in jump.spurs if isinstance(e, BandSnapshot)]
    assert len(snapshots) >= 2 and snapshots[-1].payload.exchange_seq is None


@pytest.fixture(scope="module")
def restart(tmp_path_factory: pytest.TempPathFactory) -> tuple[Result, Run]:
    path = tmp_path_factory.mktemp("restart") / "s.db"
    frames = nex_frames()[:200]

    async def go() -> tuple[Result, Run]:
        first = await play(path, frames, run_id=RUN1)
        store = await SqliteEventStore.open(path, clock=FixedClock(T0))
        try:
            past = [
                se.event
                async for se in store.replay(types=[MarketDiscovered, MarketLifecycleChanged])
            ]
        finally:
            await store.close()
        universe = rehydrate_universe(past)
        second = await play(
            path, frames, run_id=RUN2, start=t(1000), announce=False, universe=universe
        )
        replayed, spurs, cavs = await read_all(path)
        assert first.conflicts == 0
        return Result(second, replayed, spurs, cavs), first

    return asyncio.run(go())


def test_c3_a_restart_gives_a_run_boundary_without_a_key_conflict(
    restart: tuple[Result, Run],
) -> None:
    result, _ = restart
    assert result.run.conflicts == 0 and result.run.book_dups == 0
    runs = [e.payload.run_id for e in result.spurs]
    assert set(runs) == {RUN1, RUN2}
    cut = runs.index(RUN2)
    assert set(runs[:cut]) == {RUN1} and set(runs[cut:]) == {RUN2}
    assert [e.payload.local_seq for e in result.spurs[:cut]] == list(range(1, cut + 1))
    assert [e.payload.local_seq for e in result.spurs[cut:]] == list(range(1, len(runs) - cut + 1))
    assert isinstance(result.spurs[cut], BandSnapshot)  # a new run starts on a snapshot (BR2)
    assert result.spurs[cut].payload.local_seq == 1
    both = [e.payload.run_id for e in result.replayed if isinstance(e, FeedStatus)]
    assert RUN1 in both and RUN2 in both


def test_c3_the_run_boundary_closes_the_window_and_each_run_is_exact(
    restart: tuple[Result, Run],
) -> None:
    result, _ = restart
    one, two = valid_intervals(result.timeline)[NEX_SPURS]
    assert one.end_kind == "disconnected"
    assert two.end_kind == "disconnected"
    assert gap_validity(result.timeline)[1] == []
    expected = ref_band_states(nex_frames()[:200])
    runs = [e.payload.run_id for e in result.spurs]
    cut = runs.index(RUN2)
    for part in (result.spurs[:cut], result.spurs[cut:]):
        assert fold_states(part) == expected


def test_c3_a_delta_of_a_later_run_never_extends_an_earlier_runs_book(
    restart: tuple[Result, Run],
) -> None:
    """BR2: one BandBook over the whole stream stays exact, and a run-2 delta without run 2's
    snapshot clears the base (it is never applied on top of run 1's book)."""
    result, _ = restart
    expected = ref_band_states(nex_frames()[:200])
    assert fold_states(result.spurs) == collapse([*expected, *expected])
    runs = [e.payload.run_id for e in result.spurs]
    cut = runs.index(RUN2)
    assert isinstance(result.spurs[cut], BandSnapshot)
    assert isinstance(result.spurs[cut + 1], BandDelta)
    fold = BandBook()
    for e in result.spurs[:cut]:
        fold.apply(e)
    run1_final = fold_state(fold)
    assert fold.has_base and fold.run_id == RUN1
    fold.apply(result.spurs[cut + 1])  # run 2's first delta, its snapshot dropped
    assert not fold.has_base
    assert fold_state(fold) == ({}, {})
    assert run1_final != ({}, {})


async def restart_same_start(path: Path) -> tuple[Result, Run]:
    frames = nex_frames()[:200]
    first = await play(path, frames, run_id=RUN1)
    store = await SqliteEventStore.open(path, clock=FixedClock(T0))
    try:
        past = [
            se.event async for se in store.replay(types=[MarketDiscovered, MarketLifecycleChanged])
        ]
    finally:
        await store.close()
    universe = rehydrate_universe(past)
    second = await play(path, frames, run_id=RUN2, start=T0, announce=False, universe=universe)
    replayed, spurs, cavs = await read_all(path)
    return Result(second, replayed, spurs, cavs), first


def test_c3_a_restart_with_identical_timestamps_has_no_key_conflict(tmp_path: Path) -> None:
    """Same start time, so both runs stamp the same ``ts`` values: only ``run_no`` keeps the
    book keys apart."""
    result, first = asyncio.run(restart_same_start(tmp_path / "same.db"))
    assert first.book_dups == 0 and first.conflicts == 0
    assert result.run.book_dups == 0 and result.run.conflicts == 0
    n1 = sum(first.written[k].events for k in ("book.band_snapshot", "book.band_delta"))
    n2 = sum(result.run.written[k].events for k in ("book.band_snapshot", "book.band_delta"))
    assert n1 > 50 and n2 == n1
    assert len(result.spurs) == n1 + n2
    runs = [e.payload.run_id for e in result.spurs]
    assert runs.count(RUN1) == n1 and runs.count(RUN2) == n2
    for run_id in (RUN1, RUN2):
        seqs = [e.payload.local_seq for e in result.spurs if e.payload.run_id == run_id]
        assert seqs == list(range(1, len(seqs) + 1))


# --- criterion 4: size, and stats against the store -----------------------------------------


def test_c4_average_record_bytes_per_band_delta_is_at_most_85(baseline: Result) -> None:
    stats = baseline.run.written["book.band_delta"]
    assert stats.events > 100
    average = stats.record_bytes / stats.events
    assert average <= MAX_BYTES_PER_DELTA, f"{average:.2f} bytes per delta"


def test_c4_written_stats_agree_with_the_store_tables(baseline: Result) -> None:
    written = baseline.run.written
    snap, delta = written["book.band_snapshot"], written["book.band_delta"]
    con = sqlite3.connect(f"file:{baseline.run.path}?mode=ro", uri=True)
    try:
        book_rows = int(con.execute("SELECT count(*) FROM book_event").fetchone()[0])
        snap_rows = int(
            con.execute("SELECT count(*) FROM book_event WHERE is_snapshot").fetchone()[0]
        )
        level_rows = int(con.execute("SELECT count(*) FROM book_level").fetchone()[0])
        event_rows = {
            str(r[0]): int(r[1])
            for r in con.execute("SELECT type, count(*) FROM events GROUP BY type")
        }
    finally:
        con.close()
    assert book_rows == snap.events + delta.events == len(baseline.spurs)
    assert snap_rows == snap.events == sum(isinstance(e, BandSnapshot) for e in baseline.spurs)
    assert level_rows == snap.level_rows + delta.level_rows
    assert level_rows == sum(
        len(e.payload.bids) + len(e.payload.asks)
        if isinstance(e, BandSnapshot)
        else len(e.payload.changes) + len(e.payload.entered)
        for e in baseline.spurs
    )
    assert snap.body_chars == 0 and delta.body_chars == 0  # band rows have no body
    assert snap.record_bytes > 0 and delta.record_bytes > 0
    for kind, n in event_rows.items():  # the events table counts match what was written
        assert written[kind].events == n
    # market data's own counters saw exactly what the store wrote
    assert baseline.run.stats_events["book.band_snapshot"] == snap.events
    assert baseline.run.stats_events["book.band_delta"] == delta.events


def test_c4_size_report_is_stable_across_runs(baseline: Result, tmp_path: Path) -> None:
    """Deterministic: a second identical run writes the same rows and bytes."""
    again = asyncio.run(play_and_read(tmp_path / "again.db", nex_frames()))
    for kind in ("book.band_snapshot", "book.band_delta"):
        assert again.run.written[kind] == baseline.run.written[kind]
