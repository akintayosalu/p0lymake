"""S5: Data API HTTP client (plan docs/plans/phase2-wallets.md, step S5).

All tests use httpx.MockTransport (no sockets), an injected clock and a fake sleep.
Terminal pages and error bodies are synthetic (built here), as the plan requires.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from polymake.wallets.data_api import (
    DataApiError,
    HttpDataApiClient,
    iter_pages,
)

from ..conftest import T0

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "data_api"
_PATH = "/v2/positions"
_PARAMS = {
    "user": "0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e",
    "status": "CLOSED",
    "sort_by": "TIMESTAMP",
    "sort_direction": "DESC",
    "limit": "5",
}

Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


class _World:
    """Fake clock plus fake sleep. Sleeping advances the clock and records the wait."""

    def __init__(self, *, tick: float = 0.0) -> None:
        self.elapsed = 0.0
        self.tick = tick
        self.sleeps: list[float] = []
        self.requests: list[httpx.Request] = []

    def now(self) -> datetime:
        # ``tick`` > 0 makes each reading jump ahead so pacing never has to wait.
        self.elapsed += self.tick
        return T0 + timedelta(seconds=self.elapsed)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.elapsed += seconds
        await asyncio.sleep(0)


_OPEN: list[HttpDataApiClient] = []


@pytest.fixture(autouse=True)
async def _close_clients() -> AsyncIterator[None]:
    yield
    while _OPEN:
        await _OPEN.pop().aclose()


def _make(world: _World, handler: Handler) -> HttpDataApiClient:
    async def recording(request: httpx.Request) -> httpx.Response:
        world.requests.append(request)
        result = handler(request)
        if isinstance(result, httpx.Response):
            return result
        return await result

    client = HttpDataApiClient(
        transport=httpx.MockTransport(recording), sleep=world.sleep, clock=world
    )
    _OPEN.append(client)
    return client


def _sequence(*items: httpx.Response) -> Handler:
    remaining = list(items)
    return lambda request: remaining.pop(0)


def _query(request: httpx.Request) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(str(request.url)).query, keep_blank_values=True)


def _fixture(name: str) -> str:
    return (_FIXTURES / name).read_text()


def _cursor(name: str) -> str:
    cursor = json.loads(_fixture(name))["pagination"]["next_cursor"]
    assert isinstance(cursor, str)
    return cursor


def _synthetic_terminal() -> str:
    """SYNTHETIC: p2's envelope with no rows, has_more false and a null cursor."""
    body = json.loads(_fixture("v2_positions_closed_p2.json"))
    body["data"] = []
    body["pagination"]["has_more"] = False
    body["pagination"]["next_cursor"] = None
    return json.dumps(body)


# --- criterion 1 ---------------------------------------------------------------
async def test_request_carries_exactly_the_given_params() -> None:
    world = _World(tick=100)
    client = _make(world, lambda r: httpx.Response(200, text="{}"))
    response = await client.get(_PATH, _PARAMS)
    assert response.status == 200
    (request,) = world.requests
    assert request.url.host == "data-api.polymarket.com"
    assert request.url.path == _PATH
    assert dict(_query(request)) == _PARAMS
    assert "offset" not in dict(_query(request))
    assert "authorization" not in request.headers
    assert "cookie" not in request.headers
    assert request.headers["user-agent"].startswith("polymake/")


# --- criteria 2-4: retries ----------------------------------------------------
async def test_429_retry_after_is_honoured() -> None:
    world = _World(tick=100)
    client = _make(
        world,
        _sequence(
            httpx.Response(429, headers={"Retry-After": "3"}, text="slow down"),
            httpx.Response(200, text='{"ok": true}'),
        ),
    )
    response = await client.get(_PATH, _PARAMS)
    assert response.text == '{"ok": true}'
    assert world.sleeps == [3]


async def test_four_503s_raise_after_backoff_1_2_4() -> None:
    world = _World(tick=100)
    client = _make(world, lambda r: httpx.Response(503, text="unavailable"))
    with pytest.raises(DataApiError):
        await client.get(_PATH, _PARAMS)
    assert len(world.requests) == 4
    assert world.sleeps == [1, 2, 4]


async def test_422_raises_after_one_request() -> None:
    world = _World(tick=100)
    client = _make(world, lambda r: httpx.Response(422, text="bad param " + "x" * 800))
    with pytest.raises(DataApiError) as info:
        await client.get(_PATH, _PARAMS)
    assert len(world.requests) == 1
    assert world.sleeps == []
    assert "422" in str(info.value)
    assert "x" * 501 not in str(info.value)


# --- criterion 5: pacing ------------------------------------------------------
async def test_25_gets_take_at_least_2_4s() -> None:
    world = _World()
    client = _make(world, lambda r: httpx.Response(200, text="{}"))
    await asyncio.gather(*(client.get(_PATH, {"n": str(i)}) for i in range(25)))
    assert len(world.requests) == 25
    assert world.elapsed >= 2.4


async def test_at_most_4_requests_in_flight() -> None:
    world = _World(tick=100)  # pacing never waits, so only the in-flight cap limits
    release = asyncio.Event()
    in_flight = 0
    peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await release.wait()
        in_flight -= 1
        return httpx.Response(200, text="{}")

    client = _make(world, handler)
    task = asyncio.ensure_future(
        asyncio.gather(*(client.get(_PATH, {"n": str(i)}) for i in range(25)))
    )
    for _ in range(200):
        await asyncio.sleep(0)
    assert in_flight == 4
    release.set()
    results = await task
    assert len(results) == 25
    assert peak == 4


# --- retry edge cases and lifecycle ---------------------------------------------
async def test_retry_after_over_60s_raises_without_waiting() -> None:
    world = _World(tick=100)
    client = _make(world, lambda r: httpx.Response(429, headers={"Retry-After": "61"}, text="x"))
    with pytest.raises(DataApiError):
        await client.get(_PATH, _PARAMS)
    assert world.sleeps == []


async def test_final_error_carries_last_status() -> None:
    world = _World(tick=100)
    client = _make(world, lambda r: httpx.Response(503, text="unavailable"))
    with pytest.raises(DataApiError) as info:
        await client.get(_PATH, _PARAMS)
    assert info.value.status == 503


async def test_usable_as_async_context_manager() -> None:
    world = _World(tick=100)
    async with HttpDataApiClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text="{}")),
        sleep=world.sleep,
        clock=world,
    ) as client:
        response = await client.get(_PATH, _PARAMS)
    assert response.status == 200


# --- criterion 6: cursor paging -----------------------------------------------
def _paging_handler() -> Handler:
    return _sequence(
        httpx.Response(200, text=_fixture("v2_positions_closed_p1.json")),
        httpx.Response(200, text=_fixture("v2_positions_closed_p2.json")),
        httpx.Response(200, text=_synthetic_terminal()),
    )


async def test_iter_pages_follows_cursor_and_stops_at_max_pages() -> None:
    world = _World(tick=100)
    client = _make(world, _paging_handler())
    pages = [p async for p in iter_pages(client, _PATH, _PARAMS, max_pages=10)]
    assert len(pages) == 3
    queries = [dict(_query(r)) for r in world.requests]
    assert "cursor" not in queries[0]
    assert queries[1].pop("cursor") == _cursor("v2_positions_closed_p1.json")
    assert queries[2].pop("cursor") == _cursor("v2_positions_closed_p2.json")
    assert queries[0] == queries[1] == queries[2] == _PARAMS

    world2 = _World(tick=100)
    client2 = _make(world2, _paging_handler())
    capped = [p async for p in iter_pages(client2, _PATH, _PARAMS, max_pages=2)]
    assert len(capped) == 2
    assert len(world2.requests) == 2


# --- criterion 7: restart pagination ------------------------------------------
_RESTART = "cursor expired: restart pagination from the first page"


async def test_restart_pagination_400_restarts_once_without_cursor() -> None:
    world = _World(tick=100)
    client = _make(
        world,
        _sequence(
            httpx.Response(200, text=_fixture("v2_positions_closed_p1.json")),
            httpx.Response(400, text=_RESTART),
            httpx.Response(200, text=_synthetic_terminal()),
        ),
    )
    pages = [p async for p in iter_pages(client, _PATH, _PARAMS, max_pages=10)]
    assert len(pages) == 2
    cursors = [dict(_query(r)).get("cursor") for r in world.requests]
    assert cursors == [None, _cursor("v2_positions_closed_p1.json"), None]


async def test_second_restart_pagination_400_raises() -> None:
    world = _World(tick=100)
    client = _make(
        world,
        _sequence(
            httpx.Response(200, text=_fixture("v2_positions_closed_p1.json")),
            httpx.Response(400, text=_RESTART),
            httpx.Response(200, text=_fixture("v2_positions_closed_p1.json")),
            httpx.Response(400, text=_RESTART),
        ),
    )
    with pytest.raises(DataApiError):
        _ = [p async for p in iter_pages(client, _PATH, _PARAMS, max_pages=10)]
