"""Spike: how fast and how reliably can a live CLOB WS trade be tied to a wallet?

Throwaway research tool (Phase 2, NEX wallet join). Not part of the system: nothing
under ``src/`` imports it; tests only import its pure matching helpers (offline).

What it does
  1. Gamma (public): moneyline markets of in-play and upcoming games for ``--sports``,
     or the ``--condition`` ids given.
  2. CLOB market WS (public): subscribes to their tokens, PING every 10 s, records
     every ``last_trade_price`` with a local receive time. The WS sends one event per
     MAKER FILL; fills sharing (asset_id, side, ts_ms) are grouped into one TAKER
     ORDER (sizes summed, price = size-weighted average when fill prices differ). An
     order is decided only once settled (2 s after its last fill).
  3. Data API (public): every ``--poll-seconds`` reads ``/v2/trades?condition=<ids>
     &taker_only=true`` (one row per taker order) newest first, paging back only as
     far as the oldest undecided order (token bucket <= 5 req/s, one request at a
     time, 30 s timeout, Retry-After / backoff on 429 and 5xx). A row matches an
     order on token, side, size (within max(0.01, 0.5 % of the summed size)), time
     (within 3 s) and price: equal for single-price orders; for multi-price orders
     within 0.001 of the weighted average or equal to any fill price (the rule used
     is recorded). One candidate = matched (lag = poll that first saw the row minus
     the order's last fill receive time), several = ambiguous, none after
     ``--give-up-seconds`` (default 900) = unmatched. A matched row is not offered
     to later orders.
  After ``--minutes`` the WS closes and polling goes on until every order is decided
  (Ctrl+C skips this); then a summary is printed (per order, plus fill counts and
  the API indexing delay: first seen minus API timestamp, over all rows seen).

Public endpoints only: no credentials, no environment variables, no orders, nothing
that identifies the operator. Output (git-ignored): ``data/spike/join_lag/<run id>/``
with ws_trades.jsonl, api_rows.jsonl (with first-seen time), matches.jsonl (one
decision per taker order) and summary.json.

Run it yourself (it touches the network):
  uv run python scripts/spike_join_lag.py                        # nba,nfl, 30 min
  uv run python scripts/spike_join_lag.py --sports nba --minutes 60
  uv run python scripts/spike_join_lag.py --condition 0xabc...,0xdef...
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import re
import ssl
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, cast

import certifi
import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

GAMMA = "https://gamma-api.polymarket.com"
DATA_API = "https://data-api.polymarket.com"
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
USER_AGENT = "polymake-spike/0.1"
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())

WINDOW_S = 3  # |API timestamp (s) - WS timestamp (ms)| allowed, in seconds
SIZE_ABS_TOL = Decimal("0.01")
SIZE_REL_TOL = Decimal("0.005")
VWAP_TOL = Decimal("0.001")  # multi-price orders: API price vs size-weighted average
PRICE_TOL = Decimal("0.000001")  # API prices are floats (0.0559999999 for 0.056)
SETTLE_S = 2.0  # an order is final this long after its last fill (no more fills come)
GIVE_UP_S = 900.0
LATE_SLACK_S = 60  # rows can be indexed late; re-read this far behind the newest seen
MAX_CONDITIONS = 20  # Data API limit for ``condition=``
MAX_RPS = 5.0
ROOT = Path(__file__).resolve().parents[1]

Json = dict[str, Any]
Outcome = Literal["matched", "ambiguous", "none"]
PriceRule = Literal["equal", "vwap", "fill", "vwap+fill"]


def utc_now() -> datetime:
    return datetime.now(UTC)


def obj(value: Any) -> Json | None:
    return cast(Json, value) if isinstance(value, dict) else None


def objs(value: Any) -> list[Json]:
    items = cast(list[Any], value) if isinstance(value, list) else []
    return [cast(Json, e) for e in items if isinstance(e, dict)]


# ------------------------------------------------------------------ pure matching


@dataclass(frozen=True)
class WsTrade:
    """One ``last_trade_price`` event: a single maker fill of a taker order."""

    asset_id: str
    condition_id: str
    side: str
    price: Decimal
    size: Decimal
    ts_ms: int
    recv: datetime


OrderKey = tuple[str, str, int]  # (asset_id, side, ts_ms)


@dataclass(frozen=True)
class Order:
    """A taker order: the WS fills sharing (asset_id, side, ts_ms), sizes summed."""

    asset_id: str
    condition_id: str
    side: str
    size: Decimal  # sum of the fill sizes
    price: Decimal  # size-weighted average of the fill prices
    prices: tuple[Decimal, ...]  # distinct fill prices, ascending
    ts_ms: int
    fills: int
    first_recv: datetime
    last_recv: datetime

    @property
    def multi_price(self) -> bool:
        return len(self.prices) > 1


@dataclass(frozen=True)
class ApiRow:
    proxy_wallet: str
    side: str
    token_id: str
    size: Decimal
    price: Decimal
    timestamp: int  # epoch seconds
    transaction_hash: str


def order_key(fill: WsTrade) -> OrderKey:
    return fill.asset_id, fill.side, fill.ts_ms


def to_order(fills: list[WsTrade]) -> Order:
    """Fold the fills of one key into an order (summed size, size-weighted price)."""
    first = fills[0]
    if any(order_key(f) != order_key(first) for f in fills):
        raise ValueError("fills of one order must share asset_id, side and ts_ms")
    size = sum((f.size for f in fills), Decimal(0))
    prices = tuple(sorted({f.price for f in fills}))
    if len(prices) == 1:
        price = prices[0]
    elif size:
        price = sum((f.price * f.size for f in fills), Decimal(0)) / size
    else:
        price = sum(prices, Decimal(0)) / len(prices)
    recvs = [f.recv for f in fills]
    return Order(
        asset_id=first.asset_id,
        condition_id=first.condition_id,
        side=first.side,
        size=size,
        price=price,
        prices=prices,
        ts_ms=first.ts_ms,
        fills=len(fills),
        first_recv=min(recvs),
        last_recv=max(recvs),
    )


def group_fills(fills: list[WsTrade]) -> list[Order]:
    """Group WS fills into taker orders by (asset_id, side, ts_ms), in arrival order."""
    groups: dict[OrderKey, list[WsTrade]] = {}
    for fill in fills:
        groups.setdefault(order_key(fill), []).append(fill)
    return [to_order(g) for g in groups.values()]


def size_close(ws_size: Decimal, api_size: Decimal) -> bool:
    """WS sizes have 6 dp, API sizes about 2 dp: allow max(0.01, 0.5 % of the WS size)."""
    return abs(ws_size - api_size) <= max(SIZE_ABS_TOL, ws_size * SIZE_REL_TOL)


def in_window(order: Order, row: ApiRow, window_s: int = WINDOW_S) -> bool:
    return abs(row.timestamp * 1000 - order.ts_ms) <= window_s * 1000


def price_rule(order: Order, row: ApiRow) -> PriceRule | None:
    """Which price rule ties the row to the order, if any.

    The Data API returns prices as floats (e.g. ``0.0559999999`` for ``0.056``), so "equal"
    means within ``PRICE_TOL``. Single-price orders need an equal price. Multi-price orders
    accept the row's price within ``VWAP_TOL`` of the size-weighted average or equal to any
    fill price.
    """
    if not order.multi_price:
        return "equal" if abs(row.price - order.price) <= PRICE_TOL else None
    vwap = abs(row.price - order.price) <= VWAP_TOL
    fill = any(abs(row.price - p) <= PRICE_TOL for p in order.prices)
    return "vwap+fill" if vwap and fill else "vwap" if vwap else "fill" if fill else None


def classify(
    order: Order, rows: list[ApiRow], window_s: int = WINDOW_S
) -> tuple[Outcome, list[ApiRow]]:
    """Rows equal on token and side, price per ``price_rule``, close in size and time."""
    found = [
        r
        for r in rows
        if (r.token_id, r.side) == (order.asset_id, order.side)
        and price_rule(order, r) is not None
        and size_close(order.size, r.size)
        and in_window(order, r, window_s)
    ]
    return ("none" if not found else "matched" if len(found) == 1 else "ambiguous"), found


def percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile (q in 0..100)."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * q / 100) - 1)] if ordered else None


def parse_ws_trades(text: str, recv: datetime) -> list[WsTrade]:
    """``last_trade_price`` events of one WS frame (a single object or an array)."""
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError:
        return []
    out: list[WsTrade] = []
    for m in objs(data if isinstance(data, list) else [data]):
        if m.get("event_type") != "last_trade_price":
            continue
        with contextlib.suppress(KeyError, ValueError, ArithmeticError):
            out.append(
                WsTrade(
                    asset_id=str(m["asset_id"]),
                    condition_id=str(m.get("market", "")),
                    side=str(m["side"]).upper(),
                    price=Decimal(str(m["price"])),
                    size=Decimal(str(m["size"])),
                    ts_ms=int(m["timestamp"]),
                    recv=recv,
                )
            )
    return out


def parse_api_row(item: Json) -> ApiRow | None:
    try:
        return ApiRow(
            proxy_wallet=str(item["proxy_wallet"]),
            side=str(item["side"]).upper(),
            token_id=str(item["token_id"]),
            size=Decimal(str(item["size"])),
            price=Decimal(str(item["price"])),
            timestamp=int(item["timestamp"]),
            transaction_hash=str(item.get("transaction_hash") or ""),
        )
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return None


# ------------------------------------------------------------------------ tracker


def dumps(value: Any) -> str:
    return json.dumps(value, default=lambda v: v.isoformat() if isinstance(v, datetime) else str(v))


def pcts(values: list[float], qs: tuple[int, ...]) -> Json:
    return {f"p{q}": percentile(values, q) for q in qs} | {
        "max": max(values, default=None),
        "n": len(values),
    }


class Tracker:
    """WS fills grouped into taker orders, API rows (first-seen time) and decisions.

    An order is decided only once it is settled (``settle_s`` after its last fill, so
    no further fill for its key can still arrive); fills arriving for an already
    decided key are counted as ``late_fills`` and not matched.
    """

    def __init__(self, out_dir: Path, give_up_s: float, settle_s: float = SETTLE_S) -> None:
        self.give_up = timedelta(seconds=give_up_s)
        self.settle = timedelta(seconds=settle_s)
        self.fills = 0
        self.groups: dict[OrderKey, list[WsTrade]] = {}
        self.fill_ids: dict[OrderKey, list[int]] = {}
        self.pending: list[OrderKey] = []
        self.decided: set[OrderKey] = set()
        self.first_seen: dict[ApiRow, datetime] = {}
        self.by_sec: defaultdict[tuple[str, int], list[ApiRow]] = defaultdict(list)
        self.claimed: set[ApiRow] = set()
        self.touched: set[ApiRow] = set()  # matched rows and ambiguous candidates
        self.decisions: list[Json] = []
        self.counts: Counter[str] = Counter()
        self.ws_start: datetime | None = None
        self.ws_end: datetime | None = None
        out_dir.mkdir(parents=True, exist_ok=True)
        self._files = {
            n: (out_dir / f"{n}.jsonl").open("a", encoding="utf-8")
            for n in ("ws_trades", "api_rows", "matches")
        }

    def _write(self, name: str, rec: Any) -> None:
        self._files[name].write(dumps(rec) + "\n")

    def add_ws(self, trade: WsTrade) -> None:
        i, key = self.fills, order_key(trade)
        self.fills += 1
        self._write("ws_trades", {"i": i, **asdict(trade)})
        if key in self.decided:
            self.counts["late_fills"] += 1
            return
        if key not in self.groups:
            self.groups[key], self.fill_ids[key] = [], []
            self.pending.append(key)
        self.groups[key].append(trade)
        self.fill_ids[key].append(i)

    def add_rows(self, rows: list[ApiRow], seen: datetime) -> None:
        for row in rows:
            if row not in self.first_seen:
                self.first_seen[row] = seen
                self.by_sec[(row.token_id, row.timestamp)].append(row)
                self._write("api_rows", {**asdict(row), "first_seen": seen})

    def near(self, order: Order) -> list[ApiRow]:
        """Rows of the order's token and side within the time window."""
        sec = order.ts_ms // 1000
        rows = [
            r
            for t in range(sec - WINDOW_S - 1, sec + WINDOW_S + 2)
            for r in self.by_sec.get((order.asset_id, t), [])
        ]
        return [r for r in rows if r.side == order.side and in_window(order, r)]

    def oldest_pending_s(self) -> int | None:
        return min((key[2] // 1000 for key in self.pending), default=None)

    def resolve(self, now: datetime) -> None:
        still: list[OrderKey] = []
        for key in sorted(self.pending, key=lambda k: k[2]):
            order = to_order(self.groups[key])
            if now - order.last_recv < self.settle:
                still.append(key)  # another fill of this order may still arrive
                continue
            near = [r for r in self.near(order) if r not in self.claimed]
            outcome, found = classify(order, near)
            rec: Json = {
                "fills_i": self.fill_ids[key],
                "outcome": outcome,
                "order": asdict(order),
                "decided_at": now,
            }
            if outcome == "matched":
                row = found[0]
                self.claimed.add(row)
                seen = self.first_seen[row]
                rule = price_rule(order, row)
                self.counts[f"price_rule_{rule}"] += 1
                rec |= {
                    "row": asdict(row),
                    "price_rule": rule,
                    "first_seen": seen,
                    "lag_s": (seen - order.last_recv).total_seconds(),
                    "lag_vs_ws_ts_s": seen.timestamp() - order.ts_ms / 1000,
                }
            elif outcome == "ambiguous":
                rec["candidates"] = [
                    asdict(r) | {"price_rule": price_rule(order, r)} for r in found
                ]
            elif now - order.last_recv >= self.give_up:
                # Evidence for "one order = several API rows": near rows summing to size.
                total = sum((r.size for r in near), Decimal(0))
                split = len(near) > 1 and size_close(order.size, total)
                rec |= {
                    "outcome": "unmatched",
                    "near_sum_matches_size": split,
                    "near": [asdict(r) for r in near[:10]],
                }
                if split:
                    self.counts["unmatched_near_sum_matches_size"] += 1
            else:
                still.append(key)
                continue
            self.decided.add(key)
            del self.groups[key], self.fill_ids[key]
            self.touched.update(found)
            self.counts[rec["outcome"]] += 1
            if order.multi_price:
                self.counts["multi_price_orders"] += 1
                self.counts[f"multi_price_{rec['outcome']}"] += 1
            self.decisions.append(rec)
            self._write("matches", rec)
        self.pending = still

    def summary(self) -> Json:
        n = len(self.decided) + len(self.pending)
        lags = [float(d["lag_s"]) for d in self.decisions if d["outcome"] == "matched"]
        indexing = [
            (seen - datetime.fromtimestamp(r.timestamp, UTC)).total_seconds()
            for r, seen in self.first_seen.items()
        ]
        per_fill: Counter[tuple[str, str]] = Counter(
            (r.transaction_hash, r.token_id) for r in self.first_seen if r.transaction_hash
        )
        rows_per_match: Counter[int] = Counter(
            per_fill[(d["row"]["transaction_hash"], d["row"]["token_id"])]
            for d in self.decisions
            if d["outcome"] == "matched" and d["row"]["transaction_hash"]
        )
        lo = self.ws_start.timestamp() if self.ws_start else 0.0
        hi = self.ws_end.timestamp() if self.ws_end else float("inf")
        in_run = [r for r in self.first_seen if lo <= r.timestamp <= hi]
        multi_pending = sum(1 for k in self.pending if to_order(self.groups[k]).multi_price)

        def pct(k: str) -> float | None:
            return round(100 * self.counts[k] / n, 2) if n else None

        return {
            "orders": n,
            "fills": self.fills,
            "multi_price_orders": self.counts["multi_price_orders"] + multi_pending,
            **{f"{k}_pct": pct(k) for k in ("matched", "ambiguous", "unmatched")},
            "counts": dict(self.counts) | {"pending_at_end": len(self.pending)},
            "lag_s": pcts(lags, (10, 50, 90, 99)),
            "api_indexing_delay_s": pcts(indexing, (10, 50, 90)),
            "api_rows_seen": len(self.first_seen),
            "api_rows_in_ws_window": len(in_run),
            "api_rows_never_matched": sum(1 for r in in_run if r not in self.touched),
            "api_rows_per_matched_order": {str(k): v for k, v in sorted(rows_per_match.items())},
            "ws_start": self.ws_start,
            "ws_end": self.ws_end,
        }

    def close(self) -> None:
        for fh in self._files.values():
            fh.close()


# -------------------------------------------------------------------------- Gamma


@dataclass(frozen=True)
class Market:
    condition_id: str
    tokens: list[str]
    label: str
    kickoff: datetime | None


def to_market(m: Json, label: str) -> Market | None:
    raw = m.get("clobTokenIds")
    ids: Any = json.loads(raw) if isinstance(raw, str) and raw else raw
    if m.get("closed") or not isinstance(ids, list) or not m.get("conditionId"):
        return None
    kick = None  # Gamma sends e.g. "2026-11-29 21:00:00+00"
    with contextlib.suppress(TypeError, ValueError):
        kick = datetime.fromisoformat(str(m.get("gameStartTime")))
        kick = kick if kick.tzinfo else kick.replace(tzinfo=UTC)
    return Market(str(m["conditionId"]), [str(t) for t in cast(list[Any], ids)], label, kick)


def gamma_get(client: httpx.Client, path: str, params: Any) -> Any:
    resp = client.get(GAMMA + path, params=params)
    resp.raise_for_status()
    return resp.json()


def pick_markets(client: httpx.Client, args: argparse.Namespace) -> list[Market]:
    if args.condition:
        ids = [c.strip() for c in args.condition.split(",") if c.strip()]
        query = [("condition_ids", c) for c in ids] + [("closed", "any"), ("limit", len(ids))]
        body = obj(gamma_get(client, "/markets/keyset", query)) or {}
        found = [to_market(m, str(m.get("slug"))) for m in objs(body.get("markets"))]
        return [m for m in found if m]
    now = utc_now()
    lo, hi = now - timedelta(hours=args.lookback_hours), now + timedelta(hours=args.horizon_hours)
    sports = objs(gamma_get(client, "/sports", None))
    tags = {str(r.get("sport")): r.get("primaryTagId") for r in sports}
    out: list[Market] = []
    for code in [s.strip() for s in args.sports.split(",") if s.strip()]:
        if tags.get(code) is None:
            print(f"  ! {code} not in /sports", file=sys.stderr)
            continue
        params: Json = {
            "tag_id": tags[code],
            "closed": "false",
            "limit": 100,
            "end_date_min": lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_date_max": hi.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        for _ in range(3):
            body = obj(gamma_get(client, "/events/keyset", params)) or {}
            for event in objs(body.get("events")):
                slug = str(event.get("slug") or "")
                if not re.match(rf"^{re.escape(code)}-.+-\d{{4}}-\d{{2}}-\d{{2}}$", slug):
                    continue  # companions ("-more-markets", ...) carry no moneyline
                for m in objs(event.get("markets")):
                    mk = to_market(m, slug) if m.get("sportsMarketType") == "moneyline" else None
                    if mk and mk.kickoff and lo <= mk.kickoff <= hi:
                        out.append(mk)
            cursor = body.get("next_cursor")
            if not isinstance(cursor, str) or not cursor:
                break
            params["after_cursor"] = cursor

    # In-play games first (most recent kickoff first), then the soonest upcoming.
    def rank(mk: Market) -> tuple[bool, float]:
        kick = mk.kickoff or now
        return kick > now, abs((kick - now).total_seconds())

    out.sort(key=rank)
    return out[: args.max_markets]


# ----------------------------------------------------------------------- Data API


class DataApi:
    """``/v2/trades`` with a token bucket (<= rate req/s) and one request at a time."""

    def __init__(self, client: httpx.AsyncClient, rate: float, counts: Counter[str]) -> None:
        self.client, self.rate, self.tokens, self.counts = client, rate, rate, counts
        self.last = time.monotonic()
        self.lock = asyncio.Lock()

    async def _acquire(self) -> None:
        while True:
            now = time.monotonic()
            self.tokens = min(self.rate, self.tokens + (now - self.last) * self.rate)
            self.last = now
            if self.tokens >= 1:
                self.tokens -= 1
                return
            await asyncio.sleep((1 - self.tokens) / self.rate)

    async def trades(self, params: dict[str, str]) -> Json | None:
        async with self.lock:
            for attempt in range(6):
                await self._acquire()
                self.counts["requests"] += 1
                try:
                    resp = await self.client.get(DATA_API + "/v2/trades", params=params)
                except httpx.HTTPError as exc:
                    self.counts["request_errors"] += 1
                    print(f"  ! /v2/trades {exc!r}", file=sys.stderr)
                    await asyncio.sleep(min(60, 2**attempt))
                    continue
                if resp.status_code == 429 or resp.status_code >= 500:
                    self.counts[f"http_{resp.status_code}"] += 1
                    wait = float(min(60, 2**attempt))
                    with contextlib.suppress(ValueError):
                        wait = max(0.0, float(resp.headers.get("Retry-After", wait)))
                    await asyncio.sleep(wait)
                    continue
                if resp.status_code != 200:
                    self.counts[f"http_{resp.status_code}"] += 1
                    print(f"  ! /v2/trades {resp.status_code} {resp.text[:200]}", file=sys.stderr)
                    return None
                with contextlib.suppress(ValueError):
                    return obj(resp.json(parse_float=Decimal))
                return None
        return None


async def poll_once(
    api: DataApi, tracker: Tracker, chunks: list[list[str]], newest: list[int], args: Any
) -> None:
    for k, chunk in enumerate(chunks):
        oldest = tracker.oldest_pending_s()
        cutoff = newest[k] - LATE_SLACK_S
        if oldest is not None:
            cutoff = min(cutoff, oldest - WINDOW_S - 2)
        params = {"condition": ",".join(chunk), "taker_only": "true", "limit": str(args.page_limit)}
        for page in range(args.max_pages):
            body = await api.trades(params)
            if body is None:
                break
            rows = [r for item in objs(body.get("data")) if (r := parse_api_row(item))]
            tracker.add_rows(rows, utc_now())
            newest[k] = max([newest[k], *(r.timestamp for r in rows)])
            cursor = (obj(body.get("pagination")) or {}).get("next_cursor")
            if not rows or not isinstance(cursor, str) or not cursor:
                break
            if min(r.timestamp for r in rows) < cutoff:
                break
            if page == args.max_pages - 1:
                tracker.counts["page_cap_hit"] += 1
            params["cursor"] = cursor


# ---------------------------------------------------------------------- WebSocket


async def pinger(ws: ClientConnection) -> None:
    while True:
        await asyncio.sleep(10)
        await ws.send("PING")


async def ws_loop(tokens: list[str], until: float, tracker: Tracker) -> None:
    backoff = 1.0
    tracker.ws_start = utc_now()
    while time.monotonic() < until:
        try:
            async with connect(
                WS_URL,
                ssl=SSL_CONTEXT,
                ping_interval=None,
                max_size=None,
                open_timeout=15,
                user_agent_header=USER_AGENT,
            ) as ws:
                tracker.counts["ws_connections"] += 1
                hello = {"assets_ids": tokens, "type": "market", "initial_dump": False}
                await ws.send(json.dumps(hello))
                ping = asyncio.create_task(pinger(ws))
                try:
                    while (left := until - time.monotonic()) > 0:
                        try:
                            msg = await asyncio.wait_for(ws.recv(), timeout=left)
                        except TimeoutError:
                            break
                        text = msg if isinstance(msg, str) else msg.decode()
                        for trade in parse_ws_trades(text, utc_now()):
                            tracker.add_ws(trade)
                finally:
                    ping.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await ping
                backoff = 1.0
        except (WebSocketException, OSError, TimeoutError) as exc:
            print(f"  ! WS {exc!r}; reconnecting in {backoff:.0f} s", file=sys.stderr)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)
    tracker.ws_end = utc_now()


async def run(args: Any, markets: list[Market], tracker: Tracker) -> None:
    conds = sorted({m.condition_id for m in markets})
    chunks = [conds[i : i + MAX_CONDITIONS] for i in range(0, len(conds), MAX_CONDITIONS)]
    tokens = sorted({t for m in markets for t in m.tokens})
    newest = [int(time.time())] * len(chunks)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    async with httpx.AsyncClient(headers=headers, timeout=30, verify=SSL_CONTEXT) as client:
        api = DataApi(client, MAX_RPS, tracker.counts)
        until = time.monotonic() + args.minutes * 60
        ws_task = asyncio.create_task(ws_loop(tokens, until, tracker))
        try:
            while not (ws_task.done() and not tracker.pending):
                started = time.monotonic()
                await poll_once(api, tracker, chunks, newest, args)
                tracker.resolve(utc_now())
                await asyncio.sleep(max(0.0, args.poll_seconds - (time.monotonic() - started)))
        finally:
            ws_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ws_task


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--sports", default="nba,nfl", help="comma-separated /sports codes")
    ap.add_argument("--condition", default="", help="condition ids, comma-separated")
    ap.add_argument("--lookback-hours", type=float, default=4, help="include games in play")
    ap.add_argument("--horizon-hours", type=float, default=6, help="include games this soon")
    ap.add_argument("--max-markets", type=int, default=20)
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--poll-seconds", type=float, default=3)
    ap.add_argument("--give-up-seconds", type=float, default=GIVE_UP_S)
    ap.add_argument("--page-limit", type=int, default=500, help="rows per /v2/trades page")
    ap.add_argument("--max-pages", type=int, default=10, help="pages per chunk per poll")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "spike" / "join_lag")
    return ap


def main() -> int:
    args = build_parser().parse_args()

    run_dir = args.out / utc_now().strftime("%Y%m%dT%H%M%SZ")
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    with httpx.Client(headers=headers, timeout=30, verify=SSL_CONTEXT) as client:
        markets = pick_markets(client, args)
    if not markets:
        print("No open markets found; nothing to do.", file=sys.stderr)
        return 1
    print(f"Output: {run_dir}\n{len(markets)} markets:")
    for m in markets:
        kick = m.kickoff.strftime("%Y-%m-%d %H:%MZ") if m.kickoff else "?"
        print(f"  {kick}  {m.label}  {m.condition_id}")

    tracker = Tracker(run_dir, args.give_up_seconds)
    print(f"Recording {args.minutes} min, then waiting up to {args.give_up_seconds} s for matches")
    try:
        asyncio.run(run(args, markets, tracker))
    except KeyboardInterrupt:
        print("Stopped early.")
    finally:
        tracker.close()
    summary = tracker.summary()
    for key, value in summary.items():
        print(f"{key:>30}: {dumps(value)}")
    summary |= {"args": vars(args), "markets": [asdict(m) for m in markets]}
    (run_dir / "summary.json").write_text(json.dumps(json.loads(dumps(summary)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
