"""Data API source: the only network seam in ``wallets/``.

Plan: docs/plans/phase2-wallets.md section 2.3 and step S5. API facts:
docs/polymarket/data-api-wallets.md (DA§2 paging, DA§5 pacing).

The public Data API needs no credentials: this client sends none and reads no
environment (``trust_env=False``). Sources return response text only; row parsing
lives in ``wallets/parse.py``.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from types import TracebackType
from typing import Protocol, Self, cast

import httpx

from polymake.contracts import Clock

__all__ = [
    "BASE_URL",
    "DataApiError",
    "DataApiResponse",
    "DataApiSource",
    "HttpDataApiClient",
    "iter_pages",
    "next_cursor_of",
]

BASE_URL = "https://data-api.polymarket.com"
_TIMEOUT_S = 30.0
_MIN_INTERVAL = timedelta(milliseconds=100)
"""No-burst pacing: one request per 100 ms, so at most 10 req/s (DA§5)."""
_MAX_IN_FLIGHT = 4
_BACKOFF_S: tuple[float, ...] = (1.0, 2.0, 4.0)
"""Waits between tries; ``len + 1`` tries in total."""
_MAX_RETRY_AFTER_S = 60.0
"""A larger ``Retry-After`` raises instead of sleeping."""
_BODY_LIMIT = 500
_RESTART_MARKER = "restart pagination"


@dataclass(frozen=True)
class DataApiResponse:
    url: str
    """Full request URL with query string."""
    status: int
    text: str
    """Verbatim response body."""


class DataApiError(RuntimeError):
    """HTTP or transport failure (after retries where retryable)."""

    def __init__(self, message: str, *, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class DataApiSource(Protocol):
    """Read-only GET access to the public Data API."""

    async def get(self, path: str, params: Mapping[str, str]) -> DataApiResponse: ...


def _user_agent() -> str:
    try:
        ver = _dist_version("polymake")
    except PackageNotFoundError:
        ver = "0"
    return f"polymake/{ver}"


def _retry_after(response: httpx.Response) -> float | None:
    """Seconds from a numeric ``Retry-After``; ``None`` if absent or not a number."""
    raw = response.headers.get("retry-after")
    try:
        value = float(raw) if raw is not None else math.nan
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


class HttpDataApiClient:
    """``DataApiSource`` over ``httpx``: paced, bounded in flight, retrying.

    Use it as an async context manager or call ``aclose()``.
    """

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Clock,
    ) -> None:
        self._sleep = sleep
        self._clock = clock
        self._slots = asyncio.Semaphore(_MAX_IN_FLIGHT)
        self._pace_lock = asyncio.Lock()
        self._next_at: datetime | None = None
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            headers={"User-Agent": _user_agent(), "Accept": "application/json"},
            timeout=httpx.Timeout(_TIMEOUT_S),
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def get(self, path: str, params: Mapping[str, str]) -> DataApiResponse:
        if "offset" in params:
            raise ValueError("the Data API rejects offset; page with cursor (DA§2)")
        request = self._client.build_request("GET", path, params=tuple(params.items()))
        url = str(request.url)
        tries = len(_BACKOFF_S) + 1
        last_error, last_status, last_body = "", None, ""
        last_exc: httpx.RequestError | None = None
        for attempt in range(tries):
            wait_floor: float | None = None
            async with self._slots:
                await self._pace()
                try:
                    response = await self._client.send(request)
                except httpx.RequestError as exc:
                    response = None
                    last_error = f"Data API GET {url} failed: {type(exc).__name__}: {exc}"
                    last_status, last_body, last_exc = None, "", exc
            if response is not None:
                status, text = response.status_code, response.text
                message = f"Data API GET {url} returned HTTP {status}: {text[:_BODY_LIMIT]}"
                if status < 300:
                    return DataApiResponse(url=url, status=status, text=text)
                if status != 429 and status < 500:
                    raise DataApiError(message, status=status, body=text)
                last_error, last_status, last_body, last_exc = message, status, text, None
                wait_floor = _retry_after(response)
                if wait_floor is not None and wait_floor > _MAX_RETRY_AFTER_S:
                    raise DataApiError(
                        f"{message} (Retry-After {wait_floor:g}s exceeds {_MAX_RETRY_AFTER_S:g}s)",
                        status=status,
                        body=text,
                    )
            if attempt < len(_BACKOFF_S):
                await self._sleep(max(_BACKOFF_S[attempt], wait_floor or 0.0))
        raise DataApiError(
            f"{last_error} (gave up after {tries} tries)", status=last_status, body=last_body
        ) from last_exc

    async def _pace(self) -> None:
        """Wait for the next send slot; slots are ``_MIN_INTERVAL`` apart (no burst).

        The wait is clamped to ``_MIN_INTERVAL`` so a backwards clock step cannot stall.
        """
        async with self._pace_lock:
            now = self._clock.now()
            if self._next_at is not None and now < self._next_at:
                wait = min(self._next_at - now, _MIN_INTERVAL)
                await self._sleep(wait.total_seconds())
                now += wait
            self._next_at = now + _MIN_INTERVAL


def next_cursor_of(text: str) -> str | None:
    """The cursor for the next page, or ``None`` on the last page.

    ``None`` when ``has_more`` is false or ``next_cursor`` is null, absent or ``""``.
    """
    try:
        body: object = json.loads(text)
    except ValueError as exc:
        raise DataApiError(f"Data API page is not JSON: {text[:_BODY_LIMIT]}") from exc
    pagination = cast(dict[str, object], body).get("pagination") if isinstance(body, dict) else None
    if not isinstance(pagination, dict):
        raise DataApiError(f"Data API page has no pagination: {text[:_BODY_LIMIT]}")
    page = cast(dict[str, object], pagination)
    cursor = page.get("next_cursor")
    if page.get("has_more") is False or not isinstance(cursor, str) or not cursor:
        return None
    return cursor


async def iter_pages(
    source: DataApiSource, path: str, params: Mapping[str, str], *, max_pages: int
) -> AsyncIterator[DataApiResponse]:
    """Yield up to ``max_pages`` pages, following ``pagination.next_cursor``.

    A 400 asking to restart pagination (DA§2) restarts once from the first page,
    so rows may repeat; the caller dedupes. ``max_pages`` counts every page yielded.
    """
    cursor: str | None = None
    restarted = False
    yielded = 0
    while yielded < max_pages:
        query = dict(params) if cursor is None else {**params, "cursor": cursor}
        try:
            response = await source.get(path, query)
        except DataApiError as exc:
            is_restart = exc.status == 400 and _RESTART_MARKER in exc.body.lower()
            if restarted or cursor is None or not is_restart:
                raise
            restarted, cursor = True, None
            continue
        yield response
        yielded += 1
        cursor = next_cursor_of(response.text)
        if cursor is None:
            return
