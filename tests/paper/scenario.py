"""A small paper scenario: one soccer moneyline, one smart wallet set, a fake live book."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from polymake.contracts.venue import NoQuote, Quote
from polymake.events.base import EventBase
from polymake.events.book import PriceLevel
from polymake.events.clock import Tick
from polymake.events.market import (
    LifecyclePayload,
    MarketDiscovered,
    MarketDiscoveredPayload,
    MarketInfo,
    MarketLifecycleChanged,
    OutcomeToken,
)
from polymake.events.primitives import Component, LifecycleState, ResolutionKind, Side, Sport
from polymake.events.signal import WalletTradeSeen, WalletTradeSeenPayload
from polymake.events.wallet import SmartWalletSet, SmartWalletSetPayload, WalletScore, WalletTrade
from polymake.paper import PaperEngine, build
from polymake.paper_config import PaperConfig
from tests.conftest import T0, FixedClock

D = Decimal
W1 = "0x" + "1" * 40
W2 = "0x" + "2" * 40
KICKOFF = T0 + timedelta(hours=3)
COND = "0xcond1"


def config(tmp: Path, **extra: Any) -> PaperConfig:
    return PaperConfig.model_validate(
        {
            "wallets_config": str(tmp / "wallets.toml"),
            "store_path": str(tmp / "paper.sqlite"),
            "followings": [
                {
                    "name": "f1",
                    "rule": {"definition_id": "follow", "version": "1"},
                    "set": {"definition_id": "sports_pnl", "version": "1"},
                }
            ],
            **extra,
        }
    )


class FakeQuotes:
    """Asks 0.42 x 1000 and bids at ``bid`` x 1000 for every token; counts calls."""

    def __init__(self) -> None:
        self.bid: str | None = "0.40"
        self.calls = 0

    async def quote(self, token_id: str, at: datetime) -> Quote | NoQuote:
        self.calls += 1
        bids = () if self.bid is None else (PriceLevel(price=D(self.bid), size=D(1000)),)
        asks = (PriceLevel(price=D("0.42"), size=D(1000)),)
        return Quote(bids=bids, asks=asks, source="own_book")


class Harness:
    """An engine plus the store a caller would keep (inputs and outputs, ticks excluded)."""

    def __init__(self, cfg: PaperConfig, kill: Callable[[], bool] = lambda: False) -> None:
        self.quotes = FakeQuotes()
        self.clock = FixedClock()
        self.engine: PaperEngine = build(
            cfg, quotes=self.quotes, clock=self.clock, kill_switch=kill
        )
        self.stored: list[EventBase] = []

    async def feed(self, *events: EventBase) -> list[EventBase]:
        out: list[EventBase] = []
        for e in events:
            self.clock.set(e.ts)
            produced = await self.engine.dispatch(e)
            self.stored += [x for x in (e, *produced) if not isinstance(x, Tick)]
            out += produced
        return out


def market() -> MarketDiscovered:
    return MarketDiscovered(
        event_id=UUID(int=1),
        ts=T0,
        source=Component.DISCOVERY,
        payload=MarketDiscoveredPayload(
            market=MarketInfo(
                market_id="m1",
                condition_id=COND,
                slug=None,
                question="Arsenal vs Chelsea?",
                sport=Sport.SOCCER,
                outcomes=(
                    OutcomeToken(token_id="tokA", outcome="Arsenal"),
                    OutcomeToken(token_id="tokB", outcome="Chelsea"),
                ),
                game_start_at=KICKOFF,
                liquidity=None,
                event_slug=None,
                accepting_orders=True,
                sports_market_type="moneyline",
            )
        ),
    )


def smart_set() -> SmartWalletSet:
    as_of = T0 - timedelta(days=1)
    return SmartWalletSet(
        event_id=UUID(int=2),
        ts=T0,
        source=Component.WALLETS,
        payload=SmartWalletSetPayload(
            definition_id="sports_pnl",
            version="1",
            as_of=as_of,
            candidates=2,
            wallets=(
                WalletScore(wallet=W1, score=D(10), n_markets=3, capped=False),
                WalletScore(wallet=W2, score=D(5), n_markets=3, capped=False),
            ),
        ),
    )


def seen(n: int, wallet: str = W1, *, minutes: int = 10, token: str = "tokA") -> WalletTradeSeen:
    at = T0 + timedelta(minutes=minutes)
    fill = WalletTrade(
        token_id=token,
        condition_id=COND,
        outcome_index=0,
        side=Side.BUY,
        price=D("0.40"),
        size=D(100),
        at=at,
        event_slug="e",
        tx_hash=f"0x{n:064x}",
    )
    seen_at = at + timedelta(seconds=150)
    return WalletTradeSeen(
        event_id=UUID(int=100 + n),
        ts=seen_at,
        source=Component.WALLETS,
        payload=WalletTradeSeenPayload(wallet=wallet, fills=(fill,), seen_at=seen_at),
    )


def tick(minutes: int) -> Tick:
    return Tick(ts=T0 + timedelta(minutes=minutes), source=Component.WATCHERS)


def resolved(winner: str = "tokA") -> MarketLifecycleChanged:
    return MarketLifecycleChanged(
        event_id=UUID(int=3),
        ts=KICKOFF + timedelta(hours=4),
        source=Component.DISCOVERY,
        payload=LifecyclePayload(
            market_id="m1",
            condition_id=COND,
            from_state=LifecycleState.WATCHING,
            to_state=LifecycleState.RESOLVED,
            resolution_kind=ResolutionKind.NORMAL,
            winning_token_id=winner,
        ),
    )
