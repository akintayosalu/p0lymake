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
import itertools
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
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
) -> AsyncGenerator[Rig]:
    the_cfg = cfg or MarketDataConfig()
    vt = VTime()
    vt.auto = auto
    transport = ScriptedWsTransport(scripts, vt)
    stats = MarketDataStats(started_at=T0)
    core = SessionCore(0, RUN_ID, the_cfg, SeqCounter(), vt, tokens=TOKENS, stats=stats)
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
    async with running([script], cfg=cfg, publish=publish) as r:
        await r.until(lambda: r.transport.received == 8)  # gate still closed
        assert r.stats.inbound_overflows == 1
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
        # Interim ``on_overflow(None)`` (until M6): every token, awaiting ones included (CAVS had
        # no book yet), because the queue clear may have dropped their replies.
        assert nxt.token_ids == tuple(sorted(TOKENS))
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


async def test_c11_tick_runs_each_second_so_drift_backstop_fires(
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

        def spy() -> Any:
            nonlocal ticks
            ticks += 1
            return real_tick()

        monkeypatch.setattr(r.core, "on_tick", spy)
        # The mismatching change is out of the 5 cent band, so no band event is published;
        # the drift check (kept until M5b) still sees it on the full book.
        await r.until(lambda: r.stats.bbo_mismatch_total == 1)
        await r.vt.advance(62)
        resyncs = [p for p in r.statuses() if p.kind is K.RESYNC_REQUESTED]
        assert [(p.token_ids, p.reason) for p in resyncs] == [((HEAT,), FeedReason.BBO_MISMATCH)]
        assert ticks >= 60
        assert [json.loads(s)["operation"] for _, s in r.transport.sent[-2:]] == [
            "unsubscribe",
            "subscribe",
        ]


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
    gate = Gate(status_is(K.RESYNC_REQUESTED, FeedReason.BBO_MISMATCH))
    script: list[Step] = [
        AwaitSend(is_opening),
        Recv(book_frame(HEAT)),
        Recv(book_frame(CAVS)),
        Recv(mismatch_delta(HEAT)),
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
            if status_is(K.RESYNC_REQUESTED, FeedReason.BBO_MISMATCH)(e)
        )
        nxt = gate.events[i + 1]
        assert status_is(K.RESYNC_REQUESTED, FeedReason.BACKPRESSURE)(nxt)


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
