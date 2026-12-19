"""S11: connection runner (plan docs/plans/phase1-marketdata.md, S11, MD8).

Interface under test (``polymake.marketdata.connection``), assumed from the plan:

- ``ShardConnection(shard_id, core, transport, publish, clock, cfg, *, sleep, rng)`` with
  ``async run()`` and ``async stop()``.
- Connection ids are ``f"s{shard_id}.c{n}"`` with n from 1, per runner.
- ``ShardConnection`` takes a keyword-only ``stats: MarketDataStats`` (not in the plan's
  signature; the core's stats are private) and counts ``stats.inbound_overflows`` on it.
- ``sleep`` is the only way the runner waits (backoff, ping interval, tick), so ``VTime``
  (tests/marketdata/fakes.py) drives all time; no real clock or sleep is used.

Also assumed (plan S11 criteria 13-16): ``apply(actions)``, ``stop(reason, detail)`` and a
``fatal: str | None`` attribute on ``ShardConnection``.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

import pytest

from polymake.contracts import BusClosedError
from polymake.events import (
    FeedReason,
    FeedStatus,
    FeedStatusKind,
    FeedStatusPayload,
)
from polymake.events.base import EventBase
from polymake.events.book import BandDelta, BandSnapshot
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.connection import ShardConnection
from polymake.marketdata.frames import parse_frame
from polymake.marketdata.mapping import SeqCounter
from polymake.marketdata.session import Actions, SessionCore
from polymake.marketdata.stats import MarketDataStats

from ..conftest import T0, FixedClock, make_trade
from .fakes import (
    AwaitSend,
    Close,
    ConnectError,
    Raise,
    Recv,
    ScriptedWsTransport,
    Step,
    VTime,
    Wait,
)
from .ws_helpers import CAVS, HEAT, lines, recv_data

RUN_ID = UUID(int=7)
TOKENS = (HEAT, CAVS)
MARKET = "0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184"
K = FeedStatusKind
Publish = Callable[[EventBase], Awaitable[None]]


def is_opening(text: str) -> bool:
    try:
        obj: object = json.loads(text)
    except ValueError:
        return False
    return isinstance(obj, dict) and cast("dict[str, object]", obj).get("type") == "market"


def book_frame(token: str) -> str:
    return json.dumps(
        {
            "market": MARKET,
            "asset_id": token,
            "timestamp": "1795983219481",
            "hash": "b0246412b564a4f377338d6e287352146e5875aa",
            "bids": [{"price": "0.48", "size": "50"}, {"price": "0.49", "size": "100"}],
            "asks": [{"price": "0.51", "size": "100"}],
            "event_type": "book",
        }
    )


def mismatch_delta(token: str) -> str:
    """Model best bid stays 0.49, the exchange reports 0.45."""
    entry = {
        "asset_id": token,
        "price": "0.40",
        "size": "5",
        "side": "BUY",
        "hash": "9a022414f3b0841572e32999f8e49d37010ef265",
        "best_bid": "0.45",
        "best_ask": "0.51",
    }
    return json.dumps(
        {
            "market": MARKET,
            "price_changes": [entry],
            "timestamp": "1795983222229",
            "event_type": "price_change",
        }
    )


def is_status(ev: EventBase, kind: FeedStatusKind) -> bool:
    return isinstance(ev, FeedStatus) and ev.payload.kind is kind


def pongs(n: int, every: float = 5) -> list[Step]:
    return [s for _ in range(n) for s in (Wait(every), Recv("PONG"))]


@dataclass
class Rig:
    vt: VTime
    transport: ScriptedWsTransport
    core: SessionCore
    stats: MarketDataStats
    conn: ShardConnection
    task: asyncio.Task[None]
    events: list[EventBase] = field(default_factory=lambda: list[EventBase]())

    def statuses(self) -> list[FeedStatusPayload]:
        return [e.payload for e in self.events if isinstance(e, FeedStatus)]

    def kinds(self) -> list[FeedStatusKind]:
        return [p.kind for p in self.statuses()]

    def pings(self) -> list[datetime]:
        return [t for t, s in self.transport.sent if s == "PING"]

    async def until(self, pred: Callable[[], bool], limit: int = 30_000) -> None:
        for _ in range(limit):
            if pred():
                return
            await asyncio.sleep(0)
        raise AssertionError("condition not reached")


@contextlib.asynccontextmanager
async def running(
    scripts: Sequence[Sequence[Step]],
    *,
    cfg: MarketDataConfig | None = None,
    rng: float = 0.5,
    publish: Publish | None = None,
    auto: bool = True,
    tokens: Sequence[str] = TOKENS,
    on_exit: Callable[[], None] | None = None,
) -> AsyncGenerator[Rig]:
    the_cfg = cfg or MarketDataConfig()
    vt = VTime()
    vt.auto = auto
    transport = ScriptedWsTransport(scripts, vt)
    stats = MarketDataStats(started_at=T0)
    core = SessionCore(0, RUN_ID, the_cfg, SeqCounter(), vt, tokens=tokens, stats=stats)
    events: list[EventBase] = []

    async def record(ev: EventBase) -> None:
        events.append(ev)

    conn = ShardConnection(
        0,
        core,
        transport,
        publish or record,
        vt,
        the_cfg,
        sleep=vt.sleep,
        rng=lambda: rng,
        stats=stats,
    )
    task = asyncio.create_task(conn.run())
    rig = Rig(vt, transport, core, stats, conn, task, events)
    try:
        yield rig
    finally:
        if on_exit is not None:
            on_exit()  # unblock a gated publish so a failed assertion cannot hang stop()
        with contextlib.suppress(BusClosedError):
            await conn.stop()
        try:
            await asyncio.wait_for(task, 1)
        except TimeoutError:
            task.cancel()
            pytest.fail("run() did not return after stop()")


def expected_payloads(frames: Sequence[str]) -> list[tuple[type, object]]:
    """What the core publishes for the same frames (S10 criterion 3), no runner involved."""
    cfg = MarketDataConfig()
    core = SessionCore(
        0,
        RUN_ID,
        cfg,
        SeqCounter(),
        FixedClock(T0),
        tokens=TOKENS,
        stats=MarketDataStats(started_at=T0),
    )
    events = list(core.on_connected("s0.c1").publish)
    for f in frames:
        events.extend(core.on_frame(parse_frame(f), received_at=T0).publish)
    return [(type(e), e.payload) for e in events]


# --- 1 ------------------------------------------------------------------------------------


async def test_c1_opening_first_and_events_match_core() -> None:
    frames = recv_data("session_nba_ml.jsonl")
    assert "PONG" in frames
    want = expected_payloads(frames)
    async with running([[AwaitSend(is_opening), *(Recv(f) for f in frames)]]) as r:
        await r.until(lambda: len(r.events) >= len(want))
        await r.vt.settle()
        assert is_opening(r.transport.sent[0][1])
        assert [(type(e), e.payload) for e in r.events] == want


# --- 2, 3 ---------------------------------------------------------------------------------


async def test_c2_ping_every_interval_while_frames_flow() -> None:
    async with running([[AwaitSend(is_opening), *pongs(11)]]) as r:
        await r.vt.advance(55)
        pings = r.pings()
        assert len(pings) >= 5
        assert {(b - a).total_seconds() for a, b in itertools.pairwise(pings)} == {10}
        assert r.kinds() == [K.CONNECTED]


async def test_c3_silence_gives_ping_timeout_then_reconnect() -> None:
    async with running([[AwaitSend(is_opening)], [AwaitSend(is_opening)]]) as r:
        await r.vt.advance(41)
        ds = [p for p in r.statuses() if p.kind is K.DISCONNECTED]
        assert [p.reason for p in ds] == [FeedReason.PING_TIMEOUT]
        assert r.transport.attempts == 2
        assert r.transport.conns[0].closed


# --- 4, 5, 6 ------------------------------------------------------------------------------


async def test_c4_close_gives_server_close_and_exponential_backoff() -> None:
    async with running([[Close(1006, "")]] * 8) as r:
        await r.until(lambda: len(r.vt.backoffs) >= 7)
        first = next(p for p in r.statuses() if p.kind is K.DISCONNECTED)
        assert (first.reason, first.detail) == (FeedReason.SERVER_CLOSE, "1006")
        assert r.vt.backoffs[:7] == pytest.approx([0.5, 1, 2, 4, 8, 16, 30])


async def test_c4_jitter_scales_first_backoff() -> None:
    async with running([[Close(1006, "")]] * 2, rng=1.0) as r:
        await r.until(lambda: len(r.vt.backoffs) >= 1)
        assert r.vt.backoffs[0] == pytest.approx(0.6)


async def test_c5_backoff_resets_after_stable_connection() -> None:
    stable: list[Step] = [*pongs(3, 20), Wait(1), Close(1006, "")]
    async with running([[Close(1006, "")], [Close(1006, "")], stable]) as r:
        await r.vt.advance(70)
        assert r.vt.backoffs[:3] == pytest.approx([0.5, 1, 0.5])


async def test_c6_failed_connects_add_backoff_but_no_disconnected() -> None:
    scripts: list[list[Step]] = [
        [Close(1006, "")],
        [ConnectError()],
        [ConnectError()],
        [AwaitSend(is_opening)],
    ]
    async with running(scripts) as r:
        await r.until(lambda: len(r.transport.conns) == 2)
        await r.vt.settle()
        assert r.kinds() == [K.CONNECTED, K.DISCONNECTED, K.CONNECTED]
        assert r.vt.backoffs[:3] == pytest.approx([0.5, 1, 2])
        opening = json.loads(r.transport.conns[1].sent[0])
        assert sorted(opening["assets_ids"]) == sorted(TOKENS)


# --- 7 ------------------------------------------------------------------------------------


async def test_c7_replay_conn1_then_conn2_continues_local_seq() -> None:
    first = recv_data("session_nba_ml.jsonl")
    second = [
        ln["data"]
        for ln in lines("reconnect.jsonl")
        if ln["dir"] == "recv" and str(ln["conn"]) == "2"
    ]
    scripts: list[list[Step]] = [
        [AwaitSend(is_opening), *(Recv(f) for f in first), Close(1006, "")],
        [AwaitSend(is_opening), *(Recv(f) for f in second)],
    ]
    async with running(scripts) as r:
        await r.until(lambda: r.transport.received == len(first) + len(second))
        await r.vt.settle()
        assert r.kinds()[:3] == [K.CONNECTED, K.DISCONNECTED, K.CONNECTED]
        last: dict[str, int] = {}
        first_snaps: dict[str, int] = {}
        for e in r.events:
            if isinstance(e, BandSnapshot | BandDelta):
                p = e.payload
                if p.token_id in last:
                    assert p.local_seq == last[p.token_id] + 1  # also across the reconnect
                last[p.token_id] = p.local_seq
                if isinstance(e, BandSnapshot):
                    first_snaps.setdefault(p.token_id, p.local_seq)
        assert first_snaps == {HEAT: 1, CAVS: 1}
        connected = [i for i, e in enumerate(r.events) if is_status(e, K.CONNECTED)]
        assert any(isinstance(e, BandSnapshot) for e in r.events[connected[1] :])


# --- 8 ------------------------------------------------------------------------------------


async def test_c8_backpressure_resyncs_without_blocking_reader() -> None:
    gate = asyncio.Event()
    events: list[EventBase] = []

    async def publish(ev: EventBase) -> None:
        if isinstance(ev, BandSnapshot | BandDelta):
            await gate.wait()
        events.append(ev)

    cfg = MarketDataConfig(inbound_queue_max=5)
    script: list[Step] = [AwaitSend(is_opening), *(Recv(book_frame(HEAT)) for _ in range(8))]
    async with running([script], cfg=cfg, publish=publish, on_exit=gate.set) as r:
        await r.until(lambda: r.transport.received == 8)  # gate still closed
        assert r.stats.inbound_overflows == 1
        assert r.stats.overflow_frames_dropped == 3  # criterion 3: frames 6 to 8
        n = len(events)
        gate.set()
        await r.until(
            lambda: any(
                isinstance(e, FeedStatus) and e.payload.kind is K.RESYNC_REQUESTED
                for e in events[n:]
            )
        )
        nxt = next(e.payload for e in events[n:] if isinstance(e, FeedStatus))
        assert (nxt.kind, nxt.reason) == (K.RESYNC_REQUESTED, FeedReason.BACKPRESSURE)
        # M6 (BS9, OQ18): every token a dropped frame named, awaiting ones included. Here the
        # dropped frames were books of HEAT (applied before the gate); CAVS (awaiting) was not
        # named by any dropped frame.
        assert nxt.token_ids == (HEAT,)
        sent = [s for _, s in r.transport.sent]
        assert [json.loads(s)["operation"] for s in sent[1:3]] == ["unsubscribe", "subscribe"]
    gate.set()


# --- 9 ------------------------------------------------------------------------------------


async def test_c9_stop_during_backoff_sleep_ends_run_quietly() -> None:
    async with running([[Close(1006, "")], [AwaitSend(is_opening)]], auto=False) as r:
        await r.until(lambda: K.DISCONNECTED in r.kinds())
        await r.vt.settle()
        assert not r.task.done()
        n = len(r.events)
        await r.conn.stop()
        await asyncio.wait_for(r.task, 1)
        await r.vt.advance(100)
        assert len(r.events) == n
        assert r.transport.attempts == 1
        await r.conn.stop()  # second stop raises nothing


async def test_c9_stop_while_connected_ends_with_disconnected_shutdown() -> None:
    async with running([[AwaitSend(is_opening)]]) as r:
        await r.until(lambda: K.CONNECTED in r.kinds())
        await r.conn.stop()
        await asyncio.wait_for(r.task, 1)
        last = r.statuses()[-1]
        assert (last.kind, last.reason) == (K.DISCONNECTED, FeedReason.SHUTDOWN)
        assert r.transport.conns[0].closed
        await r.conn.stop()


# --- 10, 12 -------------------------------------------------------------------------------


async def test_c10_bus_closed_ends_run_and_closes_connection() -> None:
    calls = 0

    async def publish(ev: EventBase) -> None:
        nonlocal calls
        calls += 1
        raise BusClosedError("closed")

    async with running([[AwaitSend(is_opening)]], publish=publish) as r:
        await asyncio.wait_for(r.task, 1)
        await r.vt.advance(30)
        assert calls == 1
        assert r.transport.conns[0].closed
        assert [s for _, s in r.transport.sent if not is_opening(s)] == []
    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_c12_no_tasks_leak_after_run_returns() -> None:
    async with running([[Close(1006, "")], [AwaitSend(is_opening)]]) as r:
        await r.until(lambda: r.kinds().count(K.CONNECTED) == 2)
    assert asyncio.all_tasks() == {asyncio.current_task()}


# --- 11 -----------------------------------------------------------------------------------


async def test_c11_tick_runs_each_second_and_a_far_delta_never_resyncs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script: list[Step] = [
        AwaitSend(is_opening),
        Recv(book_frame(HEAT)),
        Recv(book_frame(CAVS)),
        Recv(mismatch_delta(HEAT)),
        *pongs(13),
    ]
    async with running([script]) as r:
        ticks = 0
        real_tick = r.core.on_tick

        def spy(*, stream_time: datetime | None = None) -> Any:
            nonlocal ticks
            ticks += 1
            return real_tick(stream_time=stream_time)

        monkeypatch.setattr(r.core, "on_tick", spy)
        await r.vt.advance(62)
        # The change disagrees with the reported best prices and is outside the band: nothing
        # is checked or resynced (BS20; the drift backstop is gone).
        assert [p for p in r.statuses() if p.kind is K.RESYNC_REQUESTED] == []
        assert ticks >= 60
        assert r.stats.dropped_by_reason.get("out_of_band") == 1  # the far delta was processed
        ops = [json.loads(s).get("operation") for _, s in r.transport.sent if s != "PING"]
        assert "unsubscribe" not in ops


# --- 13 to 16 -----------------------------------------------------------------------------


async def test_c13_non_wsclosed_error_gives_error_with_type_and_message() -> None:
    async with running([[Raise(RuntimeError("boom"))], [AwaitSend(is_opening)]]) as r:
        await r.until(lambda: K.DISCONNECTED in r.kinds())
        p = next(p for p in r.statuses() if p.kind is K.DISCONNECTED)
        assert (p.reason, p.detail) == (FeedReason.ERROR, "RuntimeError: boom")


async def test_c13_stop_ends_run_while_connect_is_pending() -> None:
    async with running([]) as r:  # no script: connect never completes
        await r.vt.settle()
        assert r.transport.attempts == 0 and not r.task.done()
        await r.conn.stop()
        await asyncio.wait_for(r.task, 1)
        assert r.events == []


async def test_c14_apply_sends_when_connected_and_drops_frames_when_not() -> None:
    ev = make_trade(1)
    async with running([[AwaitSend(is_opening)]], auto=False) as r:
        await r.until(lambda: K.CONNECTED in r.kinds())
        await r.conn.apply(Actions(send=("frame-1",), publish=(ev,)))
        assert r.transport.conns[0].sent[-1] == "frame-1"
        assert r.events[-1] is ev
    async with running([[Close(1006, "")]], auto=False) as r:
        await r.until(lambda: K.DISCONNECTED in r.kinds())
        await r.vt.settle()
        n = len(r.transport.sent)
        await r.conn.apply(Actions(send=("frame-2",), publish=(ev,)))
        assert len(r.transport.sent) == n
        assert r.events[-1] is ev


async def test_c15_fatal_publishes_then_disconnects_closes_and_does_not_reconnect() -> None:
    bad = json.dumps({"event_type": "book", "asset_id": HEAT, "market": MARKET})
    script: list[Step] = [AwaitSend(is_opening), *(Recv(bad) for _ in range(4))]
    async with running([script, [AwaitSend(is_opening)]]) as r:
        await asyncio.wait_for(r.task, 1)  # returns by itself, no stop()
        await r.vt.advance(100)
        assert r.conn.fatal
        assert HEAT in r.conn.fatal and "book" in r.conn.fatal
        last = r.statuses()[-1]
        assert (last.kind, last.reason, last.detail) == (
            K.DISCONNECTED,
            FeedReason.ERROR,
            r.conn.fatal,
        )
        assert [p.reason for p in r.statuses()].count(FeedReason.PARSE_ERROR) == 3
        assert r.transport.conns[0].closed
        assert r.transport.attempts == 1


async def test_c16_stop_with_error_reason_publishes_disconnected_error() -> None:
    async with running([[AwaitSend(is_opening)]]) as r:
        await r.until(lambda: K.CONNECTED in r.kinds())
        await r.conn.stop(reason=FeedReason.ERROR, detail="x")
        await asyncio.wait_for(r.task, 1)
        last = r.statuses()[-1]
        assert (last.kind, last.reason, last.detail) == (K.DISCONNECTED, FeedReason.ERROR, "x")


# --- 17 to 19 (review round) --------------------------------------------------------------


class Gate:
    """Blocks the first published event that matches, until ``release()``."""

    def __init__(self, match: Callable[[EventBase], bool]) -> None:
        self._match = match
        self._open = asyncio.Event()
        self._used = False
        self.entered = False
        self.events: list[EventBase] = []

    async def publish(self, ev: EventBase) -> None:
        if not self._used and self._match(ev):
            self._used = True
            self.entered = True
            await self._open.wait()
        self.events.append(ev)

    def release(self) -> None:
        self._open.set()


def status_is(
    kind: FeedStatusKind, reason: FeedReason | None = None
) -> Callable[[EventBase], bool]:
    return lambda ev: (
        isinstance(ev, FeedStatus)
        and ev.payload.kind is kind
        and (reason is None or ev.payload.reason is reason)
    )


def array_reply() -> str:
    return json.dumps([json.loads(book_frame(HEAT)), json.loads(book_frame(CAVS))])


def assert_contiguous(events: Sequence[EventBase]) -> None:
    last: dict[str, int] = {}
    for e in events:
        if isinstance(e, BandSnapshot | BandDelta):
            p = e.payload
            if p.token_id in last:
                assert p.local_seq == last[p.token_id] + 1
            last[p.token_id] = p.local_seq


async def test_c17_overflow_during_blocked_tick_resyncs_before_any_later_frame() -> None:
    # A tick resync (CAVS never gets its book, so it times out) is held in publish while the
    # inbound queue overflows.
    gate = Gate(status_is(K.RESYNC_REQUESTED, FeedReason.SNAPSHOT_TIMEOUT))
    script: list[Step] = [
        AwaitSend(is_opening),
        Recv(book_frame(HEAT)),
        *pongs(12),
        Wait(1.5),
        *(Recv(book_frame(CAVS)) for _ in range(8)),
    ]
    cfg = MarketDataConfig(inbound_queue_max=5)
    async with running([script], cfg=cfg, publish=gate.publish) as r:
        await r.vt.advance(62)
        assert gate.entered
        assert r.stats.inbound_overflows >= 1
        gate.release()
        await r.vt.settle()
        i = next(
            i
            for i, e in enumerate(gate.events)
            if status_is(K.RESYNC_REQUESTED, FeedReason.SNAPSHOT_TIMEOUT)(e)
        )
        after = gate.events[i + 1 :]
        # S1: the queued head frame (received before the drop, after the timeout request) is
        # a valid reply and is processed first: at most one BandSnapshot precedes the
        # overflow resync, and the first status after the timeout is that resync. No frame
        # received after the drop is applied before it.
        j = next(j for j, e in enumerate(after) if isinstance(e, FeedStatus))
        assert status_is(K.RESYNC_REQUESTED, FeedReason.BACKPRESSURE)(after[j])
        assert j <= 1
        assert all(isinstance(e, BandSnapshot) for e in after[:j])


async def test_c17_apply_publishes_after_the_frame_it_raced_with() -> None:
    gate = Gate(lambda ev: isinstance(ev, BandSnapshot))
    async with running([[AwaitSend(is_opening), Recv(array_reply())]], publish=gate.publish) as r:
        await r.until(lambda: gate.entered)
        actions = r.core.remove_tokens({HEAT}, FeedReason.LIFECYCLE)  # computed after the frame
        apply = asyncio.create_task(r.conn.apply(actions))
        await r.vt.settle()
        gate.release()
        await apply
        await r.vt.settle()
        tail = [type(e) for e in gate.events[-3:]]
        assert tail == [BandSnapshot, BandSnapshot, FeedStatus]
        assert status_is(K.UNSUBSCRIBED)(gate.events[-1])


async def test_c18_stop_during_blocked_disconnected_still_publishes_it() -> None:
    gate = Gate(status_is(K.DISCONNECTED, FeedReason.SERVER_CLOSE))
    async with running([[Close(1006, "")], [AwaitSend(is_opening)]], publish=gate.publish) as r:
        await r.until(lambda: gate.entered)
        stop = asyncio.create_task(r.conn.stop())
        await r.vt.settle()
        gate.release()
        await stop
        await asyncio.wait_for(r.task, 1)
        assert any(status_is(K.DISCONNECTED, FeedReason.SERVER_CLOSE)(e) for e in gate.events)
        assert r.transport.attempts == 1


async def test_c18_fatal_is_set_even_if_stop_interrupts_the_publish() -> None:
    bad = json.dumps({"event_type": "book", "asset_id": HEAT, "market": MARKET})
    gate = Gate(status_is(K.DISCONNECTED, FeedReason.ERROR))
    script: list[Step] = [AwaitSend(is_opening), *(Recv(bad) for _ in range(4))]
    async with running([script], publish=gate.publish) as r:
        await r.until(lambda: gate.entered)
        stop = asyncio.create_task(r.conn.stop())
        await r.vt.settle()
        gate.release()
        await stop
        await asyncio.wait_for(r.task, 1)
        assert r.conn.fatal
        assert any(status_is(K.DISCONNECTED, FeedReason.ERROR)(e) for e in gate.events)


async def test_c18_cancelled_close_is_retried_by_stop() -> None:
    async with running([[Close(1006, "")]], auto=False) as r:
        r.transport.hang_first_close = True
        await r.until(lambda: len(r.transport.conns) == 1 and r.transport.conns[0].close_calls == 1)
        await asyncio.wait_for(r.conn.stop(), 1)
        assert r.transport.conns[0].close_calls >= 2


async def test_c18_second_stop_waits_for_the_first() -> None:
    gate = Gate(status_is(K.DISCONNECTED, FeedReason.SHUTDOWN))
    async with running([[AwaitSend(is_opening)]], publish=gate.publish) as r:
        await r.until(
            lambda: (
                K.CONNECTED in [e.payload.kind for e in gate.events if isinstance(e, FeedStatus)]
            )
        )
        first = asyncio.create_task(r.conn.stop())
        await r.until(lambda: gate.entered)
        second = asyncio.create_task(r.conn.stop())
        await r.vt.settle()
        assert not first.done() and not second.done()
        gate.release()
        await second
        assert status_is(K.DISCONNECTED, FeedReason.SHUTDOWN)(gate.events[-1])
        await first


async def test_c17_disconnect_waits_for_current_actions_so_local_seq_stays_contiguous() -> None:
    gate = Gate(lambda ev: isinstance(ev, BandSnapshot))
    scripts: list[list[Step]] = [
        [AwaitSend(is_opening), Recv(array_reply()), Close(1006, "")],
        [AwaitSend(is_opening), Recv(array_reply())],
    ]
    async with running(scripts, publish=gate.publish) as r:
        r.transport.yield_on_recv = False
        await r.until(lambda: gate.entered)
        await r.vt.settle()  # the Close arrives while the frame's events are being published
        gate.release()
        await r.until(lambda: sum(isinstance(e, BandSnapshot) for e in gate.events) == 4)
        kinds = [e.payload.kind if isinstance(e, FeedStatus) else type(e) for e in gate.events]
        assert kinds[:5] == [K.CONNECTED, BandSnapshot, BandSnapshot, K.DISCONNECTED, K.CONNECTED]
        assert_contiguous(gate.events)


async def test_c18_slow_connected_carry_gives_no_ping_timeout_and_no_ping_burst() -> None:
    gate = Gate(status_is(K.CONNECTED))
    async with running([[AwaitSend(is_opening)]], publish=gate.publish) as r:
        await r.vt.advance(31)  # CONNECTED is still blocked in publish
        gate.release()
        await r.vt.advance(12)
        assert [e for e in gate.events if status_is(K.DISCONNECTED)(e)] == []
        pings = r.pings()
        assert len(pings) == 1
        assert (pings[0] - T0).total_seconds() == 41


async def test_c19_reconnects_counted_by_runner() -> None:
    async with running([[Close(1006, "")], [AwaitSend(is_opening)]]) as r:
        await r.until(lambda: r.kinds().count(K.CONNECTED) == 2)
        assert r.stats.reconnects == 1


# --- M6 (book-storage plan): receive time and drop-newest overflow ---------------------------

Z_TOKEN = "7" * 40
OverflowCalls = list[frozenset[str] | None]


def trade_frame_for(token: str) -> str:
    return json.dumps(
        {
            "market": MARKET,
            "asset_id": token,
            "price": "0.5",
            "size": "10",
            "side": "BUY",
            "fee_rate_bps": "0",
            "timestamp": "1795983219999",
            "event_type": "last_trade_price",
        }
    )


@pytest.fixture
def overflow_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> OverflowCalls:
    """Every argument ``on_overflow`` is called with (the real method still runs)."""
    calls: OverflowCalls = []
    real = SessionCore.on_overflow

    def spy(self: SessionCore, tokens: frozenset[str] | None = None) -> Actions:
        calls.append(tokens)
        return real(self, tokens)

    monkeypatch.setattr(SessionCore, "on_overflow", spy)
    return calls


def backpressure_tokens(events: Sequence[EventBase]) -> list[str]:
    return sorted(
        t
        for e in events
        if isinstance(e, FeedStatus)
        and e.payload.kind is K.RESYNC_REQUESTED
        and e.payload.reason is FeedReason.BACKPRESSURE
        for t in e.payload.token_ids
    )


def overflow_script(candidates: Sequence[str], first_filler: str = "PONG") -> list[Step]:
    """HEAT's book (non-awaiting from then on), a pause, the trigger book that blocks the
    processor (gate on Z's snapshot), a pause (the queue is empty and the processor blocked),
    then four fillers and the three ``candidates`` (the newest frames). The frame being processed
    holds its place, so the queue (five) is full after the fillers and exactly the candidates
    are dropped (criterion 3: frames 6 to 8)."""
    return [
        AwaitSend(is_opening),
        Recv(book_frame(HEAT)),
        Wait(1),
        Recv(book_frame(Z_TOKEN)),
        Wait(1),
        Recv(first_filler),
        *(Recv("PONG") for _ in range(3)),
        *(Recv(c) for c in candidates),
    ]


async def blocked_and_flooded(r: Rig, gate: Gate, received: int = 9) -> None:
    await r.vt.advance(1)
    await r.until(lambda: gate.entered)
    await r.vt.advance(1)
    await r.until(lambda: r.transport.received == received)


def z_snapshot(ev: EventBase) -> bool:
    return isinstance(ev, BandSnapshot) and ev.payload.token_id == Z_TOKEN


async def test_m6_event_ts_is_receive_time_not_processing_time() -> None:
    gate = Gate(lambda ev: isinstance(ev, BandSnapshot) and ev.payload.token_id == HEAT)
    script: list[Step] = [
        AwaitSend(is_opening),
        Recv(book_frame(HEAT)),
        *pongs(2, 5),
        Recv(book_frame(CAVS)),  # received at T0 + 10 s, queued behind the blocked publish
        *pongs(4, 5),
    ]
    async with running([script], publish=gate.publish, on_exit=gate.release) as r:
        await r.vt.advance(30)
        assert gate.entered
        gate.release()
        await r.vt.settle()
        snap = next(
            e for e in gate.events if isinstance(e, BandSnapshot) and e.payload.token_id == CAVS
        )
        assert snap.ts == T0 + timedelta(seconds=10)
        assert r.vt.now() == T0 + timedelta(seconds=30)  # processing happened later


async def test_m6_full_queue_drops_newest_and_names_only_dropped_tokens(
    overflow_calls: OverflowCalls,
) -> None:
    gate = Gate(z_snapshot)
    cfg = MarketDataConfig(inbound_queue_max=5)
    candidates = [mismatch_delta(HEAT), book_frame(CAVS), trade_frame_for(HEAT)]
    async with running(
        [overflow_script(candidates, mismatch_delta(HEAT))],
        cfg=cfg,
        publish=gate.publish,
        tokens=(HEAT, CAVS, Z_TOKEN),
        on_exit=gate.release,
    ) as r:
        await blocked_and_flooded(r, gate)
        assert gate.entered
        assert r.stats.inbound_overflows == 1  # one episode, however many frames dropped
        assert r.stats.overflow_frames_dropped == 3
        assert r.stats.overflow_trades_lost == 1
        gate.release()
        await r.vt.settle()
        # Never cleared: the queued older frames were still processed.
        assert any(z_snapshot(e) for e in gate.events)
        # HEAT (price_change dropped, non-awaiting) and CAVS (its only book reply was dropped
        # while awaiting: it must not be stranded). Z is untouched.
        assert backpressure_tokens(gate.events) == sorted((HEAT, CAVS))
        assert overflow_calls == [frozenset({HEAT, CAVS})]
        # S2: HEAT's older queued change, processed after the resync, is not applied.
        assert r.stats.dropped_by_reason.get("awaiting_delta", 0) >= 1
        sent = [json.loads(s) for _, s in r.transport.sent if s != "PING"][1:]
        resubscribed = [x for x in sent if x.get("operation") == "subscribe"]
        assert any(CAVS in x["assets_ids"] for x in resubscribed)
        # the resync is the first thing published after the gated snapshot
        i = next(i for i, e in enumerate(gate.events) if z_snapshot(e))
        assert status_is(K.RESYNC_REQUESTED, FeedReason.BACKPRESSURE)(gate.events[i + 1])


async def test_m6_dropped_book_for_awaiting_token_is_requested_again(
    overflow_calls: OverflowCalls,
) -> None:
    gate = Gate(z_snapshot)
    cfg = MarketDataConfig(inbound_queue_max=5)
    async with running(
        [overflow_script([book_frame(CAVS)] * 3)],
        cfg=cfg,
        publish=gate.publish,
        tokens=(HEAT, CAVS, Z_TOKEN),
        on_exit=gate.release,
    ) as r:
        await blocked_and_flooded(r, gate)
        assert r.core.is_awaiting(CAVS)
        gate.release()
        await r.vt.settle()
        assert backpressure_tokens(gate.events) == [CAVS]
        assert overflow_calls == [frozenset({CAVS})]


async def test_m6_dropped_price_change_for_awaiting_token_is_resynced(
    overflow_calls: OverflowCalls,
) -> None:
    """OQ18: an awaiting token named by a dropped frame is resynced too (its queued reply may
    be older than the dropped change)."""
    gate = Gate(z_snapshot)
    cfg = MarketDataConfig(inbound_queue_max=5)
    async with running(
        [overflow_script([mismatch_delta(CAVS)] * 3)],
        cfg=cfg,
        publish=gate.publish,
        tokens=(HEAT, CAVS, Z_TOKEN),
        on_exit=gate.release,
    ) as r:
        await blocked_and_flooded(r, gate)
        gate.release()
        await r.vt.settle()
        assert overflow_calls == [frozenset({CAVS})]
        assert backpressure_tokens(gate.events) == [CAVS]


async def test_m6_unclassifiable_dropped_frame_gives_on_overflow_none(
    overflow_calls: OverflowCalls,
) -> None:
    gate = Gate(z_snapshot)
    cfg = MarketDataConfig(inbound_queue_max=5)
    candidates = [mismatch_delta(HEAT), "this is not json {", trade_frame_for(HEAT)]
    async with running(
        [overflow_script(candidates)],
        cfg=cfg,
        publish=gate.publish,
        tokens=(HEAT, CAVS, Z_TOKEN),
        on_exit=gate.release,
    ) as r:
        await blocked_and_flooded(r, gate)
        gate.release()
        await r.vt.settle()
        assert overflow_calls == [None]
        assert r.stats.inbound_overflows == 1


async def test_m6_each_overflow_episode_is_counted() -> None:
    door = asyncio.Event()  # closed: publishing a band event waits

    async def publish(ev: EventBase) -> None:
        if isinstance(ev, BandSnapshot | BandDelta):
            await door.wait()

    cfg = MarketDataConfig(inbound_queue_max=2)
    script: list[Step] = [
        AwaitSend(is_opening),
        Recv(book_frame(HEAT)),
        *(Recv("PONG") for _ in range(5)),
        Wait(1),
        Recv(book_frame(CAVS)),
        *(Recv("PONG") for _ in range(5)),
    ]
    async with running([script], cfg=cfg, publish=publish, on_exit=door.set) as r:
        await r.until(lambda: r.transport.received == 6)
        assert r.stats.inbound_overflows == 1
        first = r.stats.overflow_frames_dropped
        assert first >= 3
        door.set()
        await r.vt.settle()
        door.clear()
        await r.vt.advance(1)
        await r.until(lambda: r.transport.received == 12)
        assert r.stats.inbound_overflows == 2
        assert r.stats.overflow_frames_dropped > first
        door.set()


def sized_book(token: str, size: int) -> str:
    obj = json.loads(book_frame(token))
    obj["bids"] = [{"price": "0.49", "size": str(size)}]
    return json.dumps(obj)


async def test_m6_sustained_overload_still_processes_frames_and_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S1: the reader keeps overflowing the queue while the processor waits on the bus, yet
    each overflow carry is followed by queued frames and the tick still runs."""
    ticks = 0
    real_tick = SessionCore.on_tick

    def counting_tick(self: SessionCore, *, stream_time: datetime | None = None) -> Actions:
        nonlocal ticks
        ticks += 1
        return real_tick(self, stream_time=stream_time)

    monkeypatch.setattr(SessionCore, "on_tick", counting_tick)

    async def slow_publish(ev: EventBase) -> None:
        for _ in range(3000):  # the bus is slow: several advance() steps per event
            await asyncio.sleep(0)

    total = 150
    cfg = MarketDataConfig(inbound_queue_max=2)
    script: list[Step] = [AwaitSend(is_opening)]
    for i in range(total):
        script += [Recv(sized_book(HEAT, 100 + i)), Wait(0.01)]
    async with running([script], cfg=cfg, publish=slow_publish) as r:
        for _ in range(total + 20):  # the flood arrives over 1.5 s of fake time
            await r.vt.advance(0.01)
        d = r.stats.dropped_by_reason
        processed = r.stats.events_by_type.get("book.band_snapshot", 0) + sum(
            d.get(k, 0) for k in ("snapshot_unchanged", "pre_request_book", "book_not_recorded")
        )
        assert r.stats.inbound_overflows >= 3  # repeated episodes
        assert ticks >= 1
        # Progress: at least one queued frame is processed per overflow carry.
        assert processed >= r.stats.inbound_overflows - 1
        assert processed >= 10
        assert processed + r.stats.overflow_frames_dropped <= total


def cavs_snapshots(events: Sequence[EventBase]) -> list[BandSnapshot]:
    return [e for e in events if isinstance(e, BandSnapshot) and e.payload.token_id == CAVS]


async def test_m6_queued_older_book_is_discarded_and_a_fresh_reply_applied(
    overflow_calls: OverflowCalls,
) -> None:
    """OQ18 + B1 end to end: CAVS's queued book is older than the overflow resync."""
    gate = Gate(z_snapshot)
    cfg = MarketDataConfig(inbound_queue_max=5)
    script: list[Step] = [
        AwaitSend(is_opening),
        Recv(book_frame(HEAT)),
        Wait(1),
        Recv(book_frame(Z_TOKEN)),  # blocks the processor
        Wait(1),
        Recv(book_frame(CAVS)),  # received at T0 + 2 s, queued
        *(Recv("PONG") for _ in range(3)),
        Recv(mismatch_delta(CAVS)),  # dropped
        Recv("PONG"),
        Recv("PONG"),
        Wait(10),
        Recv(book_frame(CAVS)),  # the fresh reply, received at T0 + 12 s
    ]
    async with running(
        [script],
        cfg=cfg,
        publish=gate.publish,
        tokens=(HEAT, CAVS, Z_TOKEN),
        on_exit=gate.release,
    ) as r:
        await blocked_and_flooded(r, gate)
        await r.vt.advance(5)  # the overflow will be processed 5 s after the queue filled
        assert r.stats.overflow_frames_dropped == 3
        gate.release()
        await r.vt.settle()
        assert overflow_calls == [frozenset({CAVS})]
        assert r.stats.dropped_by_reason.get("pre_request_book", 0) == 1
        assert r.core.is_awaiting(CAVS)
        assert cavs_snapshots(gate.events) == []
        await r.vt.advance(10)
        (snap,) = cavs_snapshots(gate.events)
        assert snap.ts == T0 + timedelta(seconds=12)
        assert not r.core.is_awaiting(CAVS)


def is_timeout(ev: EventBase) -> bool:
    return status_is(K.RESYNC_REQUESTED, FeedReason.SNAPSHOT_TIMEOUT)(ev)


async def test_m6_snapshot_timeout_runs_on_stream_time_not_processing_time() -> None:
    """A reply received 1 s after the request is not timed out by a 70 s processing backlog."""
    gate = Gate(lambda ev: isinstance(ev, BandSnapshot) and ev.payload.token_id == HEAT)
    script: list[Step] = [
        AwaitSend(is_opening),
        Recv(book_frame(HEAT)),  # blocks the processor at stream time T0
        Wait(1),
        Recv(book_frame(CAVS)),  # the reply, received at T0 + 1 s, queued
        *pongs(14, 5),  # stream time keeps moving to T0 + 71 s
    ]
    async with running([script], publish=gate.publish, on_exit=gate.release) as r:
        await r.vt.advance(71)
        assert gate.entered
        gate.release()
        await r.vt.settle()
        assert not any(is_timeout(e) for e in gate.events)
        (snap,) = cavs_snapshots(gate.events)
        assert snap.ts == T0 + timedelta(seconds=1)
        assert not r.core.is_awaiting(CAVS)


async def test_m6_genuinely_missing_reply_still_times_out_in_stream_time() -> None:
    script: list[Step] = [AwaitSend(is_opening), Recv(book_frame(HEAT)), *pongs(14, 5)]
    async with running([script]) as r:
        await r.vt.advance(71)
        timeouts = [e for e in r.events if is_timeout(e)]
        assert timeouts
        assert CAVS in cast("FeedStatus", timeouts[0]).payload.token_ids


def real_heat_book() -> dict[str, object]:
    for text in recv_data("session_nba_ml.jsonl"):
        parsed: object = json.loads(text)
        items = cast("list[object]", parsed) if isinstance(parsed, list) else [parsed]
        for item in items:
            d = cast("dict[str, object]", item)
            if d.get("event_type") == "book" and d.get("asset_id") == HEAT:
                return d
    raise AssertionError("no HEAT book in the fixture")


@pytest.mark.parametrize("shape", ["array", "object"])
async def test_m6_single_token_resync_reply_clears_awaiting(shape: str) -> None:
    """Criterion 5. ``nex_resync.jsonl`` (F1) is pending: both shapes are built from a real
    fixture book (a one-element array and a bare object)."""
    book = real_heat_book()
    reply = json.dumps([book] if shape == "array" else book)
    script: list[Step] = [
        AwaitSend(is_opening),
        Recv(json.dumps(book)),
        Wait(1),
        Recv(reply),
        *pongs(2, 5),
    ]
    async with running([script]) as r:
        await r.until(lambda: not r.core.is_awaiting(HEAT))
        await r.conn.apply(r.core.on_overflow(frozenset({HEAT})))
        assert r.core.is_awaiting(HEAT)
        await r.vt.advance(1)
        await r.until(lambda: not r.core.is_awaiting(HEAT))
        assert backpressure_tokens(r.events) == [HEAT]


def test_m6_reader_has_no_queue_clear() -> None:
    """S11 criterion 8 (queue clear on overflow) is deleted."""
    src = inspect.getsource(ShardConnection._read)  # pyright: ignore[reportPrivateUsage]
    assert "clear(" not in src
    assert "_queue.clear" not in src
