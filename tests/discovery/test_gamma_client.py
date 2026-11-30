"""D0: Gamma source interface (plan docs/plans/phase1-discovery.md section 2.3)."""

from __future__ import annotations

import dataclasses
import importlib
import json
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.gamma_client import (
    GammaError,
    GammaResponse,
    GammaSource,
    HttpGammaClient,
)


def test_response_fields_and_frozen() -> None:
    r = GammaResponse(url="https://gamma-api.polymarket.com/sports", status=200, text="[]")
    assert (r.url, r.status, r.text) == (
        "https://gamma-api.polymarket.com/sports",
        200,
        "[]",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.status = 500  # type: ignore[misc]


def test_gamma_error_is_runtime_error() -> None:
    assert issubclass(GammaError, RuntimeError)
    with pytest.raises(RuntimeError):
        raise GammaError("boom")


class _FakeSource:
    async def get_sports(self) -> GammaResponse:
        return GammaResponse(url="u", status=200, text="[]")

    async def list_events(
        self, *, tag_id: int, after_cursor: str | None, end_date_max: datetime | None
    ) -> GammaResponse:
        return GammaResponse(url="u", status=200, text="[]")

    async def get_markets(self, *, market_ids: Sequence[str]) -> GammaResponse:
        return GammaResponse(url="u", status=200, text="[]")


def test_fake_satisfies_protocol() -> None:
    # Checked by pyright: assignment fails type-checking if the Protocol shape differs.
    source: GammaSource = _FakeSource()
    assert source is not None


# ---------------------------------------------------------------------------
# S11: HttpGammaClient (plan docs/plans/phase1-discovery.md, step S11).
# All tests use httpx.MockTransport (no sockets) and an injected fake sleep.
# ---------------------------------------------------------------------------

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "gamma"
_BASE = "https://gamma-api.polymarket.com"

Handler = Callable[[httpx.Request], httpx.Response]


class _Recorder:
    """Collects requests seen by the mock transport and sleeps asked of the client."""

    def __init__(self, handler: Handler) -> None:
        self._handler = handler
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


_OPEN: list[HttpGammaClient] = []


@pytest.fixture(autouse=True)
async def _close_clients() -> AsyncIterator[None]:
    """Close every client built by ``_make`` at test teardown."""
    yield
    while _OPEN:
        await _OPEN.pop().aclose()


def _make(rec: _Recorder, cfg: DiscoveryConfig | None = None) -> HttpGammaClient:
    client = HttpGammaClient(
        cfg or DiscoveryConfig(),
        transport=httpx.MockTransport(rec),
        sleep=rec.sleep,
    )
    _OPEN.append(client)
    return client


def test_http_client_satisfies_protocol() -> None:
    rec = _Recorder(_ok())
    source: GammaSource = _make(rec)  # pyright checks the Protocol shape here
    assert source is not None


def _ok(text: str = "[]") -> Handler:
    return lambda request: httpx.Response(200, text=text)


def _sequence(*items: httpx.Response | Exception) -> Handler:
    """Answer successive requests from ``items``; raise the entries that are exceptions."""
    remaining = list(items)

    def handler(request: httpx.Request) -> httpx.Response:
        item = remaining.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return handler


def _query(request: httpx.Request) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(str(request.url)).query, keep_blank_values=True)


_END = datetime(2026, 12, 7, 20, 0, tzinfo=UTC)
_NFL_CURSOR: str = json.loads((_FIXTURES / "events_nfl_p1.json").read_text())["next_cursor"]


# --- criterion 1: get_sports -------------------------------------------------


async def test_get_sports_returns_verbatim_body_status_and_full_url() -> None:
    body = (_FIXTURES / "sports.json").read_text()
    rec = _Recorder(_ok(body))
    resp = await _make(rec).get_sports()
    assert len(rec.requests) == 1
    req = rec.requests[0]
    assert req.method == "GET"
    assert req.url.path == "/sports"
    assert resp == GammaResponse(url=f"{_BASE}/sports", status=200, text=body)


async def test_base_url_comes_from_config() -> None:
    rec = _Recorder(_ok())
    resp = await _make(rec, DiscoveryConfig(base_url="https://gamma.example.test")).get_sports()
    assert rec.requests[0].url.host == "gamma.example.test"
    assert resp.url == "https://gamma.example.test/sports"


# --- criterion 2: list_events query ------------------------------------------


async def test_list_events_default_query_is_exact() -> None:
    rec = _Recorder(_ok('{"events":[]}'))
    resp = await _make(rec).list_events(tag_id=450, after_cursor=None, end_date_max=_END)
    assert len(rec.requests) == 1
    req = rec.requests[0]
    assert req.method == "GET"
    assert req.url.path == "/events/keyset"
    assert sorted(_query(req)) == sorted(
        [
            ("tag_id", "450"),
            ("closed", "false"),
            ("limit", "50"),
            ("version", "v1"),
            ("version", "v2"),
            ("end_date_max", "2026-12-07T20:00:00Z"),
        ]
    )
    names = [k for k, _ in _query(req)]
    assert "offset" not in names
    assert "after_cursor" not in names
    assert resp.url == str(req.url)
    assert resp.status == 200
    assert resp.text == '{"events":[]}'


async def test_list_events_sends_cursor_unchanged() -> None:
    rec = _Recorder(_ok('{"events":[]}'))
    await _make(rec).list_events(tag_id=450, after_cursor=_NFL_CURSOR, end_date_max=_END)
    query = _query(rec.requests[0])
    assert ("after_cursor", _NFL_CURSOR) in query
    assert [k for k, _ in query].count("after_cursor") == 1
    assert "offset" not in [k for k, _ in query]


async def test_list_events_cursor_with_reserved_characters_round_trips() -> None:
    cursor = "a+b/c=d&e f"
    rec = _Recorder(_ok('{"events":[]}'))
    await _make(rec).list_events(tag_id=1, after_cursor=cursor, end_date_max=None)
    assert ("after_cursor", cursor) in _query(rec.requests[0])


async def test_list_events_omits_end_date_max_when_none() -> None:
    rec = _Recorder(_ok('{"events":[]}'))
    await _make(rec).list_events(tag_id=450, after_cursor=None, end_date_max=None)
    assert "end_date_max" not in [k for k, _ in _query(rec.requests[0])]


async def test_list_events_end_date_max_is_converted_to_utc_z() -> None:
    plus2 = timezone(timedelta(hours=2))
    rec = _Recorder(_ok('{"events":[]}'))
    await _make(rec).list_events(
        tag_id=450, after_cursor=None, end_date_max=datetime(2026, 12, 7, 22, 0, tzinfo=plus2)
    )
    assert ("end_date_max", "2026-12-07T20:00:00Z") in _query(rec.requests[0])


async def test_list_events_follows_config_limit_and_versions() -> None:
    cfg = DiscoveryConfig(page_limit=20, versions=("v2",))
    rec = _Recorder(_ok('{"events":[]}'))
    await _make(rec, cfg).list_events(tag_id=745, after_cursor=None, end_date_max=None)
    assert sorted(_query(rec.requests[0])) == sorted(
        [("tag_id", "745"), ("closed", "false"), ("limit", "20"), ("version", "v2")]
    )


# --- criterion 3: get_markets ------------------------------------------------
# The batching and ValueError rule does not depend on F-ID; the request shape does.


def _ids(n: int) -> list[str]:
    return [str(1000000 + i) for i in range(n)]


async def test_get_markets_zero_ids_raises_before_any_request() -> None:
    rec = _Recorder(_ok())
    with pytest.raises(ValueError):
        await _make(rec).get_markets(market_ids=[])
    assert rec.requests == []


async def test_get_markets_101_ids_raises_before_any_request() -> None:
    rec = _Recorder(_ok())
    with pytest.raises(ValueError):
        await _make(rec).get_markets(market_ids=_ids(101))
    assert rec.requests == []


@pytest.mark.parametrize("n", [1, 100])
async def test_get_markets_boundary_sizes_make_exactly_one_request(n: int) -> None:
    rec = _Recorder(_ok())
    await _make(rec).get_markets(market_ids=_ids(n))
    assert len(rec.requests) == 1


# The real F-ID question (does Gamma accept a repeated `id=` on `/markets/keyset`, and what does
# the response look like) is settled by spike run 2, not by this unit test.
async def test_get_markets_100_ids_one_request_with_all_ids_and_closed_any() -> None:
    ids = _ids(100)
    rec = _Recorder(_ok())
    resp = await _make(rec).get_markets(market_ids=ids)
    assert len(rec.requests) == 1
    req = rec.requests[0]
    query = _query(req)
    assert ("closed", "any") in query
    # F-ID: provisional until spike run 2
    assert req.url.path == "/markets/keyset"
    assert [v for k, v in query if k == "id"] == ids
    # limit must cover every id, or Gamma would cut 100 ids to the default page size.
    assert [v for k, v in query if k == "limit"] == ["100"]
    assert resp.url == str(req.url)


async def test_get_markets_limit_equals_number_of_ids() -> None:
    rec = _Recorder(_ok())
    await _make(rec).get_markets(market_ids=_ids(3))
    assert [v for k, v in _query(rec.requests[0]) if k == "limit"] == ["3"]


def test_f_id_tripwire_readme_still_says_unsettled() -> None:
    rows = [
        line
        for line in (_FIXTURES / "README.md").read_text().splitlines()
        if line.lstrip("| ").startswith("F-ID")
    ]
    assert rows, "F-ID row not found in tests/fixtures/gamma/README.md"
    assert "UNSETTLED" in rows[0], (
        "F-ID settled: update HttpGammaClient.get_markets path/params and the pinned test, "
        "then delete this tripwire"
    )


async def test_naive_end_date_max_raises_value_error_before_any_request() -> None:
    rec = _Recorder(_ok())
    with pytest.raises(ValueError):
        await _make(rec).list_events(
            tag_id=450,
            after_cursor=None,
            end_date_max=datetime(2026, 12, 7, 20, 0),  # noqa: DTZ001
        )
    assert rec.requests == []


# --- criteria 4 and 5: retries -----------------------------------------------


@pytest.mark.parametrize("status", [503, 429, 500, 502])
async def test_retryable_status_then_200_returns_body_after_one_half_second_sleep(
    status: int,
) -> None:
    rec = _Recorder(_sequence(httpx.Response(status, text="busy"), httpx.Response(200, text="ok")))
    resp = await _make(rec).get_sports()
    assert (resp.status, resp.text) == (200, "ok")
    assert len(rec.requests) == 2
    assert rec.sleeps == [0.5]


async def test_two_failures_then_success_sleeps_half_then_one() -> None:
    rec = _Recorder(
        _sequence(
            httpx.Response(503, text="a"),
            httpx.Response(503, text="b"),
            httpx.Response(200, text="ok"),
        )
    )
    resp = await _make(rec).get_sports()
    assert resp.text == "ok"
    assert len(rec.requests) == 3
    assert rec.sleeps == [0.5, 1.0]


async def test_three_503s_raise_gamma_error_with_two_sleeps() -> None:
    rec = _Recorder(_sequence(*[httpx.Response(503, text="down") for _ in range(3)]))
    with pytest.raises(GammaError):
        await _make(rec).get_sports()
    assert len(rec.requests) == 3
    assert rec.sleeps == [0.5, 1.0]


async def test_three_429s_raise_gamma_error() -> None:
    rec = _Recorder(_sequence(*[httpx.Response(429, text="slow down") for _ in range(3)]))
    with pytest.raises(GammaError):
        await _make(rec).get_sports()
    assert len(rec.requests) == 3
    assert rec.sleeps == [0.5, 1.0]


async def test_retries_apply_to_list_events_too() -> None:
    rec = _Recorder(_sequence(httpx.Response(502, text="x"), httpx.Response(200, text="{}")))
    resp = await _make(rec).list_events(tag_id=450, after_cursor=None, end_date_max=_END)
    assert resp.text == "{}"
    assert rec.sleeps == [0.5]
    assert str(rec.requests[0].url) == str(rec.requests[1].url)


# --- criterion 6: other 4xx --------------------------------------------------


async def test_422_raises_gamma_error_after_one_request_with_status_and_truncated_body() -> None:
    body = "x" * 2000 + "TAIL"
    rec = _Recorder(_sequence(httpx.Response(422, text=body)))
    with pytest.raises(GammaError) as info:
        await _make(rec).get_sports()
    assert len(rec.requests) == 1
    assert rec.sleeps == []
    message = str(info.value)
    assert "422" in message
    assert "TAIL" not in message
    assert "x" * 501 not in message
    assert "x" * 100 in message  # the body is included, only truncated


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_other_4xx_fail_immediately_without_sleep(status: int) -> None:
    rec = _Recorder(_sequence(httpx.Response(status, text="nope")))
    with pytest.raises(GammaError, match=str(status)):
        await _make(rec).get_sports()
    assert len(rec.requests) == 1
    assert rec.sleeps == []


@pytest.mark.parametrize("status", [301, 302])
async def test_redirect_raises_gamma_error_without_retry_or_sleep(status: int) -> None:
    rec = _Recorder(
        _sequence(httpx.Response(status, headers={"location": "https://elsewhere.test/"}))
    )
    with pytest.raises(GammaError, match=str(status)):
        await _make(rec).get_sports()
    assert len(rec.requests) == 1
    assert rec.sleeps == []


# --- criterion 7: transport errors -------------------------------------------


async def test_connect_error_is_retried_like_a_5xx() -> None:
    rec = _Recorder(
        _sequence(httpx.ConnectError("refused"), httpx.Response(200, text="ok")),
    )
    resp = await _make(rec).get_sports()
    assert resp.text == "ok"
    assert rec.sleeps == [0.5]
    assert len(rec.requests) == 2


async def test_persistent_connect_error_raises_gamma_error_after_three_tries() -> None:
    rec = _Recorder(_sequence(*[httpx.ConnectError("refused") for _ in range(3)]))
    with pytest.raises(GammaError):
        await _make(rec).get_sports()
    assert len(rec.requests) == 3
    assert rec.sleeps == [0.5, 1.0]


async def test_decoding_error_is_retried_then_raised_as_gamma_error() -> None:
    rec = _Recorder(_sequence(*[httpx.DecodingError("bad gzip") for _ in range(3)]))
    with pytest.raises(GammaError):
        await _make(rec).get_sports()
    assert len(rec.requests) == 3
    assert rec.sleeps == [0.5, 1.0]


async def test_read_timeout_is_retried() -> None:
    rec = _Recorder(_sequence(httpx.ReadTimeout("slow"), httpx.Response(200, text="ok")))
    resp = await _make(rec).get_sports()
    assert resp.text == "ok"
    assert rec.sleeps == [0.5]


# --- criterion 8: headers ----------------------------------------------------


async def test_every_request_has_polymake_user_agent_and_no_credentials() -> None:
    rec = _Recorder(_sequence(httpx.Response(503, text="x"), *[httpx.Response(200, text="[]")] * 3))
    client = _make(rec)
    await client.get_sports()  # includes a retried request
    await client.list_events(tag_id=450, after_cursor=None, end_date_max=_END)
    await client.get_markets(market_ids=_ids(2))
    assert len(rec.requests) == 4
    for req in rec.requests:
        assert req.headers["user-agent"].startswith("polymake/")
        assert "authorization" not in req.headers
        assert "cookie" not in req.headers


# --- criterion 9: timeout ----------------------------------------------------


async def test_request_timeout_from_config_is_applied() -> None:
    rec = _Recorder(_ok())
    await _make(rec, DiscoveryConfig(request_timeout=3.5)).get_sports()
    timeout = rec.requests[0].extensions["timeout"]
    assert timeout == {"connect": 3.5, "read": 3.5, "write": 3.5, "pool": 3.5}


# --- criterion 10: live smoke test (excluded by default, hard rule 3) --------


@pytest.mark.live
async def test_live_sports_fetch_parses() -> None:
    async with HttpGammaClient(DiscoveryConfig()) as client:
        resp = await client.get_sports()
    assert resp.status == 200
    # parse_sports is S4 (gamma_parse), not merged in this worktree: imported lazily.
    parse_sports = importlib.import_module("polymake.discovery.gamma_parse").parse_sports
    assert parse_sports(resp.text)
