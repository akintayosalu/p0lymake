"""Test-only fakes for the S11 connection runner (plan S11, ``ScriptedWsTransport``).

- ``VTime`` is both the ``Clock`` and the injected ``sleep``. A sleep that is requested and
  still pending after a few turns with no connection live is a backoff wait: it is recorded
  and time jumps forward at once (the plan's "fake sleep advances the clock"; ``auto=False``
  turns that off). Any other sleep
  (ping interval, tick, script ``Wait``) waits until the test calls ``advance``.
- ``ScriptedWsTransport`` takes one script per attempt. A script is a list of ``Recv``,
  ``AwaitSend``, ``Wait``, ``Close`` steps, or ``[ConnectError()]``. A script that runs out
  stays silent (``recv`` blocks until the connection is closed). Once every script is used,
  ``connect`` blocks.
"""

from __future__ import annotations

import asyncio
import heapq
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from polymake.marketdata.transport import WsClosed, WsConnection

from ..conftest import T0


@dataclass(frozen=True)
class Recv:
    text: str


@dataclass(frozen=True)
class AwaitSend:
    predicate: Callable[[str], bool]


@dataclass(frozen=True)
class Wait:
    seconds: float


@dataclass(frozen=True)
class Close:
    code: int | None
    reason: str


@dataclass(frozen=True)
class Raise:
    exc: Exception


@dataclass(frozen=True)
class ConnectError:
    pass


Step = Recv | AwaitSend | Wait | Close | Raise | ConnectError


class VTime:
    def __init__(self, start: datetime = T0) -> None:
        self._now = start
        self._waiters: list[tuple[datetime, int, asyncio.Future[None]]] = []
        self._n = 0
        self.auto = True
        self.live: Callable[[], int] = lambda: 0
        self.backoffs: list[float] = []

    def now(self) -> datetime:
        return self._now

    async def sleep(self, seconds: float) -> None:
        if self.auto and self.live() == 0:
            # A ping or tick sleep can start in the same turn a scripted Close ends the
            # connection; the runner cancels it within a few turns. Only a sleep that
            # survives these turns with no live connection is a backoff wait.
            for _ in range(10):
                await asyncio.sleep(0)
        if self.auto and self.live() == 0:
            self.backoffs.append(seconds)
            self._now += timedelta(seconds=seconds)
            await asyncio.sleep(0)
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._n += 1
        heapq.heappush(self._waiters, (self._now + timedelta(seconds=seconds), self._n, fut))
        await fut

    async def settle(self) -> None:
        for _ in range(200):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        end = self._now + timedelta(seconds=seconds)
        await self.settle()
        while self._waiters and self._waiters[0][0] <= end:
            target, _, fut = heapq.heappop(self._waiters)
            if fut.done():
                continue
            self._now = max(self._now, target)
            fut.set_result(None)
            await self.settle()
        self._now = max(self._now, end)
        await self.settle()


class ScriptedConnection:
    def __init__(self, tr: ScriptedWsTransport, script: Sequence[Step]) -> None:
        self._tr = tr
        self._script = list(script)
        self._i = 0
        self._dead = False
        self._wake = asyncio.Event()
        self.sent: list[str] = []
        self.close_calls = 0

    @property
    def closed(self) -> bool:
        return self._dead

    def _die(self) -> None:
        if not self._dead:
            self._dead = True
            self._tr.live -= 1
            self._wake.set()

    async def send(self, text: str) -> None:
        if self._dead:
            raise WsClosed(None, "closed")
        self.sent.append(text)
        self._tr.sent.append((self._tr.vt.now(), text))
        self._wake.set()

    async def recv(self) -> str:
        while True:
            if self._dead:
                raise WsClosed(None, "closed locally")
            step = self._script[self._i] if self._i < len(self._script) else None
            if step is None:
                self._wake.clear()
                await self._wake.wait()
            elif isinstance(step, Recv):
                self._i += 1
                if self._tr.yield_on_recv:
                    await asyncio.sleep(0)
                self._tr.received += 1
                return step.text
            elif isinstance(step, AwaitSend):
                if any(step.predicate(s) for s in self.sent):
                    self._i += 1
                else:
                    self._wake.clear()
                    await self._wake.wait()
            elif isinstance(step, Wait):
                self._i += 1
                await self._tr.vt.sleep(step.seconds)
            elif isinstance(step, Close):
                self._i += 1
                self._die()
                raise WsClosed(step.code, step.reason)
            elif isinstance(step, Raise):
                self._i += 1
                raise step.exc
            else:
                raise AssertionError("ConnectError is only valid as a whole script")

    async def close(self) -> None:
        self.close_calls += 1
        if self._tr.hang_first_close and self.close_calls == 1:
            await asyncio.Event().wait()  # until the caller cancels it
        self._die()


class ScriptedWsTransport:
    def __init__(self, scripts: Sequence[Sequence[Step]], vt: VTime) -> None:
        self._scripts = list(scripts)
        self.vt = vt
        self.live = 0
        self.attempts = 0
        self.received = 0
        self.yield_on_recv = True
        """False: recv returns scripted frames without yielding to other tasks."""
        self.hang_first_close = False
        """True: the first ``close()`` of each connection blocks until cancelled."""
        self.conns: list[ScriptedConnection] = []
        """Successful connects only, in order."""
        self.sent: list[tuple[datetime, str]] = []
        """Every sent frame of every connection, with the clock time."""
        vt.live = lambda: self.live

    async def connect(self, url: str) -> WsConnection:
        if self.attempts >= len(self._scripts):
            await asyncio.Event().wait()
        script = self._scripts[self.attempts]
        self.attempts += 1
        if script and isinstance(script[0], ConnectError):
            raise OSError("scripted connect error")
        conn = ScriptedConnection(self, script)
        self.live += 1
        self.conns.append(conn)
        return conn
