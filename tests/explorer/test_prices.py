"""Live prices: source order, Gamma and CLOB parsing, fallbacks, staleness and cadence."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polymake.explorer.paper import Marks
from polymake.explorer.prices import (
    CLOB_URL,
    GAMMA_URL,
    GammaMarket,
    HttpReply,
    PriceCache,
    outcome_states,
    resolve,
)
from tests.conftest import T0

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "prices"
GAMMA: list[dict[str, Any]] = json.loads((FIX / "gamma_markets.json").read_text())
MIDS: dict[str, str] = json.loads((FIX / "clob_midpoints.json").read_text())

D = Decimal
EPL, PAUL, LIB = (m["conditionId"] for m in GAMMA)
EPL0, EPL1 = json.loads(GAMMA[0]["clobTokenIds"])
PAUL0, PAUL1 = json.loads(GAMMA[1]["clobTokenIds"])
LIB0, _LIB1 = json.loads(GAMMA[2]["clobTokenIds"])

Route = Callable[[str, str, Sequence[tuple[str, str]], Any], HttpReply]


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def now(self) -> datetime:
        return self.t


class FakeHttp:
    def __init__(self, route: Route) -> None:
        self.route = route
        self.calls: list[tuple[str, str, Any]] = []

    async def get(self, url: str, params: Sequence[tuple[str, str]]) -> HttpReply:
        self.calls.append(("GET", url, tuple(params)))
        return self.route("GET", url, params, None)

    async def post(self, url: str, body: object) -> HttpReply:
        self.calls.append(("POST", url, body))
        return self.route("POST", url, (), body)


def recorded(*, batch_status: int = 200) -> Route:
    """Serves the recorded fixtures; dead tokens are omitted from batches and 404 singly."""

    def route(method: str, url: str, params: Sequence[tuple[str, str]], body: Any) -> HttpReply:
        if url == f"{GAMMA_URL}/markets":
            want = {v for k, v in params if k == "condition_ids"}
            return HttpReply(200, json.dumps([m for m in GAMMA if m["conditionId"] in want]))
        if url == f"{CLOB_URL}/midpoints":
            if batch_status != 200:
                return HttpReply(batch_status, "{}")
            want = {item["token_id"] for item in body}
            return HttpReply(200, json.dumps({t: p for t, p in MIDS.items() if t in want}))
        if url == f"{CLOB_URL}/midpoint":
            token = dict(params)["token_id"]
            if token not in MIDS:
                return HttpReply(404, '{"error":"No orderbook exists for the requested token id"}')
            return HttpReply(200, json.dumps({"mid": MIDS[token]}))
        raise AssertionError(f"unexpected {method} {url}")

    return route


async def loaded(
    route: Route, hot: Sequence[str] = (), watch: Sequence[str] = (EPL, PAUL, LIB)
) -> tuple[PriceCache, FakeHttp, Clock]:
    http, clock = FakeHttp(route), Clock()
    cache = PriceCache(http, clock=clock)
    cache.watch(watch)
    cache.set_hot(hot)
    await cache.refresh_gamma()
    await cache.refresh_clob()
    return cache, http, clock


def marks(bids: Mapping[str, str | None], *, stale: Sequence[str] = ()) -> Marks:
    """Fresh books (``None``: no bids) plus stale ones."""
    at = T0 - timedelta(minutes=2)
    return Marks(
        as_of=T0,
        max_age=timedelta(minutes=15),
        bids={t: D(b) for t, b in bids.items() if b is not None},
        marked_at=dict.fromkeys(bids, at),
        newest={**dict.fromkeys(bids, at), **dict.fromkeys(stale, T0 - timedelta(hours=1))},
    )


@pytest.mark.parametrize(
    ("paper", "recorder", "held", "source", "value"),
    [
        ({PAUL0: "0.70"}, {PAUL0: "0.69"}, {PAUL0}, "paper", "0.70"),
        ({}, {PAUL0: "0.69"}, set[str](), "recorder", "0.69"),
        ({}, {}, set[str](), "clob", "0.715"),
        # A paper position with no fresh paper book stays on the paper source, unpriced.
        ({}, {PAUL0: "0.69"}, {PAUL0}, "paper", None),
        ({PAUL0: None}, {}, {PAUL0}, "paper", None),
        # A fresh book with no bids gives way to the next source unless the paper run holds it.
        ({PAUL0: None}, {PAUL0: None}, set[str](), "clob", "0.715"),
    ],
)
async def test_source_order(
    paper: dict[str, str | None],
    recorder: dict[str, str | None],
    held: set[str],
    source: str,
    value: str | None,
) -> None:
    cache, _, _ = await loaded(recorded(), hot=[PAUL0])
    price = resolve(
        PAUL0,
        now=T0,
        paper=marks(paper, stale=[PAUL0]),
        recorder=marks(recorder),
        held=held,
        cache=cache,
    )
    assert (price.source, price.value) == (source, None if value is None else D(value))


@pytest.mark.parametrize(
    ("paper", "recorder", "held", "source", "value"),
    [
        ({EPL0: "0.98"}, {}, {EPL0}, "paper", "0.98"),  # held: paper value, Gamma state
        ({}, {}, {EPL0}, "paper", None),
        ({EPL0: "0.98"}, {EPL0: "0.97"}, set[str](), "gamma", "1"),
    ],
)
async def test_closed_market_state_overrides_books(
    paper: dict[str, str], recorder: dict[str, str], held: set[str], source: str, value: str | None
) -> None:
    cache, _, _ = await loaded(recorded())
    price = resolve(
        EPL0, now=T0, paper=marks(paper), recorder=marks(recorder), held=held, cache=cache
    )
    assert (price.state, price.source) == ("resolved_won", source)
    assert price.value == (None if value is None else D(value))


async def test_old_clob_quote_gives_way_to_newer_gamma() -> None:
    cache, _, clock = await loaded(recorded(), hot=[PAUL0])
    clock.t += timedelta(minutes=2)
    aged = cache.get(PAUL0)
    assert aged is not None and (aged.source, aged.stale) == ("clob", True)
    await cache.refresh_gamma()
    newer = cache.get(PAUL0)
    assert newer is not None and (newer.source, newer.stale) == ("gamma", False)
    await cache.refresh_clob()
    assert (p := cache.get(PAUL0)) is not None and p.source == "clob"
    cache.set_hot([])  # same age as Gamma: only dropping the token switches the source
    assert (p := cache.get(PAUL0)) is not None and p.source == "gamma"


async def test_watch_replaces_and_final_markets_are_not_refetched() -> None:
    cache, http, _ = await loaded(recorded())
    http.calls.clear()
    cache.watch([EPL, PAUL])
    await cache.refresh_gamma()
    asked = [v for _, _, arg in http.calls for k, v in arg if k == "condition_ids"]
    assert asked == [PAUL]  # EPL is resolved
    assert cache.get(LIB0) is None
    assert cache.get(EPL0) is not None


async def test_unknown_token_has_no_price() -> None:
    cache, _, _ = await loaded(recorded())
    price = resolve("nope", now=T0, paper=None, recorder=None, held=set(), cache=cache)
    assert (price.state, price.source, price.value) == ("unknown", None, None)


async def test_gamma_bid_and_ask_belong_to_token_0() -> None:
    cache, _, _ = await loaded(recorded())
    got = {t: cache.get(t) for t in (PAUL0, PAUL1, LIB0)}
    assert all(p is not None and p.source == "gamma" and p.state == "live" for p in got.values())
    p0, p1, lib0 = (got[t] for t in (PAUL0, PAUL1, LIB0))
    assert p0 is not None and p1 is not None and lib0 is not None
    assert (p0.value, p0.bid, p0.ask) == (D("0.715"), D("0.71"), D("0.72"))
    assert (p1.value, p1.bid, p1.ask) == (D("0.285"), None, None)
    assert (lib0.bid, lib0.ask) == (None, D("0.001"))  # Gamma omits a missing bid


def test_resolved_market_never_shows_frozen_quotes() -> None:
    market = GammaMarket.model_validate(GAMMA[0])  # closed, bestBid 0.999 still set
    assert [(p.state, p.value, p.bid) for p in outcome_states(market)] == [
        ("resolved_won", D(1), None),
        ("resolved_lost", D(0), None),
    ]


@pytest.mark.parametrize(
    ("closed", "status", "uma", "prices", "states"),
    [
        (False, "active", None, ["0.715", "0.285"], ["live", "live"]),
        (True, "resolved", None, ["1", "0"], ["resolved_won", "resolved_lost"]),
        (True, None, "resolved", ["0", "1"], ["resolved_lost", "resolved_won"]),
        (True, "resolved", None, ["0.5", "0.5"], ["void", "void"]),
        (True, "active", "proposed", ["0.97", "0.03"], ["awaiting_resolution"] * 2),
        (True, "resolved", None, ["0.6", "0.4"], ["awaiting_resolution"] * 2),
        (False, "resolved", None, ["1", "0"], ["live", "live"]),
    ],
)
def test_outcome_states(
    closed: bool, status: str | None, uma: str | None, prices: list[str], states: list[str]
) -> None:
    raw = {
        **GAMMA[1],
        "closed": closed,
        "resolutionStatus": status,
        "umaResolutionStatus": uma,
        "outcomePrices": json.dumps(prices),
    }
    got = outcome_states(GammaMarket.model_validate(raw))
    assert [p.state for p in got] == states
    assert [p.value for p in got] == [D(x) for x in prices]


@pytest.mark.parametrize("batch_status", [200, 400])
async def test_clob_missing_book_falls_back_to_gamma(batch_status: int) -> None:
    cache, http, _ = await loaded(recorded(batch_status=batch_status), hot=[PAUL0, LIB0, EPL0])
    paul, lib, epl = cache.get(PAUL0), cache.get(LIB0), cache.get(EPL0)
    assert paul is not None and (paul.source, paul.value) == ("clob", D("0.715"))
    assert lib is not None and (lib.source, lib.value) == ("gamma", D("0.0005"))
    assert epl is not None and (epl.source, epl.state) == ("gamma", "resolved_won")
    asked = [json.dumps(arg) for _, url, arg in http.calls if url.startswith(CLOB_URL)]
    assert not any(EPL0 in a for a in asked)  # resolved per Gamma: never asked of the CLOB


@pytest.mark.parametrize(
    ("which", "failure"),
    [(w, f) for w in ("gamma", "clob") for f in ("raise", "http_503", "http_429", "garbage")]
    + [("gamma", "omitted")],
)
async def test_failed_fetch_keeps_last_good_value_marked_stale(which: str, failure: str) -> None:
    broken = False
    good = recorded()

    def route(method: str, url: str, params: Sequence[tuple[str, str]], body: Any) -> HttpReply:
        if broken and url.startswith(GAMMA_URL if which == "gamma" else CLOB_URL):
            if failure == "raise":
                raise OSError("connection reset")
            status = {"http_503": 503, "http_429": 429}.get(failure, 200)
            return HttpReply(status, "[]" if failure == "omitted" else "<html>")
        return good(method, url, params, body)

    # Each source alone: a fresh Gamma quote would otherwise replace a stale CLOB one.
    if which == "gamma":
        cache, http, clock = await loaded(route)
    else:
        cache, http, clock = await loaded(route, hot=[PAUL0], watch=[])
    token = PAUL1 if which == "gamma" else PAUL0
    before = cache.get(token)
    assert before is not None and not before.stale
    broken = True
    clock.t += timedelta(seconds=30)
    await cache.refresh_gamma()
    await cache.refresh_clob()
    after = cache.get(token)
    assert after is not None
    assert (after.value, after.source, after.stale) == (before.value, which, True)
    assert after.age == timedelta(seconds=30)
    assert ("GET", f"{CLOB_URL}/midpoint") not in [(m, u) for m, u, _ in http.calls]
    broken = False
    await cache.refresh_gamma()
    await cache.refresh_clob()
    fresh = cache.get(token)
    assert fresh is not None and not fresh.stale and fresh.age == timedelta(0)


@pytest.mark.parametrize(
    ("which", "n", "sizes"), [("gamma", 250, [100, 100, 50]), ("clob", 230, [100, 100, 30])]
)
async def test_batches_are_split(which: str, n: int, sizes: list[int]) -> None:
    def route(method: str, url: str, params: Sequence[tuple[str, str]], body: Any) -> HttpReply:
        return HttpReply(200, "[]" if url.startswith(GAMMA_URL) else "{}")

    http, ids = FakeHttp(route), [f"id{i}" for i in range(n)]
    cache = PriceCache(http, clock=Clock())
    if which == "gamma":
        cache.watch(ids)
        await cache.refresh_gamma()
        sent = [[v for k, v in arg if k == "condition_ids"] for _, _, arg in http.calls]
    else:
        cache.set_hot(ids)
        await cache.refresh_clob()
        sent = [[item["token_id"] for item in arg] for m, _, arg in http.calls if m == "POST"]
    assert [len(s) for s in sent] == sizes
    assert sorted(x for s in sent for x in s) == sorted(ids)


async def test_refresh_cadence() -> None:
    class Stop(Exception):
        pass

    clock, sleeps = Clock(), list[float]()

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.t += timedelta(seconds=seconds)
        if clock.t - T0 >= timedelta(minutes=10):
            raise Stop

    http = FakeHttp(recorded())
    cache = PriceCache(http, clock=clock, sleep=sleep)
    cache.watch([PAUL])
    cache.set_hot([PAUL0])
    cycles: list[datetime] = []
    with pytest.raises(Stop):
        await cache.run(before_cycle=lambda: cycles.append(clock.t))
    assert len(cycles) == 20  # the hook runs first in every cycle
    urls = [(m, u) for m, u, _ in http.calls]
    assert urls.count(("GET", f"{GAMMA_URL}/markets")) == 2  # t = 0, 5 min
    assert urls.count(("POST", f"{CLOB_URL}/midpoints")) == 20  # every 30 s
    assert set(urls) == {("GET", f"{GAMMA_URL}/markets"), ("POST", f"{CLOB_URL}/midpoints")}
    assert set(sleeps) == {30.0}


async def test_final_markets_outlive_the_watch_list() -> None:
    cache, http, _ = await loaded(recorded())
    cache.watch([])
    assert cache.market(EPL) is not None  # resolved: a result never goes back to pending
    assert cache.market(PAUL) is None
    http.calls.clear()
    cache.watch([EPL])
    await cache.refresh_gamma()
    assert http.calls == []


@pytest.mark.parametrize(
    ("token", "later", "stale"),
    [
        (PAUL1, timedelta(minutes=10), False),
        (PAUL1, timedelta(minutes=11), True),  # Gamma: older than twice its period
        (EPL0, timedelta(hours=5), False),  # a final payout never ages
    ],
)
async def test_gamma_prices_go_stale_with_age(token: str, later: timedelta, stale: bool) -> None:
    cache, _, clock = await loaded(recorded())
    clock.t += later
    price = cache.get(token)
    assert price is not None and price.stale is stale


@pytest.mark.parametrize(
    ("held", "later", "stale"),
    [
        ({PAUL0}, timedelta(0), False),
        ({PAUL0}, timedelta(minutes=14), True),  # the book is now 16 min old
        (set[str](), timedelta(minutes=14), True),  # recorder book, same rule
    ],
)
def test_book_prices_go_stale_with_age(held: set[str], later: timedelta, stale: bool) -> None:
    books = marks({PAUL0: "0.70"})
    price = resolve(
        PAUL0,
        now=T0 + later,
        paper=books if held else None,
        recorder=None if held else books,
        held=held,
        cache=None,
    )
    assert (price.value, price.stale) == (D("0.70"), stale)
