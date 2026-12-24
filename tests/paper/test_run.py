"""``polymake-paper run`` offline: discovery, polling, subscribe on first quote, restart, faults."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from polymake.events.base import EventBase
from polymake.events.book import BandSnapshot
from polymake.events.clock import Tick
from polymake.events.feed import FeedStatus, FeedStatusKind
from polymake.events.market import MarketLifecycleChanged
from polymake.events.marketdata import TradeObserved
from polymake.events.order import OrderFilled, OrderIntent
from polymake.events.position import PositionSettled
from polymake.events.primitives import LifecycleState
from polymake.events.risk import RiskDecision
from polymake.events.signal import SmartFlowSignal, WalletTradeSeen
from polymake.events.wallet import SmartWalletSet
from polymake.paper_cli import main
from polymake.store.sqlite import SqliteEventStore
from polymake.strategy.engine import StrategyEngine
from tests.conftest import make_band_snapshot, make_trade
from tests.discovery.service_helpers import NOW, ScriptedGammaSource, read_fixture
from tests.marketdata.fakes import ScriptedWsTransport, VTime
from tests.paper.live_rig import (
    COND,
    NBA_TAG,
    SIB,
    TOK,
    Rig,
    bad_ws_script,
    config,
    read_store,
    resolved_body,
    setup_dirs,
    spy_appends,
    write_store,
)

D = Decimal
ENTRY = [WalletTradeSeen, SmartFlowSignal, OrderIntent, RiskDecision, OrderFilled]


def kinds(events: Sequence[EventBase]) -> list[type[EventBase]]:
    return [type(e) for e in events]


def has(rig: Rig, kind: type[EventBase]) -> bool:
    return any(isinstance(e, kind) for e in rig.stored())


def books(rig: Rig) -> set[str]:
    return {e.payload.token_id for e in rig.stored() if isinstance(e, BandSnapshot)}


def subscribed(rig: Rig) -> set[str]:
    assert rig.ws is not None
    return {t for _, s in rig.ws.sent if s != "PING" for t in json.loads(s).get("assets_ids", [])}


async def test_signal_to_settlement_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    await setup_dirs(tmp_path)
    rig = Rig(config(tmp_path), tmp_path)
    spy_appends(monkeypatch, rig)
    rig.start()
    await rig.until(lambda: has(rig, OrderFilled), "entry fill")

    # one append_many per dispatch: the order, its signal, intent, decision and fill
    (entry,) = [b for b in rig.batches if isinstance(b[0], WalletTradeSeen)]
    assert kinds(entry) == ENTRY
    fill = entry[-1]
    assert isinstance(fill, OrderFilled)
    # fixed@2: $100 at limit 0.47 + 0.03, taken from the live ask
    assert (fill.payload.token_id, fill.payload.quote_source) == (TOK, "own_book")
    assert [(lv.price, lv.size) for lv in fill.payload.levels] == [(D("0.50"), D(200))]
    # only the traded market is subscribed, on its first quote; its books are stored
    assert subscribed(rig) == {TOK, SIB}
    await rig.until(lambda: books(rig) == {TOK, SIB}, "both books stored")
    feed = {e.payload.kind for e in rig.stored() if isinstance(e, FeedStatus)}
    assert {FeedStatusKind.STARTED, FeedStatusKind.CONNECTED} <= feed

    await rig.vt.advance(10)  # a tick: holding, nothing to do
    assert rig.gamma is not None
    rig.gamma.listings = {NBA_TAG: {}}
    rig.gamma.markets_text = resolved_body()
    await rig.until(lambda: has(rig, PositionSettled), "settlement", step=10)
    assert await rig.finish() == 0

    (settled,) = [b for b in rig.batches if any(isinstance(e, PositionSettled) for e in b)]
    resolved = settled[0]
    assert isinstance(resolved, MarketLifecycleChanged)
    assert resolved.payload.to_state is LifecycleState.RESOLVED
    assert resolved.payload.condition_id == COND
    assert not any(isinstance(e, Tick) for e in rig.stored())
    assert "final: f1 equity=" in caplog.text and "open=0/25" in caplog.text


async def test_restart_restores_and_never_redispatches_a_stored_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await setup_dirs(tmp_path)
    first = Rig(config(tmp_path), tmp_path)
    spy_appends(monkeypatch, first)
    first.start()
    await first.until(lambda: has(first, OrderFilled), "entry fill")
    assert await first.finish() == 0

    caplog.set_level(logging.INFO)
    again = Rig(config(tmp_path), tmp_path, vt=VTime(NOW + timedelta(minutes=1)))
    spy_appends(monkeypatch, again)
    again.start()
    # the open position's market is subscribed at startup, before any quote
    await again.until(lambda: subscribed(again) == {TOK, SIB}, "startup subscribe")
    await again.until(lambda: len(again.api.requests) >= 2, "two polls of the same order", 15)
    assert await again.finish() == 0

    assert not any(
        isinstance(e, WalletTradeSeen | OrderIntent | SmartWalletSet) for e in again.stored()
    )
    stored = [type(e) for e in await read_store(tmp_path / "paper" / "paper.sqlite")]
    assert (stored.count(WalletTradeSeen), stored.count(SmartWalletSet)) == (1, 1)
    assert "1 open positions subscribed" in caplog.text
    assert "final: f1 equity=" in caplog.text and "open=1/25" in caplog.text


async def test_retention_deletes_only_old_band_books_and_keeps_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await setup_dirs(tmp_path)
    path = tmp_path / "paper" / "paper.sqlite"
    first = Rig(config(tmp_path), tmp_path)
    spy_appends(monkeypatch, first)
    first.start()
    await first.until(lambda: has(first, OrderFilled), "entry fill")
    assert await first.finish() == 0
    old, recent = NOW - timedelta(days=8), NOW - timedelta(days=6)
    old_book = make_band_snapshot(ts=old, token_id="tokOld")
    await write_store(
        path, [old_book, make_band_snapshot(ts=recent, token_id="tokNew"), make_trade(ts=old)]
    )

    caplog.set_level(logging.INFO)
    cfg = config(tmp_path).model_copy(update={"book_retention": timedelta(days=7)})
    again = Rig(cfg, tmp_path, vt=VTime(NOW + timedelta(minutes=1)))
    spy_appends(monkeypatch, again)
    again.start()
    await again.until(lambda: "retention: deleted 1 book events" in caplog.text, "retention")
    assert await again.finish() == 0

    store = await SqliteEventStore.open_read_only(path, clock=VTime(NOW))
    try:
        kept = {
            t: len([e async for e in store.read_book(t, start=old, end=NOW + timedelta(days=1))])
            for t in ("tokOld", "tokNew", TOK)
        }
        trades = [se async for se in store.replay(types=[TradeObserved])]
    finally:
        await store.close()
    assert kept["tokOld"] == 0 and kept["tokNew"] == 1 and kept[TOK] > 0
    assert any(se.event.ts == old for se in trades)
    assert "final: f1 equity=" in caplog.text and "open=1/25" in caplog.text


def _boom(monkeypatch: pytest.MonkeyPatch) -> None:
    original = StrategyEngine.handle

    async def boom(self: StrategyEngine, event: EventBase) -> Sequence[EventBase]:
        if isinstance(event, SmartFlowSignal):
            raise RuntimeError("boom")
        return await original(self, event)

    monkeypatch.setattr(StrategyEngine, "handle", boom)


@pytest.mark.parametrize(
    ("fault", "message"),
    [("handler", "RuntimeError: boom"), ("store", "OSError: disk I/O error")],
)
async def test_a_failed_dispatch_stops_the_run_and_stores_nothing_of_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fault: str,
    message: str,
) -> None:
    await setup_dirs(tmp_path)
    rig = Rig(config(tmp_path), tmp_path)
    if fault == "handler":
        _boom(monkeypatch)
        spy_appends(monkeypatch, rig)
    else:
        spy_appends(monkeypatch, rig, fail_on=WalletTradeSeen)
    rig.start()
    assert await rig.exit_code() == 1  # no stop requested
    assert caplog.text.count(message) == 1  # one traceback
    assert "while dispatching wallet." in caplog.text
    stored = await read_store(tmp_path / "paper" / "paper.sqlite")
    assert not any(isinstance(e, WalletTradeSeen | SmartFlowSignal) for e in stored)
    assert _lock_is_free(tmp_path / "paper" / "paper.sqlite.lock")


async def test_a_fatal_market_data_stop_stops_the_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    await setup_dirs(tmp_path)
    rig = Rig(
        config(tmp_path),
        tmp_path,
        script=bad_ws_script(),
        first_book_wait=timedelta(milliseconds=50),
    )
    rig.start()
    assert await rig.exit_code() == 1
    assert "MarketDataStopped" in caplog.text
    assert _lock_is_free(tmp_path / "paper" / "paper.sqlite.lock")


async def test_a_forced_exit_stops_at_once_without_draining(tmp_path: Path) -> None:
    await setup_dirs(tmp_path)
    rig = Rig(config(tmp_path), tmp_path)
    rig.start()
    await rig.until(lambda: rig.api.requests != [], "first poll")
    assert rig.task is not None
    rig.task.cancel()  # what run_until_signalled does on a second Ctrl-C
    async with asyncio.timeout(10):
        await asyncio.wait({rig.task})
    assert rig.task.cancelled()
    assert _lock_is_free(tmp_path / "paper" / "paper.sqlite.lock")


def _lock_is_free(path: Path) -> bool:
    fd = os.open(path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


TOML = """
config_version = 1
wallets_config = "{dir}/wallets.toml"
store_path = "{store}"

[[followings]]
name = "f1"
rule = {{ definition_id = "follow", version = "1" }}
set = {{ definition_id = "sports_pnl", version = "1" }}
"""


@pytest.mark.parametrize(
    ("store", "lock", "message"),
    [
        ("missing/paper.sqlite", False, "does not exist"),
        ("paper/paper.sqlite", True, "is held by pid"),
        ("wallets.sqlite", False, "must be its own file"),
        ("paper/events.sqlite", False, "must be its own file"),
    ],
)
def test_run_refuses_to_start(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    store: str,
    lock: bool,
    message: str,
) -> None:
    asyncio.run(setup_dirs(tmp_path))
    path = tmp_path / "paper.toml"
    path.write_text(TOML.format(dir=tmp_path, store=tmp_path / store))
    fd = os.open(tmp_path / "paper" / "paper.sqlite.lock", os.O_RDWR | os.O_CREAT)
    try:
        if lock:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, b"4242\n")
        fakes = Rig(config(tmp_path), tmp_path)
        gamma = ScriptedGammaSource(sports_text=read_fixture("sports.json"), listings={})
        ws = ScriptedWsTransport([], VTime())
        argv = ["run", "--config", str(path)]
        assert main(argv, gamma=gamma, ws=ws, transport=fakes.api.transport) == 2
    finally:
        os.close(fd)
    assert message in caplog.text + capsys.readouterr().err
    assert not (tmp_path / "missing").exists()
    assert not (tmp_path / "paper" / "paper.sqlite").exists()
