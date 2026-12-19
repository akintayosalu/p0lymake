"""S12 criterion 4: live smoke test of ``WebsocketsTransport`` against the real CLOB WS.

Excluded by default (``-m 'not live'``, hard rule 3). It needs no credentials; Gamma and the
market channel are public. Gamma is called with ``trust_env=False`` so no proxy or netrc
settings are picked up. S12 criterion 5 (a ``MarketDataService`` run, S13) is the second test.

Sources: docs/polymarket/clob-market-websocket.md (W-PING, W-FIRSTBOOK).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from polymake.events import FeedReason, FeedStatus, FeedStatusKind
from polymake.events.book import BandSnapshot
from polymake.marketdata.config import WS_URL, MarketDataConfig
from polymake.marketdata.frames import BookMsg, Malformed, Pong, parse_frame
from polymake.marketdata.protocol import opening_frames
from polymake.marketdata.transport import WebsocketsTransport, WsConnection

pytestmark = pytest.mark.live

GAMMA_URL = "https://gamma-api.polymarket.com/markets/keyset"
FIRST_BOOK_TIMEOUT_S = 35  # W-FIRSTBOOK (observed max 30.2 s)
PONG_TIMEOUT_S = 15  # W-PING
PING_EVERY_S = 10  # W-PING


def _token_ids(market: dict[str, Any]) -> list[str]:
    raw = market.get("clobTokenIds")
    if raw is None:
        return []
    ids: Any = json.loads(raw) if isinstance(raw, str) else raw
    return [str(t) for t in ids]


def _fetch_two_tokens() -> list[str]:
    params: dict[str, str | int] = {
        "closed": "false",
        "limit": 20,
        "sports_market_types": "moneyline",
    }
    with httpx.Client(trust_env=False, timeout=20) as client:
        resp = client.get(GAMMA_URL, params=params)
    resp.raise_for_status()
    body: Any = resp.json()
    markets: list[dict[str, Any]] = body["markets"]  # documented envelope only
    for market in markets:
        tokens = _token_ids(market)
        if len(tokens) == 2 and market.get("acceptingOrders") is True:
            return tokens
    pytest.skip("Gamma returned no open moneyline market with two tokens accepting orders")


async def _ping_forever(conn: WsConnection) -> None:
    while True:
        await asyncio.sleep(PING_EVERY_S)
        await conn.send("PING")


async def test_live_book_for_both_tokens_then_pong_and_no_malformed() -> None:
    tokens = _fetch_two_tokens()
    cfg = MarketDataConfig()
    conn = await WebsocketsTransport(cfg).connect(WS_URL)
    pinger: asyncio.Task[None] | None = None
    try:
        for frame in opening_frames(tokens, cfg):
            await conn.send(frame)

        seen_books: set[str] = set()
        malformed: list[Malformed] = []

        async def until_books() -> None:
            while seen_books != set(tokens):
                for msg in parse_frame(await conn.recv()):
                    if isinstance(msg, Malformed):
                        malformed.append(msg)
                    elif isinstance(msg, BookMsg):
                        seen_books.add(msg.asset_id)

        # Keep the connection alive while waiting for the first books (like the spike).
        pinger = asyncio.create_task(_ping_forever(conn))
        await asyncio.wait_for(until_books(), timeout=FIRST_BOOK_TIMEOUT_S)
        assert seen_books == set(tokens)
        pinger.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pinger
        pinger = None

        await conn.send("PING")
        got_pong = False

        async def until_pong() -> None:
            nonlocal got_pong
            while not got_pong:
                for msg in parse_frame(await conn.recv()):
                    if isinstance(msg, Malformed):
                        malformed.append(msg)
                    elif isinstance(msg, Pong):
                        got_pong = True

        await asyncio.wait_for(until_pong(), timeout=PONG_TIMEOUT_S)
        assert got_pong
        assert malformed == []
    finally:
        if pinger is not None:
            pinger.cancel()
        await conn.close()


class _UtcClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


async def test_live_service_runs_20s_on_two_tokens() -> None:
    from polymake.marketdata.service import MarketDataService
    from polymake.marketdata.universe import rehydrate_universe

    from ._universe_helpers import discovered, info, lifecycle
    from .fake_bus import FakeBus

    a, b = _fetch_two_tokens()
    market = info("live", tokens=(a, b))
    universe = rehydrate_universe(
        [
            discovered(market),
            lifecycle("live", from_state=None, to_state="discovered"),
            lifecycle("live", from_state="discovered", to_state="watching"),
        ]
    )
    cfg = MarketDataConfig()
    bus = FakeBus()
    svc = MarketDataService(
        bus.as_bus(), _UtcClock(), cfg, WebsocketsTransport(cfg), universe=universe
    )
    await svc.start()
    try:
        await asyncio.sleep(20)
    finally:
        await svc.stop()
    kinds = [e.payload.kind for e in bus.published if isinstance(e, FeedStatus)]
    assert kinds[0] is FeedStatusKind.STARTED
    assert FeedStatusKind.CONNECTED in kinds
    assert kinds[-2:] == [FeedStatusKind.DISCONNECTED, FeedStatusKind.STOPPED]
    last = [e.payload for e in bus.published if isinstance(e, FeedStatus)][-2]
    assert last.reason is FeedReason.SHUTDOWN
    snaps = [e.payload for e in bus.published if isinstance(e, BandSnapshot)]
    assert {s.token_id for s in snaps} == {a, b}
    assert [s.local_seq for s in snaps if s.local_seq == 1] == [1, 1]
    assert svc.stats.events_by_type.get("book.band_snapshot", 0) > 0
