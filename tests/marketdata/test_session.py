"""S10: session core (plan docs/plans/phase1-marketdata.md, S10, MD6, MD7, CF13).

Interface under test (``polymake.marketdata.session``), assumed from the plan:

- ``Actions(send: tuple[str, ...], publish: tuple[EventBase, ...])``
- ``SessionCore(shard_id: int, run_id: UUID, cfg: MarketDataConfig, seq: SeqCounter,
  clock: Clock, *, tokens: Iterable[str], stats: MarketDataStats)``
- ``on_connected(conn_id: str)``, ``on_frame(msgs: Sequence[Msg])``, ``on_tick()``,
  ``add_tokens(tokens)``, ``remove_tokens(tokens, reason: FeedReason)``,
  ``on_disconnected(reason: FeedReason, detail: str | None)``, ``on_overflow()``,
  ``on_stop()``: each returns ``Actions``.
- ``is_awaiting(token_id: str) -> bool`` (query used to check "marks a awaiting").

Time is injected (``FixedClock`` moved by the tests, or ``StepClock``); no real clock.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import pytest

from polymake.events import (
    BookDelta,
    BookSnapshot,
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
)
from polymake.events.base import EventBase
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.frames import Malformed, Msg, parse_frame
from polymake.marketdata.mapping import SeqCounter, map_message
from polymake.marketdata.protocol import subscribe_frames, unsubscribe_frames
from polymake.marketdata.session import Actions, SessionCore
from polymake.marketdata.stats import MarketDataStats

from ..conftest import T0, FixedClock, StepClock
from .ws_helpers import CAVS, HEAT, lines

A = HEAT
B = CAVS
C = "7" * 20  # a third token, never in the fixtures
TOULOUSE_OVER = "6270573028079045942054954077592444362976286307206176856205152355119320230059"
TOULOUSE_UNDER = "95948528752652559674013055290035455600465120034590562505246042926051993810166"
FOREIGN = "9" * 20  # a token of another shard
MARKET = "0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184"
RUN_ID = UUID(int=7)
CONN = "s0.c1"
US = timedelta(microseconds=1)


def sec(n: float) -> timedelta:
    return timedelta(seconds=n)


# --- frame builders (synthetic, shaped like the recorded frames) -------------------------


def book_frame(
    token: str,
    bids: Sequence[tuple[str, str]] = (("0.48", "50"), ("0.49", "100")),
    asks: Sequence[tuple[str, str]] = (("0.51", "100"),),
) -> str:
    return json.dumps(
        {
            "market": MARKET,
            "asset_id": token,
            "timestamp": "1795983219481",
            "hash": "b0246412b564a4f377338d6e287352146e5875aa",
            "bids": [{"price": p, "size": s} for p, s in bids],
            "asks": [{"price": p, "size": s} for p, s in asks],
            "event_type": "book",
        }
    )


def delta_frame(
    token: str,
    *,
    price: str = "0.40",
    size: str = "5",
    side: str = "BUY",
    best_bid: str | None = "0.49",
    best_ask: str | None = "0.51",
    **extra: Any,
) -> str:
    entry: dict[str, Any] = {
        "asset_id": token,
        "price": price,
        "size": size,
        "side": side,
        "hash": "9a022414f3b0841572e32999f8e49d37010ef265",
        "best_bid": best_bid,
        "best_ask": best_ask,
    }
    entry.update(extra)
    return json.dumps(
        {
            "market": MARKET,
            "price_changes": [entry],
            "timestamp": "1795983222229",
            "event_type": "price_change",
        }
    )


def mismatch_delta(token: str, price: str = "0.40") -> str:
    """Model best bid stays 0.49 but the exchange reports 0.45."""
    return delta_frame(token, price=price, best_bid="0.45")


def match_delta(token: str, price: str = "0.40") -> str:
    return delta_frame(token, price=price, best_bid="0.49", best_ask="0.51")


# --- rig ---------------------------------------------------------------------------------


@dataclass
class Rig:
    core: SessionCore
    clock: FixedClock | StepClock
    stats: MarketDataStats
    cfg: MarketDataConfig
    seq: SeqCounter
    events: list[EventBase] = field(default_factory=lambda: list[EventBase]())
    sent: list[str] = field(default_factory=lambda: list[str]())
    tokens: tuple[str, ...] = (A, B)
    delta_log: list[tuple[int, str, bool]] = field(
        default_factory=lambda: list[tuple[int, str, bool]]()
    )
    """``(index in events, token, was it awaiting just before the frame)`` per delta."""

    def _on_frame(self, msgs: list[Msg]) -> Actions:
        before: dict[str, bool] = {}
        for token in self.tokens:
            with contextlib.suppress(KeyError):  # token removed from the core
                before[token] = self.core.is_awaiting(token)
        start = len(self.events)
        actions = self.take(self.core.on_frame(msgs))
        for i, ev in enumerate(actions.publish):
            if isinstance(ev, BookDelta) and ev.payload.token_id in before:
                token = ev.payload.token_id
                self.delta_log.append((start + i, token, before[token]))
        return actions

    def checked_deltas(self, token: str) -> int:
        return sum(1 for _, t, awaiting in self.delta_log if t == token and not awaiting)

    def take(self, actions: Actions) -> Actions:
        self.events.extend(actions.publish)
        self.sent.extend(actions.send)
        return actions

    def connect(self, conn: str = CONN) -> Actions:
        return self.take(self.core.on_connected(conn))

    def frame(self, *texts: str) -> Actions:
        msgs: list[Msg] = []
        for text in texts:
            msgs.extend(parse_frame(text))
        return self._on_frame(msgs)

    def msgs(self, *msgs: Msg) -> Actions:
        return self._on_frame(list(msgs))

    def tick(self, at: datetime | None = None) -> Actions:
        if at is not None:
            assert isinstance(self.clock, FixedClock)
            self.clock.set(at)
        return self.take(self.core.on_tick())

    def at(self, when: datetime) -> None:
        assert isinstance(self.clock, FixedClock)
        self.clock.set(when)

    def connect_with_snapshots(self, tokens: Iterable[str] = (A, B)) -> None:
        self.connect()
        for token in tokens:
            self.frame(book_frame(token))


def statuses(actions: Actions | Iterable[EventBase]) -> list[FeedStatusPayload]:
    events = actions.publish if isinstance(actions, Actions) else actions
    return [e.payload for e in events if isinstance(e, FeedStatus)]


def resyncs(actions: Actions | Iterable[EventBase]) -> list[FeedStatusPayload]:
    return [p for p in statuses(actions) if p.kind is FeedStatusKind.RESYNC_REQUESTED]


# --- CF13 gap rule (test-only; the S14 helper is not available here) ---------------------


def gap_validity(events: Sequence[EventBase]) -> tuple[list[bool], list[str]]:
    """Per book event: was its token inside a valid window? Plus ``local_seq`` breaks."""
    valid: dict[str, bool] = {}
    last: dict[str, int] = {}
    out: list[bool] = []
    breaks: list[str] = []
    for ev in events:
        if isinstance(ev, BookSnapshot | BookDelta):
            p = ev.payload
            prev = last.get(p.token_id)
            if prev is not None and p.local_seq != prev + 1:
                breaks.append(f"{p.token_id[:6]}: {prev} -> {p.local_seq}")
                valid[p.token_id] = False
            last[p.token_id] = p.local_seq
            if isinstance(ev, BookSnapshot):
                valid[p.token_id] = True
            out.append(valid.get(p.token_id, False))
        elif isinstance(ev, FeedStatus):
            fp = ev.payload
            if fp.kind in (FeedStatusKind.STARTED, FeedStatusKind.STOPPED):
                valid = dict.fromkeys(valid, False)
            elif fp.kind in (
                FeedStatusKind.RESYNC_REQUESTED,
                FeedStatusKind.UNSUBSCRIBED,
                FeedStatusKind.DISCONNECTED,
            ):
                for token in fp.token_ids:
                    valid[token] = False
    return out, breaks


# --- fixtures ----------------------------------------------------------------------------


@pytest.fixture
def make_rig() -> Iterator[Callable[..., Rig]]:
    """Builds rigs; on teardown checks CF13 (criterion 18)."""
    made: list[Rig] = []

    def build(
        *,
        tokens: Iterable[str] = (A, B),
        cfg: MarketDataConfig | None = None,
        step: bool = False,
        shard_id: int = 0,
    ) -> Rig:
        the_cfg = cfg or MarketDataConfig()
        clock: FixedClock | StepClock = StepClock(T0) if step else FixedClock(T0)
        stats = MarketDataStats(started_at=T0)
        seq = SeqCounter()
        core = SessionCore(shard_id, RUN_ID, the_cfg, seq, clock, tokens=tokens, stats=stats)
        rig = Rig(core=core, clock=clock, stats=stats, cfg=the_cfg, seq=seq, tokens=tuple(tokens))
        made.append(rig)
        return rig

    yield build

    for rig in made:
        _, breaks = gap_validity(rig.events)
        assert breaks == [], f"CF13: local_seq discontinuity {breaks}"
        # CF13 vs the core's own state: a delta is outside a gap exactly when its token
        # was not awaiting when the frame arrived.
        valid, _ = gap_validity(rig.events)
        book_idx = [k for k, e in enumerate(rig.events) if isinstance(e, BookSnapshot | BookDelta)]
        valid_at = dict(zip(book_idx, valid, strict=True))
        for index, token, awaiting in rig.delta_log:
            assert valid_at[index] == (not awaiting), (
                f"CF13 says {'valid' if valid_at[index] else 'gap'} but core awaiting={awaiting}"
                f" for {token[:6]} at event {index}"
            )


# --- 1. connect --------------------------------------------------------------------------


def test_c1_connect_sends_one_opening_frame_and_publishes_connected(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(step=True)
    actions = rig.connect("s0.c1")
    assert len(actions.send) == 1
    frame = cast("dict[str, Any]", json.loads(actions.send[0]))
    assert set(frame["assets_ids"]) == {A, B}
    assert frame["type"] == "market"
    assert frame["custom_feature_enabled"] is True
    assert len(actions.publish) == 1
    (ev,) = actions.publish
    assert isinstance(ev, FeedStatus)
    p = ev.payload
    assert p.kind is FeedStatusKind.CONNECTED
    assert p.token_ids == tuple(sorted((A, B)))
    assert p.connection_id == "s0.c1"
    assert p.run_id == RUN_ID
    assert ev.ts == T0


def test_c1_connect_marks_every_token_awaiting(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect()
    assert rig.core.is_awaiting(A)
    assert rig.core.is_awaiting(B)


def test_c1_connect_with_many_tokens_sends_opening_then_subscribe_frames(
    make_rig: Callable[..., Rig],
) -> None:
    tokens = [f"{i:03d}" for i in range(150)]
    rig = make_rig(tokens=tokens)
    actions = rig.connect()
    assert len(actions.send) == 2  # max_tokens_per_frame = 100
    assert json.loads(actions.send[1])["operation"] == "subscribe"
    (p,) = statuses(actions)
    assert p.token_ids == tuple(sorted(tokens))


def test_c1_connect_resets_books_and_backstops(make_rig: Callable[..., Rig]) -> None:
    """A mismatch episode from a previous connection must not survive on_connected."""
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.at(T0 + sec(1))
    rig.frame(mismatch_delta(A))
    rig.take(rig.core.on_disconnected(FeedReason.SERVER_CLOSE, None))
    rig.at(T0 + sec(2))
    rig.connect("s0.c2")
    rig.frame(book_frame(A), book_frame(B))
    # The old episode began at T0+1s; it would be due at T0+61s+1us if it had survived.
    assert resyncs(rig.tick(T0 + sec(61) + US)) == []
    assert rig.stats.snapshot_diff_levels == 0  # book was reset: first snapshot has no base


# --- 2. array reply ----------------------------------------------------------------------


def _session_rows() -> list[dict[str, Any]]:
    return lines("session_nba_ml.jsonl")


def _session_recv() -> list[str]:
    return [cast("str", r["data"]) for r in _session_rows() if r["dir"] == "recv"]


def test_c2_array_reply_publishes_snapshots_with_seq_1(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(step=True)
    rig.connect()
    actions = rig.frame(_session_recv()[0])
    snaps = [e for e in actions.publish if isinstance(e, BookSnapshot)]
    assert {s.payload.token_id for s in snaps} == {A, B}
    assert all(s.payload.local_seq == 1 for s in snaps)
    assert not rig.core.is_awaiting(A)
    assert not rig.core.is_awaiting(B)
    assert statuses(actions) == []


# --- 3. fixture replay -------------------------------------------------------------------


def test_c3_first_200_frames_publish_in_order_with_contiguous_seq(
    make_rig: Callable[..., Rig],
) -> None:
    recv = _session_recv()
    rig = make_rig(step=True)
    rig.connect()
    rig.frame(recv[0])
    n_before = len(rig.events)
    for text in recv[1:201]:
        rig.frame(text)
    published = rig.events[n_before:]

    # Reference: S5 mapped directly, one frame at a time, with its own counter.
    ref_seq = SeqCounter()
    ref_clock = StepClock(T0)
    expected: list[EventBase] = []
    for text in recv[:201]:
        for msg in parse_frame(text):
            expected.extend(
                map_message(msg, subscribed={A, B}, seq=ref_seq, clock=ref_clock).events
            )
    expected = expected[n_before - 1 :]  # drop the 2 reply snapshots (CONNECTED is separate)
    assert [(e.type, e.payload) for e in published] == [(e.type, e.payload) for e in expected]
    assert resyncs(rig.events) == []
    assert any(isinstance(e, BookDelta) for e in published)

    for token in (A, B):
        seqs = [
            e.payload.local_seq
            for e in rig.events
            if isinstance(e, BookSnapshot | BookDelta) and e.payload.token_id == token
        ]
        assert seqs == list(range(1, len(seqs) + 1))


def test_c3_pong_frames_publish_nothing(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    n = len(rig.events)
    actions = rig.frame("PONG")
    assert actions.publish == ()
    assert actions.send == ()
    assert len(rig.events) == n


# --- 4. add_tokens -----------------------------------------------------------------------


def test_c4_add_tokens_while_connected(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    actions = rig.take(rig.core.add_tokens({C}))
    assert actions.send == subscribe_frames([C], rig.cfg)
    assert json.loads(actions.send[0]) == {"assets_ids": [C], "operation": "subscribe"}
    (p,) = statuses(actions)
    assert p.kind is FeedStatusKind.SUBSCRIBED
    assert p.token_ids == (C,)
    assert p.connection_id == CONN
    assert rig.core.is_awaiting(C)
    assert not rig.core.is_awaiting(A)


def test_c4_add_tokens_while_disconnected_then_connect(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    actions = rig.take(rig.core.add_tokens({C}))
    assert actions.send == ()
    assert actions.publish == ()
    opening = rig.connect()
    frame = json.loads(opening.send[0])
    assert set(frame["assets_ids"]) == {A, B, C}
    (p,) = statuses(opening)
    assert p.token_ids == tuple(sorted((A, B, C)))


def test_c4_add_tokens_after_disconnect_only_records(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.take(rig.core.on_disconnected(FeedReason.SERVER_CLOSE, None))
    actions = rig.take(rig.core.add_tokens({C}))
    assert (actions.send, actions.publish) == ((), ())
    assert set(json.loads(rig.connect("s0.c2").send[0])["assets_ids"]) == {A, B, C}


# --- 5. remove_tokens --------------------------------------------------------------------


def test_c5_remove_tokens_unsubscribes_and_forgets(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    actions = rig.take(rig.core.remove_tokens({A}, FeedReason.LIFECYCLE))
    assert actions.send == (
        json.dumps({"assets_ids": [A], "operation": "unsubscribe"}, separators=(",", ":")),
    )
    (p,) = statuses(actions)
    assert p.kind is FeedStatusKind.UNSUBSCRIBED
    assert p.token_ids == (A,)
    assert p.reason is FeedReason.LIFECYCLE
    # Later frames for a publish nothing (dropped as unsubscribed_asset by S5).
    after = rig.frame(delta_frame(A), book_frame(A))
    assert after.publish == ()
    assert rig.stats.dropped_by_reason.get("unsubscribed_asset", 0) >= 2
    # b is untouched.
    assert len(rig.frame(match_delta(B)).publish) == 1


def test_c5_removed_token_is_not_in_later_disconnect_scope(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.take(rig.core.remove_tokens({A}, FeedReason.SCOPE))
    (p,) = statuses(rig.take(rig.core.on_disconnected(FeedReason.ERROR, "boom")))
    assert p.token_ids == (B,)


def test_c5_remove_tokens_while_disconnected_publishes_nothing(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    actions = rig.take(rig.core.remove_tokens({A}, FeedReason.LIFECYCLE))
    assert (actions.send, actions.publish) == ((), ())
    assert set(json.loads(rig.connect().send[0])["assets_ids"]) == {B}


# --- 6 to 10. drift backstop -------------------------------------------------------------


def _three_mismatches(rig: Rig) -> None:
    for i, price in enumerate(("0.40", "0.39", "0.38"), start=1):
        rig.at(T0 + sec(i))
        actions = rig.frame(mismatch_delta(A, price))
        assert len(actions.publish) == 1
        assert isinstance(actions.publish[0], BookDelta)
        assert resyncs(actions) == []


def test_c6_backstop_fires_after_60s_and_not_before(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()  # snapshot for a at T0
    _three_mismatches(rig)
    assert rig.stats.bbo_mismatch_total == 3
    assert rig.stats.bbo_mismatch_by_token[A] == 3
    assert resyncs(rig.events) == []

    assert rig.tick(T0 + sec(61)).publish == ()  # episode began at T0+1s: not yet exceeded
    actions = rig.tick(T0 + sec(61) + US)
    (p,) = resyncs(actions)
    assert p.token_ids == (A,)
    assert p.reason is FeedReason.BBO_MISMATCH
    assert p.connection_id == CONN
    assert actions.send == (*unsubscribe_frames([A], rig.cfg), *subscribe_frames([A], rig.cfg))
    assert json.loads(actions.send[0])["operation"] == "unsubscribe"
    assert json.loads(actions.send[1])["operation"] == "subscribe"
    assert rig.core.is_awaiting(A)
    assert not rig.core.is_awaiting(B)
    assert rig.stats.resyncs_by_reason.get("bbo_mismatch", 0) == 1


def test_c6_mismatch_alone_triggers_no_resync_at_any_delta(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    for i in range(1, 200):
        rig.at(T0 + sec(i))
        assert resyncs(rig.frame(mismatch_delta(A, f"0.{i % 30 + 10}"))) == []  # no tick


def test_c6_crossed_book_reason(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.at(T0 + sec(1))
    # BUY 0.52 x 5 crosses the model's ask at 0.51.
    rig.frame(delta_frame(A, price="0.52", size="5", best_bid="0.52", best_ask="0.51"))
    assert rig.stats.crossed_total == 1
    assert rig.stats.crossed_by_token[A] == 1
    assert resyncs(rig.tick(T0 + sec(61))) == []
    (p,) = resyncs(rig.tick(T0 + sec(61) + US))
    assert p.reason is FeedReason.CROSSED_BOOK


def test_c6_delta_for_awaiting_token_published_but_not_checked(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect()  # a and b awaiting
    actions = rig.frame(mismatch_delta(A))
    assert [type(e) for e in actions.publish] == [BookDelta]
    assert rig.stats.bbo_mismatch_total == 0
    assert rig.core.is_awaiting(A)
    # No episode was opened, so no backstop resync later (only snapshot timeouts).
    rig.frame(book_frame(A), book_frame(B))
    assert resyncs(rig.tick(T0 + sec(200))) == []


def test_c7_unprompted_snapshot_ends_the_episode(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    _three_mismatches(rig)
    rig.at(T0 + sec(30))
    rig.frame(book_frame(A))
    for s in range(31, 121):
        assert resyncs(rig.tick(T0 + sec(s))) == []
    assert not rig.core.is_awaiting(A)


def test_c8_match_delta_ends_the_episode(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    _three_mismatches(rig)
    rig.at(T0 + sec(20))
    rig.frame(match_delta(A, "0.37"))
    assert resyncs(rig.tick(T0 + sec(70))) == []
    assert resyncs(rig.tick(T0 + sec(200))) == []


def _resync_a_at_61s(rig: Rig) -> datetime:
    rig.connect_with_snapshots()
    _three_mismatches(rig)
    when = T0 + sec(61) + US
    assert len(resyncs(rig.tick(when))) == 1
    return when


def test_c9_min_resync_interval_default_allows_second_resync(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    _resync_a_at_61s(rig)
    rig.at(T0 + sec(62))
    rig.frame(book_frame(A))
    rig.at(T0 + sec(63))
    rig.frame(mismatch_delta(A))
    assert resyncs(rig.tick(T0 + sec(123))) == []  # 60 s exactly since the episode began
    (p,) = resyncs(rig.tick(T0 + sec(124)))
    assert p.reason is FeedReason.BBO_MISMATCH
    assert p.token_ids == (A,)


def test_c9_min_resync_interval_120s_defers_second_resync(make_rig: Callable[..., Rig]) -> None:
    cfg = MarketDataConfig(min_resync_interval=sec(120))
    rig = make_rig(cfg=cfg)
    last = _resync_a_at_61s(rig)
    rig.at(T0 + sec(62))
    rig.frame(book_frame(A))
    rig.at(T0 + sec(63))
    rig.frame(mismatch_delta(A))
    for s in (124, 150, 181):
        assert resyncs(rig.tick(T0 + sec(s))) == []
    assert last + sec(120) == T0 + sec(181) + US
    (p,) = resyncs(rig.tick(T0 + sec(181) + US))
    assert p.reason is FeedReason.BBO_MISMATCH


def test_c10_quiet_mismatched_token_is_caught_by_tick(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.at(T0 + sec(1))
    rig.frame(mismatch_delta(A))
    assert resyncs(rig.tick(T0 + sec(61))) == []
    (p,) = resyncs(rig.tick(T0 + sec(61) + US))
    assert p.token_ids == (A,)
    assert p.reason is FeedReason.BBO_MISMATCH


def test_backstop_is_per_token(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.at(T0 + sec(1))
    rig.frame(mismatch_delta(A))
    rig.at(T0 + sec(40))
    rig.frame(mismatch_delta(B))
    (p,) = resyncs(rig.tick(T0 + sec(61) + US))
    assert p.token_ids == (A,)  # b's episode is only 21 s old
    (q,) = resyncs(rig.tick(T0 + sec(100) + US))
    assert q.token_ids == (B,)


def test_backstop_after_resync_needs_a_new_episode(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    _resync_a_at_61s(rig)
    rig.frame(book_frame(A))  # snapshot answers the resync
    assert resyncs(rig.tick(T0 + sec(500))) == []


# --- 11. drift_cases replay --------------------------------------------------------------


def _ns_to_dt(ns: int) -> datetime:
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=ns // 1000)


def _asset_ids(msgs: Iterable[Msg]) -> set[str]:
    ids: set[str] = set()
    for m in msgs:
        asset_id = getattr(m, "asset_id", None)
        if isinstance(asset_id, str):
            ids.add(asset_id)
        for entry in getattr(m, "entries", ()):
            ids.add(entry.asset_id)
    return ids


def test_c11_drift_cases_replay_gives_no_drift_resyncs(make_rig: Callable[..., Rig]) -> None:
    rows = lines("drift_cases.jsonl")
    tokens: set[str] = set()
    for r in rows:
        if r["dir"] == "recv":
            tokens |= _asset_ids(parse_frame(cast("str", r["data"])))
    assert len(tokens) >= 10
    rig = make_rig(tokens=tokens)
    clock = rig.clock
    assert isinstance(clock, FixedClock)
    first = next(r for r in rows if r["dir"] == "recv")
    clock.set(_ns_to_dt(int(first["recv_ns"])))
    rig.connect()
    for r in rows:
        if r["dir"] != "recv":
            continue
        clock.set(_ns_to_dt(int(r["recv_ns"])))
        rig.tick()
        rig.frame(cast("str", r["data"]))
    rig.tick()

    drift = [
        p
        for p in resyncs(rig.events)
        if p.reason in (FeedReason.BBO_MISMATCH, FeedReason.CROSSED_BOOK)
    ]
    assert drift == []  # README: 0 under the sentinel rule (the literal rule would give 2)
    # The replay did check deltas: the real episodes of the README were seen.
    assert rig.stats.bbo_mismatch_total + rig.stats.crossed_total >= 5
    # The Toulouse tokens (sentinel artefact episodes) had deltas applied and checked.
    for toulouse in (TOULOUSE_OVER, TOULOUSE_UNDER):
        assert rig.checked_deltas(toulouse) > 0


# --- 12. snapshot timeout ----------------------------------------------------------------


def test_c12_snapshot_timeout_and_retries(
    make_rig: Callable[..., Rig], caplog: pytest.LogCaptureFixture
) -> None:
    rig = make_rig()
    rig.connect()  # awaiting since T0
    rig.frame(book_frame(B))  # b answered; a still awaiting

    assert rig.tick(T0 + sec(59)).publish == ()
    assert rig.tick(T0 + sec(59)).send == ()

    for retry, at in enumerate((60, 120, 180), start=1):
        actions = rig.tick(T0 + sec(at))
        (p,) = resyncs(actions)
        assert p.token_ids == (A,)
        assert p.reason is FeedReason.SNAPSHOT_TIMEOUT
        assert actions.send == (
            *unsubscribe_frames([A], rig.cfg),
            *subscribe_frames([A], rig.cfg),
        )
        assert rig.stats.resyncs_by_reason.get("snapshot_timeout", 0) == retry
        assert rig.tick(T0 + sec(at + 59)).publish == ()  # the clock restarts at each retry

    assert rig.stats.snapshot_retries_exhausted == 0
    with caplog.at_level(logging.DEBUG):
        actions = rig.tick(T0 + sec(240))
    assert (actions.send, actions.publish) == ((), ())
    assert rig.stats.snapshot_retries_exhausted == 1
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert rig.core.is_awaiting(A)  # stays in a gap until the next connect


def test_c12_exhausted_token_recovers_on_snapshot(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(cfg=MarketDataConfig(max_snapshot_retries=0))
    rig.connect()
    rig.frame(book_frame(B))
    assert rig.tick(T0 + sec(60)).publish == ()
    assert rig.stats.snapshot_retries_exhausted == 1
    rig.frame(book_frame(A))
    assert not rig.core.is_awaiting(A)


def test_c12_connect_resets_retry_count(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect()
    rig.frame(book_frame(B))
    for at in (60, 120, 180):
        rig.tick(T0 + sec(at))
    rig.take(rig.core.on_disconnected(FeedReason.SERVER_CLOSE, None))
    rig.at(T0 + sec(200))
    rig.connect("s0.c2")
    rig.frame(book_frame(B))
    (p,) = resyncs(rig.tick(T0 + sec(260)))
    assert p.reason is FeedReason.SNAPSHOT_TIMEOUT
    assert p.connection_id == "s0.c2"


def test_c12_snapshot_before_timeout_prevents_resync(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect()
    rig.at(T0 + sec(59))
    rig.frame(book_frame(A), book_frame(B))
    assert resyncs(rig.tick(T0 + sec(300))) == []


# --- 13. disconnect and reconnect --------------------------------------------------------


def test_c13_disconnect_then_reconnect_continues_local_seq(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    actions = rig.take(rig.core.on_disconnected(FeedReason.SERVER_CLOSE, "1006"))
    (p,) = statuses(actions)
    assert p.kind is FeedStatusKind.DISCONNECTED
    assert p.token_ids == tuple(sorted((A, B)))
    assert p.reason is FeedReason.SERVER_CLOSE
    assert p.detail == "1006"
    assert p.connection_id == CONN
    assert rig.core.is_awaiting(A)
    assert rig.core.is_awaiting(B)

    rig.connect("s0.c2")
    actions = rig.frame(book_frame(A))
    (snap,) = actions.publish
    assert isinstance(snap, BookSnapshot)
    assert snap.payload.local_seq == 2
    assert not rig.core.is_awaiting(A)


def test_c13_delta_after_reconnect_before_snapshot_is_not_checked(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.take(rig.core.on_disconnected(FeedReason.ERROR, None))
    rig.connect("s0.c2")
    rig.frame(mismatch_delta(A))
    assert rig.stats.bbo_mismatch_total == 0


# --- 14. parse errors --------------------------------------------------------------------


def test_c14_invalid_level_gives_immediate_parse_error_resync(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    actions = rig.frame(delta_frame(A, price="1.5"))  # S5 drops it as invalid_level
    (p,) = resyncs(actions)
    assert p.token_ids == (A,)
    assert p.reason is FeedReason.PARSE_ERROR
    assert actions.send == (*unsubscribe_frames([A], rig.cfg), *subscribe_frames([A], rig.cfg))
    assert rig.core.is_awaiting(A)
    assert not rig.core.is_awaiting(B)
    assert rig.stats.dropped_by_reason.get("invalid_level", 0) >= 1


def test_c14_malformed_price_change_resyncs_its_assets(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    bad = json.dumps(
        {
            "market": MARKET,
            "price_changes": [
                {"asset_id": A, "price": "abc", "size": "1", "side": "BUY"},
                {"asset_id": B, "price": "abc", "size": "1", "side": "SELL"},
            ],
            "timestamp": "1795983222229",
            "event_type": "price_change",
        }
    )
    (msg,) = parse_frame(bad)
    assert isinstance(msg, Malformed)
    assert set(msg.asset_ids) == {A, B}
    (p,) = resyncs(rig.msgs(msg))
    assert p.token_ids == (A, B)
    assert p.reason is FeedReason.PARSE_ERROR
    assert rig.stats.dropped_by_reason.get("malformed", 0) >= 1


def test_c14_malformed_book_resyncs_its_asset(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    (p,) = resyncs(rig.msgs(_malformed("book", (A,))))
    assert p.token_ids == (A,)
    assert p.reason is FeedReason.PARSE_ERROR


def test_c14_malformed_without_asset_ids_only_counts(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    for text in ('{"event_type":"price_change"}', "not json", '{"foo":1}'):
        actions = rig.frame(text)
        assert (actions.send, actions.publish) == ((), ())
    assert rig.stats.dropped_by_reason.get("malformed", 0) == 3
    assert not rig.core.is_awaiting(A)


def test_c14_malformed_other_event_type_does_not_resync(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    actions = rig.msgs(_malformed("last_trade_price", (A,)))
    assert (actions.send, actions.publish) == ((), ())
    assert rig.stats.dropped_by_reason.get("malformed", 0) == 1


def test_c14_parse_error_resync_is_published_after_the_frame_events(
    make_rig: Callable[..., Rig],
) -> None:
    """A frame with one good and one bad entry: the good delta first, then the resync."""
    rig = make_rig()
    rig.connect_with_snapshots()
    frame = json.dumps(
        {
            "market": MARKET,
            "price_changes": [
                {
                    "asset_id": B,
                    "price": "0.4",
                    "size": "5",
                    "side": "BUY",
                    "hash": "h",
                    "best_bid": "0.49",
                    "best_ask": "0.51",
                },
                {
                    "asset_id": A,
                    "price": "1.5",
                    "size": "5",
                    "side": "BUY",
                    "hash": "h",
                    "best_bid": "0.49",
                    "best_ask": "0.51",
                },
            ],
            "timestamp": "1795983222229",
            "event_type": "price_change",
        }
    )
    actions = rig.frame(frame)
    kinds = [type(e) for e in actions.publish]
    assert kinds == [BookDelta, FeedStatus]
    assert [p.token_ids for p in resyncs(actions)] == [(A,)]


def _malformed(event_type: str | None, ids: tuple[str, ...]) -> Malformed:
    return Malformed(error="synthetic", raw="{}", event_type=event_type, asset_ids=ids)


# --- 15. unprompted snapshot diff --------------------------------------------------------


def test_c15_snapshot_diff_levels_counted_and_book_replaced(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    assert rig.stats.snapshot_diff_levels == 0  # a first snapshot has no base to compare
    # base bids {0.48: 50, 0.49: 100}, asks {0.51: 100}
    # new  bids {0.47: 10, 0.49: 120}, asks {0.51: 100}: 0.49 size, 0.48 gone, 0.47 new
    new = book_frame(A, bids=(("0.47", "10"), ("0.49", "120")), asks=(("0.51", "100"),))
    actions = rig.frame(new)
    assert statuses(actions) == []
    assert [type(e) for e in actions.publish] == [BookSnapshot]
    assert rig.stats.snapshot_diff_levels == 3
    # An identical snapshot adds nothing.
    rig.frame(new)
    assert rig.stats.snapshot_diff_levels == 3
    # The model was replaced: a delta that matches the NEW book gives no mismatch.
    rig.frame(delta_frame(A, price="0.40", best_bid="0.49", best_ask="0.51"))
    assert rig.stats.bbo_mismatch_total == 0
    # The diff is against the model with deltas applied: re-sending `new` drops the 0.40 bid.
    rig.frame(new)
    assert rig.stats.snapshot_diff_levels == 4


def test_c15_snapshot_after_resync_has_no_diff_base_noise(make_rig: Callable[..., Rig]) -> None:
    """The first snapshot after connect (NoBase) must not raise or count."""
    rig = make_rig()
    rig.connect()
    rig.frame(book_frame(A, bids=(("0.1", "1"),), asks=(("0.9", "1"),)))
    assert rig.stats.snapshot_diff_levels == 0


# --- 16. overflow ------------------------------------------------------------------------


def test_c16_overflow_resyncs_every_token_ignoring_min_interval(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    _three_mismatches(rig)  # clock now T0+3s
    rig.tick(T0 + sec(61) + US)  # a resyncs
    rig.at(T0 + sec(62))
    actions = rig.take(rig.core.on_overflow())  # < min_resync_interval (30 s) later
    (p,) = resyncs(actions)
    assert p.token_ids == tuple(sorted((A, B)))
    assert p.reason is FeedReason.BACKPRESSURE
    assert actions.send == (
        *unsubscribe_frames(sorted((A, B)), rig.cfg),
        *subscribe_frames(sorted((A, B)), rig.cfg),
    )
    assert rig.core.is_awaiting(A)
    assert rig.core.is_awaiting(B)
    assert rig.stats.resyncs_by_reason.get("backpressure", 0) == 1


def test_c16_overflow_twice_in_a_row_resyncs_twice(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    assert len(resyncs(rig.take(rig.core.on_overflow()))) == 1
    assert len(resyncs(rig.take(rig.core.on_overflow()))) == 1


# --- 17. no periodic resync --------------------------------------------------------------


def test_c17_no_periodic_resync_over_24h(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    end = T0 + timedelta(hours=24)
    now = T0
    n = 0
    while now < end:
        now += sec(1)
        actions = rig.tick(now)
        assert (actions.send, actions.publish) == ((), ())
        n += 1
    assert n == 86_400
    assert rig.stats.resyncs_by_reason == {}


# --- 20. empty scope ---------------------------------------------------------------------


def test_c20_empty_scope_publishes_nothing(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.take(rig.core.remove_tokens({A, B}, FeedReason.LIFECYCLE))
    n = len(statuses(rig.events))
    for call in (
        lambda: rig.core.on_overflow(),
        lambda: rig.core.on_tick(),
        lambda: rig.core.on_disconnected(FeedReason.SERVER_CLOSE, "1006"),
        lambda: rig.core.on_stop(),
    ):
        actions = rig.take(call())
        assert statuses(actions) == []
    assert len(statuses(rig.events)) == n


def test_c20_empty_scope_stop_and_disconnect_each_alone(make_rig: Callable[..., Rig]) -> None:
    calls: list[Callable[[Rig], Actions]] = [
        lambda r: r.core.on_stop(),
        lambda r: r.core.on_disconnected(FeedReason.PING_TIMEOUT, None),
        lambda r: r.core.on_overflow(),
    ]
    for call in calls:
        rig = make_rig()
        rig.connect_with_snapshots()
        rig.take(rig.core.remove_tokens({A, B}, FeedReason.SCOPE))
        assert statuses(rig.take(call(rig))) == []


def test_c20_no_resync_for_empty_scope_from_parse_errors(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.take(rig.core.remove_tokens({A, B}, FeedReason.LIFECYCLE))
    actions = rig.msgs(_malformed("book", (A, B)))
    assert statuses(actions) == []
    assert actions.send == ()


def test_c20_partial_removal_reports_only_remaining(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.take(rig.core.remove_tokens({A}, FeedReason.LIFECYCLE))
    (p,) = resyncs(rig.take(rig.core.on_overflow()))
    assert p.token_ids == (B,)


# --- 21. parse-error token cleaning ------------------------------------------------------


def test_c21_ids_are_deduplicated_and_sorted(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    (p,) = resyncs(rig.msgs(_malformed("price_change", (B, A, B, A))))
    assert p.token_ids == tuple(sorted((A, B)))
    assert p.reason is FeedReason.PARSE_ERROR


def test_c21_repeated_id_gives_one_entry(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    (p,) = resyncs(rig.msgs(_malformed("book", (A, A, A))))
    assert p.token_ids == (A,)


def test_c21_foreign_ids_are_ignored(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    (p,) = resyncs(rig.msgs(_malformed("price_change", (FOREIGN, A))))
    assert p.token_ids == (A,)
    actions = rig.msgs(_malformed("book", (FOREIGN,)))
    assert (actions.send, actions.publish) == ((), ())


def test_c21_resync_sends_only_core_tokens(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    actions = rig.msgs(_malformed("book", (FOREIGN, B)))
    assert actions.send == (*unsubscribe_frames([B], rig.cfg), *subscribe_frames([B], rig.cfg))


# --- on_stop / misc ----------------------------------------------------------------------


def test_stop_while_connected_publishes_disconnected_shutdown(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    (p,) = statuses(rig.take(rig.core.on_stop()))
    assert p.kind is FeedStatusKind.DISCONNECTED
    assert p.reason is FeedReason.SHUTDOWN
    assert p.token_ids == tuple(sorted((A, B)))


def test_stop_while_not_connected_publishes_nothing(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    actions = rig.take(rig.core.on_stop())
    assert (actions.send, actions.publish) == ((), ())
    rig.connect()
    rig.take(rig.core.on_disconnected(FeedReason.ERROR, None))
    assert rig.take(rig.core.on_stop()).publish == ()


def test_ticks_while_disconnected_do_nothing(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    actions = rig.tick(T0 + sec(1000))
    assert (actions.send, actions.publish) == ((), ())


def test_feed_status_ts_comes_from_the_clock(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.at(T0 + sec(5))
    rig.connect()
    rig.at(T0 + sec(9))
    rig.take(rig.core.on_overflow())
    stamps = [e.ts for e in rig.events if isinstance(e, FeedStatus)]
    assert stamps == [T0 + sec(5), T0 + sec(9)]


# --- 18. CF13 gap rule, scripted ---------------------------------------------------------


def test_c18_gap_rule_on_a_scripted_sequence(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect()
    rig.frame(book_frame(A))
    rig.frame(match_delta(A, "0.41"))  # valid
    rig.at(T0 + sec(1))
    rig.frame(mismatch_delta(A))
    rig.tick(T0 + sec(61) + US)  # resync a: gap opens
    rig.frame(match_delta(A, "0.42"))  # published but a is awaiting: in a gap
    rig.frame(book_frame(A))  # gap ends
    rig.frame(match_delta(A, "0.43"))  # valid again
    valid, breaks = gap_validity(rig.events)
    book_events = [e for e in rig.events if isinstance(e, BookSnapshot | BookDelta)]
    assert breaks == []
    assert len(valid) == len(book_events) == 6
    assert valid == [True, True, True, False, True, True]


# --- 22, 23. parse-error loop is bounded; fail loudly (MD12) -----------------------------


def bad_book_frame(token: str) -> str:
    """A book whose only bid is out of range: S5 publishes the snapshot, drops the level."""
    return book_frame(token, bids=(("1.5", "10"),))


def bad_price_change(token: str) -> str:
    return delta_frame(token, price="1.5")


def test_c22_malformed_book_on_awaiting_token_counts_and_resyncs_again(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect()  # a awaiting
    for _ in range(3):
        actions = rig.msgs(_malformed("book", (A,)))
        (p,) = resyncs(actions)
        assert p.token_ids == (A,)
        assert p.reason is FeedReason.PARSE_ERROR
        assert actions.fatal is None
        assert rig.core.is_awaiting(A)


def test_c22_invalid_level_snapshot_on_awaiting_token_resyncs_again(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect()
    for _ in range(3):
        actions = rig.frame(bad_book_frame(A))
        (p,) = resyncs(actions)
        assert p.token_ids == (A,)
        assert p.reason is FeedReason.PARSE_ERROR
        assert actions.fatal is None


def test_c22_malformed_price_change_on_awaiting_token_neither_counts_nor_resyncs(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect()  # a awaiting
    for _ in range(10):  # far more than max_snapshot_retries
        actions = rig.msgs(_malformed("price_change", (A,)))
        assert resyncs(actions) == []
        assert actions.send == ()
        assert actions.fatal is None
    # It did not use up the budget: three failed replies are still survivable.
    for _ in range(3):
        actions = rig.msgs(_malformed("book", (A,)))
        assert actions.fatal is None
        assert len(resyncs(actions)) == 1


def test_c22_invalid_level_price_change_on_awaiting_token_does_not_resync(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect()
    actions = rig.frame(bad_price_change(A))
    assert resyncs(actions) == []
    assert actions.fatal is None


def test_c22_clean_snapshot_resets_the_count(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect()
    for _ in range(3):
        rig.msgs(_malformed("book", (A,)))
    rig.frame(book_frame(A))  # clean snapshot: count back to 0
    for _ in range(3):
        actions = rig.msgs(_malformed("book", (A,)))
        assert actions.fatal is None
        assert len(resyncs(actions)) == 1


def test_c22_counts_are_per_token(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect()
    for _ in range(3):
        rig.msgs(_malformed("book", (A,)))
    for _ in range(3):
        actions = rig.msgs(_malformed("book", (B,)))
        assert actions.fatal is None


def test_c22_parse_error_on_live_token_counts_as_first_failure(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.msgs(_malformed("price_change", (A,)))  # first failure, a now awaiting
    for _ in range(2):
        actions = rig.msgs(_malformed("book", (A,)))  # failures 2 and 3
        assert actions.fatal is None
    assert rig.msgs(_malformed("book", (A,))).fatal is not None  # failure 4


def test_c23_fourth_consecutive_failure_is_fatal(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect()
    for _ in range(3):
        assert rig.msgs(_malformed("book", (A,))).fatal is None
    n_status = len(statuses(rig.events))
    actions = rig.msgs(_malformed("book", (A,)))
    assert actions.fatal is not None
    assert "book" in actions.fatal
    assert A in actions.fatal
    assert actions.send == ()
    assert resyncs(actions) == []
    assert actions.publish == ()  # the core publishes nothing extra
    assert len(statuses(rig.events)) == n_status


def test_c23_fatal_names_price_change_event_type_and_token(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    actions = rig.msgs(_malformed("price_change", (B,)))  # live token: failure 1
    assert actions.fatal is None
    for _ in range(2):
        rig.msgs(_malformed("book", (B,)))
    fatal = rig.msgs(_malformed("book", (B,))).fatal
    assert fatal is not None
    assert B in fatal


def test_c23_live_token_price_change_failures_with_clean_snapshots_never_fatal(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    for _ in range(20):
        assert rig.msgs(_malformed("price_change", (A,))).fatal is None
        rig.frame(book_frame(A))


def test_c23_single_bad_frame_then_clean_snapshot_never_goes_fatal(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    for _ in range(10):
        assert rig.frame(bad_price_change(A)).fatal is None
        assert rig.frame(book_frame(A)).fatal is None


def test_c23_fatal_defaults_to_none() -> None:
    assert Actions().fatal is None
    assert Actions(send=("x",)).fatal is None
    assert Actions(fatal="boom").fatal == "boom"


def test_c23_max_snapshot_retries_is_configurable(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(cfg=MarketDataConfig(max_snapshot_retries=1))
    rig.connect()
    assert rig.msgs(_malformed("book", (A,))).fatal is None
    assert rig.msgs(_malformed("book", (A,))).fatal is not None


def test_c23_invalid_level_snapshots_loop_is_bounded(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect()
    for _ in range(3):
        assert rig.frame(bad_book_frame(A)).fatal is None
    actions = rig.frame(bad_book_frame(A))
    assert actions.fatal is not None
    assert A in actions.fatal
    assert resyncs(actions) == []


# --- 24. frames after disconnect ---------------------------------------------------------


def test_c24_frames_after_disconnect_are_ignored(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.take(rig.core.on_disconnected(FeedReason.SERVER_CLOSE, None))
    n = len(rig.events)
    actions = rig.frame(book_frame(A), match_delta(A), mismatch_delta(B))
    assert (actions.send, actions.publish, actions.fatal) == ((), (), None)
    actions = rig.msgs(_malformed("book", (A,)))
    assert (actions.send, actions.publish, actions.fatal) == ((), (), None)
    assert len(rig.events) == n
    # No local_seq was used: the first snapshot after reconnect is the next one.
    rig.connect("s0.c2")
    (snap,) = rig.frame(book_frame(A)).publish
    assert isinstance(snap, BookSnapshot)
    assert snap.payload.local_seq == 2


def test_c24_frames_before_first_connect_are_ignored(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    actions = rig.frame(book_frame(A))
    assert (actions.send, actions.publish) == ((), ())
    rig.connect()
    (snap,) = rig.frame(book_frame(A)).publish
    assert isinstance(snap, BookSnapshot)
    assert snap.payload.local_seq == 1


def test_c24_frames_after_stop_are_ignored(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()
    rig.take(rig.core.on_stop())
    actions = rig.frame(match_delta(A))
    assert (actions.send, actions.publish) == ((), ())


# --- 25. opening frame is never skipped --------------------------------------------------


def test_c25_add_after_empty_connect_sends_opening_frame(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(tokens=())
    opening = rig.connect()
    assert opening.send == ()
    actions = rig.take(rig.core.add_tokens({C}))
    assert len(actions.send) == 1
    frame = json.loads(actions.send[0])
    assert frame["assets_ids"] == [C]
    assert frame["type"] == "market"
    assert frame["custom_feature_enabled"] is True
    assert "operation" not in frame
    assert '"type":"market"' in actions.send[0]
    assert '"custom_feature_enabled":true' in actions.send[0]
    assert rig.core.is_awaiting(C)


def test_c25_second_add_is_a_plain_subscribe(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(tokens=())
    rig.connect()
    rig.take(rig.core.add_tokens({C}))
    actions = rig.take(rig.core.add_tokens({FOREIGN}))
    assert actions.send == subscribe_frames([FOREIGN], rig.cfg)


def test_c25_remove_all_then_add_after_nonempty_connect_is_a_subscribe(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    rig.connect_with_snapshots()  # opening frame was sent
    rig.take(rig.core.remove_tokens({A, B}, FeedReason.SCOPE))
    actions = rig.take(rig.core.add_tokens({C}))
    assert actions.send == subscribe_frames([C], rig.cfg)


# --- 19. frames_by_type (added 2026-12-02) ---------------------------------------------


def test_c19_frames_by_type_counts_parsed_messages(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.connect()
    rig.frame(book_frame(A))
    rig.frame(book_frame(B))
    rig.frame(match_delta(A))
    assert rig.stats.frames_by_type == {"book": 2, "price_change": 1}
