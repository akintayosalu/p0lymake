"""Offline rig for ``polymake-paper run``: one NBA moneyline from the Gamma fixtures.

Gamma is ``ScriptedGammaSource`` over the Lakers-Grizzlies moneyline (kickoff 30 min after
``NOW``); the market WebSocket is ``ScriptedWsTransport`` answering the subscribe frame with a
synthetic book (asks 0.50, bids 0.47) for both outcomes; the Data API is ``httpx.MockTransport``
serving one BUY of 100 @ 0.47 by the followed wallet. ``VTime`` is the clock and the sleep;
real time is only a hang guard.
"""

from __future__ import annotations

import asyncio
import copy
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from polymake.discovery.config import DiscoveryConfig, LeagueConfig
from polymake.events.base import EventBase
from polymake.events.primitives import Component, Sport
from polymake.events.wallet import SmartWalletSet, SmartWalletSetPayload, WalletScore
from polymake.execution.venues.live import FIRST_BOOK_WAIT
from polymake.marketdata.config import MarketDataConfig
from polymake.paper_config import PaperConfig
from polymake.paper_run import PaperDeps, run_paper
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.data_api import HttpDataApiClient
from tests.discovery.service_helpers import NOW, ScriptedGammaSource, read_fixture
from tests.marketdata.fakes import AwaitSend, Recv, ScriptedWsTransport, Step, VTime
from tests.marketdata.ws_helpers import recv_data

GUARD = 30.0
W = "0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e"
MARKET_ID = "7058801"
NBA_TAG = 745
_EVENT_ID = "1392363"
_DATA_API = Path(__file__).resolve().parents[1] / "fixtures" / "data_api"
_EMPTY: dict[str, Any] = {"data": [], "pagination": {"has_more": False, "next_cursor": None}}


def _event() -> dict[str, Any]:
    page = json.loads(read_fixture("events_nba_p1.json"))
    event = next(e for e in page["events"] if e["id"] == _EVENT_ID)
    event["markets"] = [m for m in event["markets"] if m["id"] == MARKET_ID]
    return cast("dict[str, Any]", event)


EVENT = _event()
_MARKET = EVENT["markets"][0]
COND: str = _MARKET["conditionId"]
TOK, SIB = cast("list[str]", json.loads(_MARKET["clobTokenIds"]))


def listing() -> str:
    return json.dumps({"events": [EVENT]})


def resolved_body() -> str:
    """The by-id body once the game is over: closed, Lakers (``TOK``) won."""
    market = copy.deepcopy(_MARKET)
    market["events"] = [{k: v for k, v in EVENT.items() if k != "markets"}]
    market.update(
        closed=True,
        outcomePrices='["1","0"]',
        umaResolutionStatus="resolved",
        acceptingOrders=False,
    )
    return json.dumps({"markets": [market]})


def book_frame() -> str:
    """Both outcomes' books in one array, as the server sends after a subscribe."""
    (first, _) = cast("list[dict[str, Any]]", json.loads(recv_data("session_nba_ml.jsonl")[0]))
    books: list[dict[str, Any]] = []
    for token, bid, ask in ((TOK, "0.47", "0.50"), (SIB, "0.50", "0.53")):
        books.append(
            {
                **first,
                "asset_id": token,
                "market": COND,
                "bids": [{"price": bid, "size": "1000"}],
                "asks": [{"price": ask, "size": "1000"}],
            }
        )
    return json.dumps(books)


def subscribes(text: str) -> bool:
    return text != "PING"


def ws_script() -> list[Step]:
    return [AwaitSend(subscribes), Recv(book_frame())]


def bad_ws_script() -> list[Step]:
    """Unparsable books past ``max_snapshot_retries``: market data stops on a fatal error."""
    (book, _) = cast("list[dict[str, Any]]", json.loads(book_frame()))
    bad = json.dumps({**book, "bids": [{"price": "1.5", "size": "10"}]})
    return [AwaitSend(subscribes), *(Recv(bad) for _ in range(6))]


def trade_row() -> dict[str, Any]:
    row = json.loads((_DATA_API / "v2_trades_user_p1.json").read_text())["data"][0]
    return {
        **row,
        "proxyWallet": W,
        "token_id": TOK,
        "condition_id": COND,
        "side": "BUY",
        "size": 100,
        "price": 0.47,
        "timestamp": int((NOW - timedelta(minutes=1)).timestamp()),
    }


class Api:
    """Serves ``trade_row()`` for ``W``; records every query."""

    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        """Trade queries only."""
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        q = dict(request.url.params)
        if request.url.path == "/v2/trades":
            self.requests.append(q)
        if request.url.path != "/v2/trades" or "cursor" in q or q.get("user") != W:
            return httpx.Response(200, json=_EMPTY)
        body = {"data": [trade_row()], "pagination": {"has_more": False, "next_cursor": None}}
        return httpx.Response(200, json=body)


def smart_set() -> SmartWalletSet:
    as_of = NOW - timedelta(days=1)
    score = WalletScore(wallet=W, score=Decimal(100), n_markets=10, capped=False)
    payload = SmartWalletSetPayload(
        definition_id="sports_pnl", version="1", as_of=as_of, candidates=1, wallets=(score,)
    )
    return SmartWalletSet(ts=as_of, source=Component.WALLETS, payload=payload)


async def write_store(path: Path, events: Sequence[EventBase]) -> None:
    store = await SqliteEventStore.open(path, clock=VTime(NOW))
    try:
        await store.append_many(events)
    finally:
        await store.close()


async def read_store(path: Path) -> list[EventBase]:
    store = await SqliteEventStore.open_read_only(path, clock=VTime(NOW))
    try:
        return [se.event for se in sorted([se async for se in store.replay()], key=lambda s: s.seq)]
    finally:
        await store.close()


async def setup_dirs(tmp: Path) -> None:
    """The wallets store (one smart set), its config and the paper folder."""
    await write_store(tmp / "wallets.sqlite", [smart_set()])
    (tmp / "wallets.toml").write_text(f'store_path = "{tmp / "wallets.sqlite"}"\n')
    (tmp / "paper").mkdir()


def config(tmp: Path) -> PaperConfig:
    following = {
        "name": "f1",
        "rule": {"definition_id": "follow", "version": "1"},
        "set": {"definition_id": "sports_pnl", "version": "1"},
    }
    discovery = DiscoveryConfig(
        leagues=(LeagueConfig(code="nba", sport=Sport.NBA),), poll_interval=timedelta(minutes=2)
    )
    quiet = MarketDataConfig(
        both_books="always",
        ping_interval=timedelta(days=2),
        pong_timeout=timedelta(days=3),
        snapshot_timeout=timedelta(days=3),
    )
    return PaperConfig.model_validate(
        {
            "wallets_config": str(tmp / "wallets.toml"),
            "store_path": str(tmp / "paper" / "paper.sqlite"),
            "followings": [following],
            "discovery": discovery,
            "marketdata": quiet,
        }
    )


@dataclass
class Rig:
    cfg: PaperConfig
    tmp: Path
    vt: VTime = field(default_factory=lambda: VTime(NOW))
    api: Api = field(default_factory=Api)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    batches: list[list[EventBase]] = field(default_factory=lambda: list[list[EventBase]]())
    """Every ``append_many`` of the paper store, in order."""
    script: list[Step] = field(default_factory=ws_script)
    first_book_wait: timedelta = FIRST_BOOK_WAIT
    gamma: ScriptedGammaSource | None = None
    ws: ScriptedWsTransport | None = None
    task: asyncio.Task[int] | None = None

    def start(self) -> None:
        self.vt.auto = False
        self.gamma = ScriptedGammaSource(
            sports_text=read_fixture("sports.json"),
            listings={NBA_TAG: {None: listing()}},
            stamp=self.vt.now,
        )
        self.ws = ScriptedWsTransport([self.script], self.vt)
        data_api = HttpDataApiClient(
            transport=self.api.transport, sleep=self.vt.sleep, clock=self.vt
        )
        deps = PaperDeps(
            clock=self.vt,
            gamma=self.gamma,
            ws=self.ws,
            data_api=data_api,
            stop=self.stop,
            sleep=self.vt.sleep,
            first_book_wait=self.first_book_wait,
        )
        self.task = asyncio.create_task(run_paper(self.cfg, self.tmp / "wallets.sqlite", deps))

    def stored(self) -> list[EventBase]:
        return [e for b in self.batches for e in b]

    async def until(self, pred: Callable[[], bool], what: str, step: float = 1.0) -> None:
        """Advance virtual time by ``step`` until ``pred()``; fails after ``GUARD`` real s."""
        deadline = time.monotonic() + GUARD
        while not pred():
            if time.monotonic() > deadline:
                raise AssertionError(f"hang guard: {what}")
            if self.task is not None and self.task.done():
                raise AssertionError(f"run ended ({self.task.result()}) before {what}")
            await self.vt.advance(step)
            await asyncio.sleep(0.005)

    async def finish(self) -> int:
        assert self.task is not None
        self.stop.set()
        return await self.exit_code()

    async def exit_code(self) -> int:
        assert self.task is not None
        deadline = time.monotonic() + GUARD
        while not self.task.done():
            if time.monotonic() > deadline:
                raise AssertionError("hang guard: run did not exit")
            await self.vt.advance(1)
            await asyncio.sleep(0.005)
        return self.task.result()


def spy_appends(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, fail_on: type[EventBase] | None = None
) -> None:
    """Record every paper-store batch; a batch holding a ``fail_on`` event raises ``OSError``
    (the drive went away) before anything is written."""
    original = SqliteEventStore.append_many

    async def spy(self: SqliteEventStore, events: Sequence[EventBase]) -> list[int]:
        if fail_on is not None and any(isinstance(e, fail_on) for e in events):
            raise OSError("disk I/O error")
        rig.batches.append(list(events))  # only the paper store is writable
        return await original(self, events)

    monkeypatch.setattr(SqliteEventStore, "append_many", spy)
