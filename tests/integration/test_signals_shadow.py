"""L2: ``polymake-signals shadow`` end to end, offline (plan docs/plans/phase3-signals.md, L2).

``HttpDataApiClient`` runs over ``httpx.MockTransport``. The trade row is a copy of a
``v2_trades_user_p1.json`` row moved onto a SYNTHETIC moneyline market; the smart set and the
market are built here in ``tmp_path`` stores. The injected sleep advances the clock, so cycles
run without real waiting.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest

from polymake._cli import load_model
from polymake.backtest.config import BacktestConfig
from polymake.events import (
    Component,
    EventBase,
    MarketDiscovered,
    MarketDiscoveredPayload,
    MarketInfo,
    OutcomeToken,
    Sport,
)
from polymake.events.signal import SmartFlowSignal, WalletTradeSeen
from polymake.events.wallet import SmartWalletSet, SmartWalletSetPayload, WalletScore
from polymake.signals_cli import load_config, main
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import FixedClock

REPO = Path(__file__).resolve().parents[2]
FIX = REPO / "tests" / "fixtures" / "data_api"
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
W = "0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e"
TOK, SIB, COND = "111", "222", "0x" + "c" * 64
EMPTY: dict[str, Any] = {"data": [], "pagination": {"has_more": False, "next_cursor": None}}


def _row(at: datetime, tx: str | None = None) -> dict[str, Any]:
    """A BUY of 100 @ 0.48 ($48: passes follow@1's $25 minimum) on TOK at ``at``."""
    row = json.loads((FIX / "v2_trades_user_p1.json").read_text())["data"][0]
    return {
        **row,
        "transaction_hash": tx or row["transaction_hash"],
        "token_id": TOK,
        "condition_id": COND,
        "side": "BUY",
        "size": 100,
        "price": 0.48,
        "timestamp": int(at.timestamp()),
    }


class Api:
    """Serves ``rows`` for W from request number ``from_call`` on (404 before it if ``fail``);
    records every query."""

    def __init__(
        self, rows: Sequence[dict[str, Any]] = (), from_call: int = 1, *, fail: bool = False
    ) -> None:
        self.rows, self.from_call, self.fail = list(rows), from_call, fail
        self.requests: list[dict[str, str]] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        q = dict(request.url.params)
        self.requests.append(q)
        late = len(self.requests) < self.from_call
        if late and self.fail:
            return httpx.Response(404, text='{"error": "nope"}')
        if request.url.path != "/v2/trades" or "cursor" in q or q["user"] != W or late:
            return httpx.Response(200, json=EMPTY)
        body = {"data": self.rows, "pagination": {"has_more": False, "next_cursor": None}}
        return httpx.Response(200, json=body)


def _smart_set() -> SmartWalletSet:
    as_of = NOW - timedelta(days=1)
    score = WalletScore(wallet=W, score=Decimal(100), n_markets=10, capped=False)
    payload = SmartWalletSetPayload(
        definition_id="sports_pnl", version="1", as_of=as_of, candidates=1, wallets=(score,)
    )
    return SmartWalletSet(ts=as_of, source=Component.WALLETS, payload=payload)


def _market() -> MarketDiscovered:
    info = MarketInfo(
        market_id="m1",
        condition_id=COND,
        slug=None,
        question="Game?",
        sport=Sport.SOCCER,
        outcomes=(OutcomeToken(token_id=TOK, outcome="A"), OutcomeToken(token_id=SIB, outcome="B")),
        game_start_at=NOW + timedelta(hours=2),
        liquidity=None,
        event_slug=None,
        accepting_orders=None,
        sports_market_type="moneyline",
    )
    payload = MarketDiscoveredPayload(market=info, raw=None)
    return MarketDiscovered(
        event_id=UUID(int=1),
        ts=NOW - timedelta(days=1),
        source=Component.DISCOVERY,
        payload=payload,
    )


async def _append(path: Path, events: Sequence[EventBase]) -> None:
    store = await SqliteEventStore.open(path, clock=FixedClock(NOW))
    try:
        await store.append_many(events)
    finally:
        await store.close()


async def _read(path: Path) -> tuple[int, list[EventBase]]:
    store = await SqliteEventStore.open_read_only(path, clock=FixedClock(NOW))
    try:
        return await store.last_seq(), [se.event async for se in store.replay()]
    finally:
        await store.close()


def _setup(tmp_path: Path, store: str = "signals.sqlite") -> Path:
    """Wallets and recording stores plus both configs; returns the signals config path."""
    asyncio.run(_append(tmp_path / "wallets.sqlite", [_smart_set()]))
    asyncio.run(_append(tmp_path / "events.sqlite", [_market()]))
    (tmp_path / "wallets.toml").write_text(
        f'store_path = "{tmp_path / "wallets.sqlite"}"\n'
        f'recording_store_path = "{tmp_path / "events.sqlite"}"\n'
    )
    cfg = tmp_path / "signals.toml"
    cfg.write_text(
        "config_version = 1\n"
        f'wallets_config = "{tmp_path / "wallets.toml"}"\n'
        f'recording_store_path = "{tmp_path / "events.sqlite"}"\n'
        f'store_path = "{tmp_path / store}"\n'
        '[[followings]]\nname = "f1"\n'
        'rule = { definition_id = "follow", version = "1" }\n'
        'set = { definition_id = "sports_pnl", version = "1" }\n'
    )
    return cfg


def run(cfg: Path, api: Api, cycles: int) -> int:
    clock = FixedClock(NOW)

    async def sleep(seconds: float) -> None:
        clock.set(clock.now() + timedelta(seconds=seconds))

    argv = ["shadow", "--config", str(cfg)]
    return main(argv, transport=api.transport, clock=clock, sleep=sleep, cycles=cycles)


def test_one_cycle_stores_the_order_and_its_signal_and_nothing_elsewhere(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _setup(tmp_path)
    before = [asyncio.run(_read(tmp_path / n))[0] for n in ("wallets.sqlite", "events.sqlite")]
    caplog.set_level(logging.INFO)
    assert run(cfg, Api([_row(NOW - timedelta(seconds=170))]), cycles=1) == 0

    _, stored = asyncio.run(_read(tmp_path / "signals.sqlite"))
    (order,) = [e for e in stored if isinstance(e, WalletTradeSeen)]
    (signal,) = [e for e in stored if isinstance(e, SmartFlowSignal)]
    assert len(stored) == 2
    assert signal.causation_id == order.event_id
    assert (signal.payload.wallet, signal.payload.token_id) == (W, TOK)
    after = [asyncio.run(_read(tmp_path / n))[0] for n in ("wallets.sqlite", "events.sqlite")]
    assert after == before
    # The first poll is backlog: stored and evaluated, not a lag sample.
    assert "final: orders=1 lag_n=0" in caplog.text
    assert "f1=1" in caplog.text


def test_lag_of_an_order_seen_on_a_later_poll_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _setup(tmp_path)
    # Indexed 170 s before the second cycle, which starts MIN_CYCLE (15 s) after the first.
    api = Api([_row(NOW + timedelta(seconds=15 - 170))], from_call=2)
    caplog.set_level(logging.INFO)
    assert run(cfg, api, cycles=2) == 0
    assert len(api.requests) == 2
    assert "final: orders=1 lag_n=1 lag_p50=170s lag_p90=170s signals: f1=1" in caplog.text


def test_orders_polled_before_a_wallets_first_successful_poll_are_not_lag_samples(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _setup(tmp_path)
    api = Api([_row(NOW - timedelta(seconds=170))], from_call=2, fail=True)
    caplog.set_level(logging.INFO)
    assert run(cfg, api, cycles=2) == 0
    assert "final: orders=1 lag_n=0" in caplog.text


def test_restart_neither_stores_nor_reevaluates_seen_orders_and_keeps_rule_state(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _setup(tmp_path)
    signals = tmp_path / "signals.sqlite"
    first = _row(NOW - timedelta(seconds=170))
    assert run(cfg, Api([first]), cycles=1) == 0
    seq, _ = asyncio.run(_read(signals))

    caplog.set_level(logging.INFO)
    assert run(cfg, Api([first]), cycles=1) == 0
    assert asyncio.run(_read(signals))[0] == seq
    assert "final: orders=0 lag_n=0 lag_p50=- lag_p90=- signals: f1=0" in caplog.text

    # A second BUY on the same market, with the first no longer served: follow@1's ``repeat``
    # state comes from the stored first order alone.
    second = _row(NOW - timedelta(seconds=100), tx="0x" + "d" * 64)
    assert run(cfg, Api([second]), cycles=1) == 0
    _, stored = asyncio.run(_read(signals))
    assert [type(e) for e in stored] == [WalletTradeSeen, SmartFlowSignal, WalletTradeSeen]


@pytest.mark.parametrize("store", ["wallets.sqlite", "events.sqlite"])
def test_store_path_on_another_store_is_refused(tmp_path: Path, store: str) -> None:
    cfg = _setup(tmp_path, store=store)
    api = Api([_row(NOW)])
    assert run(cfg, api, cycles=1) == 2
    assert api.requests == []


def test_committed_config_has_the_eight_backtest_followings() -> None:
    signals = load_config(REPO / "config" / "signals.toml").followings
    assert signals == load_model(REPO / "config" / "backtest.toml", BacktestConfig).followings
    assert len(signals) == 8
