"""Display prices for any token: paper books, then fresh recorder books, then public APIs.

Paper positions always take the paper run's own marks, so the UI matches what it trades on.
The API cache reads only public, unauthenticated price endpoints (Gamma ``/markets``, CLOB
``/midpoints`` and ``/midpoint``) through an injected client; this package may not import a
network library. Gamma ``bestBid``/``bestAsk`` describe ``clobTokenIds[0]`` only. A market is
final only when closed, marked resolved (``resolutionStatus`` or ``umaResolutionStatus``) and
priced exactly 1/0 or 0.5/0.5; ``active`` and a closed market's frozen quotes are never used.
A token a CLOB batch omits, or a single read 404s, has no book and falls back to Gamma.
A final Gamma market (resolved or void) is kept after it leaves the watch list and never
fetched again, so results read through ``market`` only move forward. A price is stale when its
fetch failed or it is older than its source allows (a book: the marks' ``max_age``; Gamma:
twice its refresh period; the CLOB: twice its period).
Plan: docs/plans/strategies-explorer.md step L1 (pick X9 a).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, Json, ValidationError

from polymake.contracts import Clock
from polymake.explorer.paper import Marks

__all__ = [
    "CLOB_URL",
    "GAMMA_URL",
    "GammaMarket",
    "HttpReply",
    "Price",
    "PriceCache",
    "PriceHttp",
    "final_winner",
    "outcome_states",
    "price_json",
    "resolve",
]

log = logging.getLogger(__name__)

GAMMA_URL = "https://gamma-api.polymarket.com"
CLOB_URL = "https://clob.polymarket.com"
GAMMA_CHUNK = 100
"""Gamma's documented cap on ``condition_ids`` per request."""
CLOB_CHUNK = 100
"""Below the documented 500: the ``/midpoints`` page states no cap of its own."""
GAMMA_EVERY = timedelta(minutes=5)
CLOB_EVERY = timedelta(seconds=30)

State = Literal["live", "awaiting_resolution", "resolved_won", "resolved_lost", "void", "unknown"]
Source = Literal["paper", "recorder", "gamma", "clob"]
Basis = Literal["bid", "mid", "payout"]

_ONE, _ZERO, _HALF = Decimal(1), Decimal(0), Decimal("0.5")


@dataclass(frozen=True)
class HttpReply:
    status: int
    text: str


class PriceHttp(Protocol):
    """Read-only access to public price endpoints: a generic User-Agent, no credentials.

    Implementations must allow only Gamma ``/markets`` and CLOB ``/midpoint`` and
    ``/midpoints`` (hard rule 5: nothing here may reach an order endpoint). Raises on transport
    failure; HTTP errors come back as a status.
    """

    async def get(self, url: str, params: Sequence[tuple[str, str]]) -> HttpReply: ...

    async def post(self, url: str, body: object) -> HttpReply: ...


@dataclass(frozen=True)
class Price:
    value: Decimal | None
    state: State
    source: Source | None
    age: timedelta | None
    """Since the source observed the value (the book event, or the last good fetch)."""
    stale: bool = False
    """The newest fetch failed, or the paper book is older than its freshness limit."""
    basis: Basis | None = None
    bid: Decimal | None = None
    ask: Decimal | None = None


UNKNOWN = Price(value=None, state="unknown", source=None, age=None)


class GammaMarket(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    condition_id: str = Field(alias="conditionId")
    question: str | None = None
    outcomes: Json[list[str]] | None = None
    """Outcome names in ``clobTokenIds`` order."""
    token_ids: Json[list[str]] = Field(alias="clobTokenIds")
    prices: Json[list[Decimal]] = Field(alias="outcomePrices")
    best_bid: Decimal | None = Field(default=None, alias="bestBid")
    best_ask: Decimal | None = Field(default=None, alias="bestAsk")
    closed: bool = False
    resolution_status: str | None = Field(default=None, alias="resolutionStatus")
    uma_resolution_status: str | None = Field(default=None, alias="umaResolutionStatus")


def _final_states(m: GammaMarket) -> list[State] | None:
    if "resolved" not in (m.resolution_status, m.uma_resolution_status):
        return None
    if all(p == _HALF for p in m.prices):
        voids: list[State] = ["void"] * len(m.prices)
        return voids
    if sorted(m.prices) == [_ZERO] * (len(m.prices) - 1) + [_ONE]:
        won: State = "resolved_won"
        lost: State = "resolved_lost"
        return [won if p == _ONE else lost for p in m.prices]
    return None


def _is_final(m: GammaMarket) -> bool:
    return m.closed and _final_states(m) is not None


def final_winner(m: GammaMarket) -> str | None:
    """The winning token of a closed, resolved market priced exactly 1/0; a void is none."""
    states = _final_states(m) if m.closed else None
    if states is None or "resolved_won" not in states:
        return None
    return m.token_ids[states.index("resolved_won")]


def outcome_states(m: GammaMarket) -> list[Price]:
    """One price per outcome, in ``clobTokenIds`` order (age not set)."""
    if not m.closed:
        return [
            Price(
                value=p,
                state="live",
                source="gamma",
                age=None,
                basis="mid",
                bid=m.best_bid if i == 0 else None,
                ask=m.best_ask if i == 0 else None,
            )
            for i, p in enumerate(m.prices)
        ]
    final = _final_states(m)
    if final is None:
        return [
            Price(value=p, state="awaiting_resolution", source="gamma", age=None, basis="mid")
            for p in m.prices
        ]
    return [
        Price(value=p, state=s, source="gamma", age=None, basis="payout")
        for p, s in zip(m.prices, final, strict=True)
    ]


def parse_markets(text: str) -> list[GammaMarket]:
    """Gamma ``/markets`` body; raises ``ValueError`` unless it is a JSON array."""
    body = json.loads(text, parse_float=Decimal)
    if not isinstance(body, list):
        raise ValueError("Gamma /markets did not return an array")
    out: list[GammaMarket] = []
    for item in cast(list[object], body):
        try:
            market = GammaMarket.model_validate(item)
        except ValidationError as exc:
            log.warning("skipping unparsable Gamma market: %s", exc.errors()[:1])
            continue
        if len(market.token_ids) == len(market.prices):
            out.append(market)
    return out


def _parse_mids(text: str) -> dict[str, Decimal]:
    body = json.loads(text)
    if not isinstance(body, dict):
        raise ValueError("CLOB /midpoints did not return an object")
    return {str(k): Decimal(str(v)) for k, v in cast(dict[object, object], body).items()}


def _parse_mid(text: str) -> Decimal:
    body = json.loads(text)
    if not isinstance(body, dict) or "mid" not in body:
        raise ValueError("CLOB /midpoint did not return a mid")
    return Decimal(str(cast(dict[str, object], body)["mid"]))


def _chunks(items: Sequence[str], size: int) -> Iterator[Sequence[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


@dataclass(frozen=True)
class _GammaEntry:
    market: GammaMarket
    at: datetime
    stale: bool = False


@dataclass(frozen=True)
class _ClobEntry:
    mid: Decimal | None
    """``None``: the CLOB has no book for the token."""
    at: datetime
    stale: bool = False


class PriceCache:
    """Gamma for every watched market, CLOB midpoints for the hot tokens, refreshed in ``run``."""

    def __init__(
        self,
        http: PriceHttp,
        *,
        clock: Clock,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        gamma_every: timedelta = GAMMA_EVERY,
        clob_every: timedelta = CLOB_EVERY,
        singly: bool = True,
    ) -> None:
        self._http = http
        self._singly = singly
        """Read a rejected CLOB batch token by token (else mark it stale)."""
        self._clock = clock
        self._sleep = sleep
        self._gamma_every = gamma_every
        self._clob_every = clob_every
        self._watched: set[str] = set()
        self._hot: frozenset[str] = frozenset()
        self._gamma: dict[str, _GammaEntry] = {}
        self._token_market: dict[str, tuple[str, int]] = {}
        self._clob: dict[str, _ClobEntry] = {}
        self._final: dict[str, GammaMarket] = {}

    def watch(self, condition_ids: Iterable[str]) -> None:
        """Replace the markets to price from Gamma; dropped markets leave the cache."""
        self._watched = set(condition_ids)
        self._gamma = {c: g for c, g in self._gamma.items() if c in self._watched}
        self._token_market = {t: w for t, w in self._token_market.items() if w[0] in self._watched}

    def set_hot(self, token_ids: Iterable[str]) -> None:
        """Replace the tokens to quote from the CLOB (rows on screen); dropped ones leave it."""
        self._hot = frozenset(token_ids)
        self._clob = {t: c for t, c in self._clob.items() if t in self._hot}

    def get(self, token_id: str, now: datetime | None = None) -> Price | None:
        now = self._clock.now() if now is None else now
        where = self._token_market.get(token_id)
        g = None if where is None else self._gamma.get(where[0])
        c = self._clob.get(token_id)
        if g is not None and where is not None and g.market.closed:
            return self._from_gamma(g, where[1], now)
        if c is not None and c.mid is not None and (g is None or g.stale or c.at >= g.at):
            stale = c.stale or now - c.at > 2 * self._clob_every
            return Price(
                value=c.mid, state="live", source="clob", age=now - c.at, stale=stale, basis="mid"
            )
        if g is not None and where is not None:
            return self._from_gamma(g, where[1], now)
        return None

    def market(self, condition_id: str) -> GammaMarket | None:
        """The market as Gamma last returned it (also when that fetch is now stale); a final
        market also after it is no longer watched."""
        g = self._gamma.get(condition_id)
        return self._final.get(condition_id) if g is None else g.market

    def closed_price(self, token_id: str, now: datetime | None = None) -> Price | None:
        """Gamma's price when the token's market is closed, else ``None``."""
        price = self.get(token_id, now)
        return price if price is not None and price.state != "live" else None

    def _from_gamma(self, g: _GammaEntry, index: int, now: datetime) -> Price:
        old = not _is_final(g.market) and now - g.at > 2 * self._gamma_every
        return replace(outcome_states(g.market)[index], age=now - g.at, stale=g.stale or old)

    async def refresh_gamma(self, only: Collection[str] | None = None) -> None:
        """``only``: refresh just these of the watched markets."""
        due = sorted(
            c
            for c in self._watched
            if (only is None or c in only)
            and c not in self._final
            and ((g := self._gamma.get(c)) is None or g.stale or not _is_final(g.market))
        )
        for chunk in _chunks(due, GAMMA_CHUNK):
            params = [("condition_ids", c) for c in chunk]
            params += [("closed", "any"), ("limit", str(len(chunk)))]
            try:
                reply = await self._http.get(f"{GAMMA_URL}/markets", params)
                if reply.status != 200:
                    raise ValueError(f"HTTP {reply.status}")
                markets = parse_markets(reply.text)
            except Exception as exc:
                log.warning("Gamma price fetch failed for %d markets: %s", len(chunk), exc)
                for cid in chunk:
                    if (old := self._gamma.get(cid)) is not None:
                        self._gamma[cid] = replace(old, stale=True)
                continue
            now = self._clock.now()
            for m in markets:
                self._gamma[m.condition_id] = _GammaEntry(m, now)
                if _is_final(m):
                    self._final[m.condition_id] = m
                for i, token in enumerate(m.token_ids):
                    self._token_market[token] = (m.condition_id, i)
            returned = {m.condition_id for m in markets}
            for cid in chunk:
                if cid not in returned and (old := self._gamma.get(cid)) is not None:
                    self._gamma[cid] = replace(old, stale=True)

    def _closed(self, token_id: str) -> bool:
        where = self._token_market.get(token_id)
        g = None if where is None else self._gamma.get(where[0])
        return g is not None and g.market.closed

    def _mark_clob_stale(self, tokens: Iterable[str]) -> None:
        for token in tokens:
            if (old := self._clob.get(token)) is not None:
                self._clob[token] = replace(old, stale=True)

    async def refresh_clob(self, only: Collection[str] | None = None) -> None:
        """A batch rejected with a 4xx other than 429 is read token by token (if ``singly``,
        else marked stale); a 429, a 5xx, a transport error or a bad body marks the chunk stale
        until the next cycle. ``only``: refresh just these of the hot tokens."""
        tokens = sorted(t for t in self._hot if (only is None or t in only) and not self._closed(t))
        for chunk in _chunks(tokens, CLOB_CHUNK):
            body = [{"token_id": t} for t in chunk]
            try:
                reply = await self._http.post(f"{CLOB_URL}/midpoints", body)
                mids = _parse_mids(reply.text) if reply.status == 200 else None
            except Exception as exc:
                log.warning("CLOB batch midpoints failed for %d tokens: %s", len(chunk), exc)
                self._mark_clob_stale(chunk)
                continue
            if mids is None and _rejected(reply.status) and self._singly:
                log.warning("CLOB batch midpoints HTTP %d; reading singly", reply.status)
                await self._refresh_singly(chunk)
            elif mids is None:
                log.warning("CLOB batch midpoints HTTP %d for %d tokens", reply.status, len(chunk))
                self._mark_clob_stale(chunk)
            else:
                now = self._clock.now()
                for token in chunk:
                    self._clob[token] = _ClobEntry(mids.get(token), now)

    async def _refresh_singly(self, tokens: Sequence[str]) -> None:
        """Stops at the first throttled, failed or unreadable reply."""
        for i, token in enumerate(tokens):
            try:
                reply = await self._http.get(f"{CLOB_URL}/midpoint", [("token_id", token)])
                if reply.status == 404:
                    mid = None
                elif reply.status == 200:
                    mid = _parse_mid(reply.text)
                else:
                    raise ValueError(f"HTTP {reply.status}")
            except Exception as exc:
                log.warning("CLOB midpoint failed for %s: %s", token, exc)
                self._mark_clob_stale(tokens[i:])
                return
            self._clob[token] = _ClobEntry(mid, self._clock.now())

    async def run(self, before_cycle: Callable[[], None] | None = None) -> None:
        """Refresh until cancelled: Gamma every ``gamma_every``, the CLOB every ``clob_every``;
        ``before_cycle`` runs first in every cycle (to prune what is watched)."""
        next_gamma = next_clob = self._clock.now()
        while True:
            if before_cycle is not None:
                before_cycle()
            now = self._clock.now()
            if now >= next_gamma:
                await self._guarded(self.refresh_gamma)
                next_gamma = now + self._gamma_every
            if now >= next_clob:
                await self._guarded(self.refresh_clob)
                next_clob = now + self._clob_every
            wait = min(next_gamma, next_clob) - self._clock.now()
            await self._sleep(max(wait.total_seconds(), 0.0))

    @staticmethod
    async def _guarded(refresh: Callable[[], Awaitable[None]]) -> None:
        try:
            await refresh()
        except Exception:
            log.exception("price refresh failed")


def price_json(p: Price) -> dict[str, object]:
    return {
        "value": None if p.value is None else float(p.value),
        "state": p.state,
        "source": p.source,
        "basis": p.basis,
        "age_s": None if p.age is None else round(p.age.total_seconds()),
        "stale": p.stale,
    }


def _rejected(status: int) -> bool:
    return 400 <= status < 500 and status != 429


def _from_marks(marks: Marks, token_id: str, source: Source, now: datetime) -> Price:
    state, at = marks.state(token_id)
    age = None if at is None else now - at
    if state in ("bid", "no_bid"):
        bid = marks.bids.get(token_id)
        old = age is not None and age > marks.max_age
        return Price(
            value=bid, state="live", source=source, age=age, stale=old, basis="bid", bid=bid
        )
    return Price(value=None, state="unknown", source=source, age=age, stale=state == "stale")


def resolve(
    token_id: str,
    *,
    now: datetime,
    paper: Marks | None,
    recorder: Marks | None,
    held: Collection[str],
    cache: PriceCache | None,
) -> Price:
    """``held``: tokens the paper run holds. They keep the paper value; only their state
    comes from Gamma once the market closes. Other tokens of a closed market take Gamma's
    price, and a fresh book with no bids falls through to the next source."""
    closed = None if cache is None else cache.closed_price(token_id, now)
    if paper is not None and token_id in held:
        price = _from_marks(paper, token_id, "paper", now)
        return price if closed is None else replace(price, state=closed.state)
    if closed is not None:
        return closed
    books: list[tuple[Marks | None, Source]] = [(paper, "paper"), (recorder, "recorder")]
    for marks, source in books:
        if marks is not None and token_id in marks.bids:  # a fresh book with bids
            return _from_marks(marks, token_id, source, now)
    cached = None if cache is None else cache.get(token_id, now)
    return UNKNOWN if cached is None else cached
