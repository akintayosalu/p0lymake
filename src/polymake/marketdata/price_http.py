"""Read-only HTTP for display prices: Gamma ``/markets`` and CLOB midpoints, nothing else.

Every call is checked against a fixed allow-list of (method, URL) before a request is built,
so this client can never reach an order or account endpoint (hard rule 5). No credentials,
nothing from the environment (``trust_env=False``), no cookies kept or sent (a cookie policy
that allows no domain), no redirects, a generic User-Agent; HTTP
errors come back as a status, transport errors raise. No retries: the caller's cache keeps
the last good value. Plan: docs/plans/strategies-explorer.md step L1 (pick X9 a).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version

import httpx

__all__ = ["ALLOWED", "DisallowedUrl", "PriceReply", "PublicPriceHttp"]

ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "https://gamma-api.polymarket.com/markets"),
        ("GET", "https://clob.polymarket.com/midpoint"),
        ("POST", "https://clob.polymarket.com/midpoints"),
    }
)
_TIMEOUT_S = 10.0


class DisallowedUrl(ValueError):
    pass


@dataclass(frozen=True)
class PriceReply:
    status: int
    text: str


def _user_agent() -> str:
    try:
        ver = _dist_version("polymake")
    except PackageNotFoundError:
        ver = "0"
    return f"polymake/{ver}"


def _check(method: str, url: str) -> None:
    if (method, url) not in ALLOWED:
        raise DisallowedUrl(f"{method} {url} is not a public price endpoint")


class PublicPriceHttp:
    """Call ``aclose()`` when done."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            headers={"User-Agent": _user_agent(), "Accept": "application/json"},
            timeout=httpx.Timeout(_TIMEOUT_S),
            transport=transport,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
            trust_env=False,
            follow_redirects=False,
        )

    async def get(self, url: str, params: Sequence[tuple[str, str]]) -> PriceReply:
        _check("GET", url)
        response = await self._client.get(url, params=tuple(params))
        return PriceReply(response.status_code, response.text)

    async def post(self, url: str, body: object) -> PriceReply:
        _check("POST", url)
        response = await self._client.post(url, json=body)
        return PriceReply(response.status_code, response.text)

    async def aclose(self) -> None:
        await self._client.aclose()
