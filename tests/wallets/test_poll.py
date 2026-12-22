"""L1: live trade poller (plan docs/plans/phase3-signals.md, step L1).

The recorded ``v2_trades_user_p1.json`` is served through ``httpx.MockTransport`` (no
sockets). Cursor follow-ups get a synthetic empty page; the late fill is synthetic.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from polymake.events.primitives import Component
from polymake.events.signal import group_fills
from polymake.events.wallet import WalletTrade
from polymake.wallets.data_api import HttpDataApiClient
from polymake.wallets.parse import parse_trade
from polymake.wallets.poll import TradePoller

from ..conftest import FixedClock

_FIX = Path(__file__).resolve().parent.parent / "fixtures" / "data_api"
W = "0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e"
BROKEN = "0x" + "2" * 40
Row = dict[str, Any]

_P1: list[Row] = json.loads((_FIX / "v2_trades_user_p1.json").read_text())["data"]
_MAX_AT = max(r["timestamp"] for r in _P1)
_EMPTY = json.dumps({"data": [], "pagination": {"has_more": False, "next_cursor": None}})
START = datetime(2026, 12, 15, tzinfo=UTC)
NOW = datetime.fromtimestamp(_MAX_AT, UTC) + timedelta(seconds=170)


def _page(rows: list[Row]) -> str:
    return json.dumps({"data": rows, "pagination": {"has_more": True, "next_cursor": "c1"}})


class _Api:
    """Serves ``rows[user]`` at or after ``start`` (then an empty page); ``BROKEN`` gets 404."""

    def __init__(self) -> None:
        self.rows: dict[str, list[Row]] = {W: _P1}
        self.calls: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(parse_qsl(urlsplit(str(request.url)).query))
        assert request.url.path == "/v2/trades"
        if params["user"] == BROKEN:
            return httpx.Response(404, text='{"error": "nope"}')
        if "cursor" in params:
            return httpx.Response(200, text=_EMPTY)
        self.calls.append(params)
        rows = [r for r in self.rows[params["user"]] if r["timestamp"] >= int(params["start"])]
        return httpx.Response(200, text=_page(rows))


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
async def api() -> AsyncIterator[tuple[_Api, TradePoller]]:
    fake = _Api()
    clock = FixedClock(NOW)
    client = HttpDataApiClient(transport=httpx.MockTransport(fake), sleep=_no_sleep, clock=clock)
    yield fake, TradePoller(client, clock=clock, start=START)
    await client.aclose()


def _trade(row: Row) -> WalletTrade:
    return parse_trade(json.loads(json.dumps(row), parse_float=Decimal))


async def test_first_poll_returns_its_orders_from_the_given_start(
    api: tuple[_Api, TradePoller],
) -> None:
    fake, poller = api
    events = await poller.poll_once([W])
    assert [e.payload.fills for e in events] == group_fills(_trade(r) for r in _P1)
    assert all(e.payload.wallet == W and e.source == Component.WALLETS for e in events)
    assert all(e.ts == e.payload.seen_at == NOW for e in events)
    assert fake.calls == [
        {"user": W, "taker_only": "false", "start": str(int(START.timestamp())), "limit": "100"}
    ]


async def test_repeat_poll_returns_nothing_and_starts_600s_before_max_ts(
    api: tuple[_Api, TradePoller],
) -> None:
    fake, poller = api
    await poller.poll_once([W])
    assert await poller.poll_once([W]) == []
    assert fake.calls[-1]["start"] == str(_MAX_AT - 600)


async def test_late_fill_of_an_emitted_order_becomes_a_new_order(
    api: tuple[_Api, TradePoller],
) -> None:
    fake, poller = api
    await poller.poll_once([W])
    late = {**_P1[0], "size": 12.5, "timestamp": _MAX_AT + 5}
    fake.rows[W] = [late, *_P1]
    events = await poller.poll_once([W])
    assert [e.payload.fills for e in events] == [(_trade(late),)]
    assert fake.calls[-1]["start"] == str(_MAX_AT - 600)
    await poller.poll_once([W])
    assert fake.calls[-1]["start"] == str(_MAX_AT + 5 - 600)


async def test_one_wallets_error_does_not_stop_the_others(
    api: tuple[_Api, TradePoller],
) -> None:
    _, poller = api
    events = await poller.poll_once([BROKEN, W])
    assert len(events) == len(group_fills(_trade(r) for r in _P1))
    assert {e.payload.wallet for e in events} == {W}
    assert poller.failed == 1
    assert poller.polled == {W}


async def test_poll_that_hits_the_page_cap_is_counted_truncated() -> None:
    def always_more(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_page(_P1[:1]))

    clock = FixedClock(NOW)
    client = HttpDataApiClient(
        transport=httpx.MockTransport(always_more), sleep=_no_sleep, clock=clock
    )
    poller = TradePoller(client, clock=clock, start=START)
    await poller.poll_once([W])
    assert poller.truncated == 1
    await client.aclose()


async def test_same_fills_give_the_same_event_ids_whenever_they_are_polled(
    api: tuple[_Api, TradePoller],
) -> None:
    fake, poller = api
    first = await poller.poll_once([W])
    later = FixedClock(NOW + timedelta(hours=1))
    client = HttpDataApiClient(transport=httpx.MockTransport(fake), sleep=_no_sleep, clock=later)
    second = await TradePoller(client, clock=later, start=START).poll_once([W])
    await client.aclose()
    assert [e.event_id for e in second] == [e.event_id for e in first]
    assert len({e.event_id for e in first}) == len(first)
    assert {e.payload.seen_at for e in second} == {NOW + timedelta(hours=1)}
