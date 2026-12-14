"""Synthetic discovery events for S7/S8 tests, built with the real event classes.

The shared ``make_discovered``/``make_lifecycle`` factories are fixed to market ``m1``;
S8 needs many markets, so these take the market id and attributes as arguments.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from polymake.events import (
    Component,
    LifecyclePayload,
    LifecycleState,
    MarketDiscovered,
    MarketDiscoveredPayload,
    MarketInfo,
    MarketLifecycleChanged,
    OutcomeToken,
    Sport,
)
from tests.conftest import T0

_counter = [0]


def _next_id() -> UUID:
    _counter[0] += 1
    return UUID(int=10_000 + _counter[0])


def info(
    market_id: str = "m1",
    *,
    game_id: str | None = "100",
    sports_market_type: str | None = "moneyline",
    liquidity: str | None = None,
    accepting_orders: bool | None = True,
    tokens: tuple[str, str] | None = None,
    neg_risk: bool | None = None,
    extra_tokens: tuple[str, ...] = (),
) -> MarketInfo:
    a, b = tokens or (f"{market_id}-tokA", f"{market_id}-tokB")
    return MarketInfo(
        market_id=market_id,
        condition_id=f"0xc-{market_id}",
        slug=None,
        question=f"Q {market_id}?",
        sport=Sport.NFL,
        outcomes=(
            OutcomeToken(token_id=a, outcome="A"),
            OutcomeToken(token_id=b, outcome="B"),
            *(OutcomeToken(token_id=t, outcome=f"X{n}") for n, t in enumerate(extra_tokens)),
        ),
        game_start_at=T0,
        liquidity=None if liquidity is None else Decimal(liquidity),
        event_slug=None,
        accepting_orders=accepting_orders,
        league="nfl",
        game_id=game_id,
        sports_market_type=sports_market_type,
        neg_risk=neg_risk,
    )


def discovered(market: MarketInfo, *, ts: datetime = T0) -> MarketDiscovered:
    return MarketDiscovered(
        event_id=_next_id(),
        ts=ts,
        source=Component.DISCOVERY,
        payload=MarketDiscoveredPayload(market=market),
    )


def lifecycle(
    market_id: str = "m1",
    *,
    from_state: str | None,
    to_state: str,
    ts: datetime = T0,
    **extra: Any,
) -> MarketLifecycleChanged:
    return MarketLifecycleChanged(
        event_id=_next_id(),
        ts=ts,
        source=Component.DISCOVERY,
        payload=LifecyclePayload(
            market_id=market_id,
            condition_id=f"0xc-{market_id}",
            from_state=None if from_state is None else LifecycleState(from_state),
            to_state=LifecycleState(to_state),
            **extra,
        ),
    )
