"""Gamma source interface.

Plan: docs/plans/phase1-discovery.md section 2.3.

This module holds the interface and ``HttpGammaClient`` (step S11), the
``httpx`` implementation. It is the only module in ``discovery/`` that imports
``httpx``. Sources return response text only; all parsing lives in pure
functions (S4, S5).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from types import TracebackType
from typing import Protocol, Self

import httpx

from polymake.discovery.config import DiscoveryConfig

__all__ = ["MAX_MARKET_IDS", "GammaError", "GammaResponse", "GammaSource", "HttpGammaClient"]


@dataclass(frozen=True)
class GammaResponse:
    url: str
    """Full request URL with query string."""
    status: int
    text: str
    """Verbatim response body."""


class GammaError(RuntimeError):
    """Transport or HTTP failure after retries."""


class GammaSource(Protocol):
    """Read-only access to the public Gamma API."""

    async def get_sports(self) -> GammaResponse: ...

    async def list_events(
        self, *, tag_id: int, after_cursor: str | None, end_date_max: datetime | None
    ) -> GammaResponse:
        """One listing page for a league tag; ``end_date_max`` is the Gamma filter."""
        ...

    async def get_markets(self, *, market_ids: Sequence[str]) -> GammaResponse:
        """Markets by id with ``closed`` unrestricted.

        Takes 1 to 100 ids; otherwise raises ``ValueError`` before any request.
        ``DiscoveryService`` batches larger sets.
        """
        ...


MAX_MARKET_IDS = 100
"""Upper bound on ids per ``get_markets`` request (section 2.3)."""

_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.0)
"""Sleeps between tries; ``len + 1`` tries in total (S11)."""

_BODY_LIMIT = 500
"""Most characters of a response body quoted in a ``GammaError`` message."""

_Params = list[tuple[str, str]]


def _user_agent() -> str:
    try:
        ver = _dist_version("polymake")
    except PackageNotFoundError:
        ver = "0"
    return f"polymake/{ver}"


def _utc_z(value: datetime) -> str:
    """Format an aware datetime as ``YYYY-MM-DDTHH:MM:SSZ`` in UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("end_date_max must be timezone-aware")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_retryable_status(status: int) -> bool:
    return status == 429 or 500 <= status <= 599


def _failure_message(method: str, url: str, status: int, text: str) -> str:
    return f"Gamma {method} {url} returned HTTP {status}: {text[:_BODY_LIMIT]}"


class HttpGammaClient:
    """``GammaSource`` over ``httpx`` against the public, read-only Gamma API.

    Sends no credentials and reads nothing from the environment
    (``trust_env=False``: no proxy variables, no ``.netrc``).

    Use it as an async context manager or call ``aclose()``; calling it after
    ``aclose()`` is a lifecycle bug.
    """

    def __init__(
        self,
        cfg: DiscoveryConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._cfg = cfg
        self._sleep = sleep
        self._client = httpx.AsyncClient(
            base_url=cfg.base_url,
            headers={"User-Agent": _user_agent(), "Accept": "application/json"},
            timeout=httpx.Timeout(cfg.request_timeout),
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )

    async def get_sports(self) -> GammaResponse:
        return await self._get("/sports", [])

    async def list_events(
        self, *, tag_id: int, after_cursor: str | None, end_date_max: datetime | None
    ) -> GammaResponse:
        params: _Params = [
            ("tag_id", str(tag_id)),
            ("closed", "false"),
            ("limit", str(self._cfg.page_limit)),
        ]
        params.extend(("version", v) for v in self._cfg.versions)
        if end_date_max is not None:
            params.append(("end_date_max", _utc_z(end_date_max)))
        if after_cursor is not None:
            params.append(("after_cursor", after_cursor))
        return await self._get("/events/keyset", params)

    async def get_markets(self, *, market_ids: Sequence[str]) -> GammaResponse:
        if not 1 <= len(market_ids) <= MAX_MARKET_IDS:
            raise ValueError(f"get_markets takes 1 to {MAX_MARKET_IDS} ids, got {len(market_ids)}")
        # F-ID: settled by spike run 2 (repeated ``id=`` with ``closed=any``; the body is
        # ``{"markets": [...]}``, parsed by ``parse_markets_body``).
        params: _Params = [("id", market_id) for market_id in market_ids]
        params.append(("closed", "any"))
        params.append(("limit", str(len(market_ids))))
        return await self._get("/markets/keyset", params)

    async def aclose(self) -> None:
        """Close the connection pool. Not part of ``GammaSource``."""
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

    async def _get(self, path: str, params: _Params) -> GammaResponse:
        request = self._client.build_request("GET", path, params=tuple(params))
        url = str(request.url)
        last_error = ""
        tries = len(_RETRY_DELAYS) + 1
        for attempt in range(tries):
            if attempt > 0:
                await self._sleep(_RETRY_DELAYS[attempt - 1])
            try:
                response = await self._client.send(request)
                text = response.text
            except httpx.RequestError as exc:
                # TransportError (connect, timeout, ...) and DecodingError alike.
                last_error = f"Gamma GET {url} failed: {type(exc).__name__}: {exc}"
                continue
            status = response.status_code
            if _is_retryable_status(status):
                last_error = _failure_message("GET", url, status, text)
                continue
            if status >= 300:
                raise GammaError(_failure_message("GET", url, status, text))
            return GammaResponse(url=url, status=status, text=text)
        raise GammaError(f"{last_error} (gave up after {tries} tries)")
