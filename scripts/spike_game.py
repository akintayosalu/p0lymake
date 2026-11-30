"""Spike: everything about ONE game, plus its live order books. Operator-run, needs network.

A focused companion to ``spike_capture.py`` (which records whole leagues).
Research tool only: nothing under ``src/`` imports it, and tests never run it.

  1. Gamma (public): the game event by slug, plus its companion events (same
     ``gameId``). Prints game state (kickoff, live/score/period if present)
     and the game's markets with Gamma's prices.
  2. CLOB market WebSocket (public): subscribes to the chosen markets' tokens,
     prints each book (best levels first), then optionally streams top-of-book
     changes and trades for ``--watch`` seconds.

Public endpoints only: no credentials, no environment reads, no orders.
Raw responses and frames are saved under ``data/spike/game-<slug>-<UTC>/`` (git-ignored).

Examples:
  uv run python scripts/spike_game.py --list nba                 # find a game slug
  uv run python scripts/spike_game.py nfl-bal-hou-2026-11-29     # summary + moneyline books
  uv run python scripts/spike_game.py nba-lal-mem-2026-11-29 --books main --depth 3
  uv run python scripts/spike_game.py epl-ars-mac-2026-11-29 --watch 120
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import ssl
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

import certifi
import httpx
from websockets.asyncio.client import connect

GAMMA = "https://gamma-api.polymarket.com"
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
USER_AGENT = "polymake-spike/0.1"
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
MAIN_LINES = ("moneyline", "spreads", "totals")

Json = dict[str, Any]
Levels = dict[Decimal, Decimal]


# ----------------------------------------------------------------------- helpers


def repo_root() -> Path:
    root = Path(__file__).resolve().parents[1]
    if root.parent.name == "worktrees" and root.parent.parent.name == ".claude":
        return root.parents[2]
    return root


def obj(value: Any) -> Json | None:
    return cast(Json, value) if isinstance(value, dict) else None


def objs(value: Any) -> list[Json]:
    if not isinstance(value, list):
        return []
    return [cast(Json, e) for e in cast(list[Any], value) if isinstance(e, dict)]


def strs(value: Any) -> list[str]:
    if isinstance(value, str):
        with contextlib.suppress(json.JSONDecodeError):
            value = json.loads(value)
    if not isinstance(value, list):
        return []
    return [str(e) for e in cast(list[Any], value)]


def dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def parse_time(value: Any) -> datetime | None:
    """Accepts Gamma's ``2026-11-29 18:00:00+00`` and ISO ``...Z`` forms."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif re.search(r"[+-]\d{2}$", text):
        text += ":00"
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    return None


def fmt_time(dt: datetime | None) -> str:
    if dt is None:
        return "unknown"
    local = dt.astimezone()
    return f"{dt:%Y-%m-%d %H:%M} UTC ({local:%a %H:%M} local)"


def fmt_size(size: Decimal) -> str:
    return f"{size:,.0f}" if size >= 100 else f"{size:,.2f}"


def is_companion(slug: str) -> bool:
    return not re.search(r"-\d{4}-\d{2}-\d{2}$", slug)


class Saver:
    def __init__(self, run_dir: Path) -> None:
        self.dir = run_dir
        run_dir.mkdir(parents=True, exist_ok=True)

    def text(self, name: str, body: str) -> None:
        (self.dir / name).write_text(body, encoding="utf-8")


def gamma_get(client: httpx.Client, path: str, params: Json | None, saver: Saver, name: str) -> Any:
    resp = client.get(GAMMA + path, params=params)
    saver.text(name, resp.text)
    if resp.status_code != 200:
        print(f"! Gamma {resp.status_code} for {path} {params or ''}", file=sys.stderr)
        return None
    return resp.json()


# ------------------------------------------------------------------------- list


def list_games(client: httpx.Client, league: str, saver: Saver) -> int:
    sports = objs(gamma_get(client, "/sports", None, saver, "sports.json"))
    row = next((r for r in sports if r.get("sport") == league), None)
    if row is None:
        print(
            f"League code {league!r} not in /sports. "
            f"Known: {sorted(str(r.get('sport')) for r in sports)}"
        )
        return 1
    now = datetime.now(UTC)
    params: Json = {
        "tag_id": row["primaryTagId"],
        "closed": "false",
        "limit": 100,
        "end_date_min": f"{now - timedelta(hours=4):%Y-%m-%dT%H:%M:%SZ}",
        "end_date_max": f"{now + timedelta(days=7):%Y-%m-%dT%H:%M:%SZ}",
    }
    page = obj(gamma_get(client, "/events/keyset", params, saver, f"list_{league}.json")) or {}
    games: list[tuple[datetime | None, str, str]] = []
    for e in objs(page.get("events")):
        slug = str(e.get("slug") or "")
        if not slug or is_companion(slug):
            continue
        kick = min(
            (t for m in objs(e.get("markets")) if (t := parse_time(m.get("gameStartTime")))),
            default=parse_time(e.get("startTime")),
        )
        state = " LIVE" if e.get("live") else ""
        games.append((kick, slug, f"{e.get('title')}{state}"))
    games.sort(key=lambda g: g[0] or now)
    print(f"{league}: {len(games)} games (4 h ago to 7 days ahead)\n")
    for kick, slug, title in games:
        print(f"  {fmt_time(kick):<38} {slug:<40} {title}")
    return 0


# ------------------------------------------------------------------------- game


@dataclass(frozen=True)
class Outcome:
    token_id: str
    name: str
    gamma_price: str


@dataclass(frozen=True)
class Market:
    market_type: str
    label: str
    closed: bool
    accepting: bool
    volume: Decimal
    outcomes: tuple[Outcome, ...]
    delay: Any
    source: str


def market_label(m: Json) -> str:
    """ "Spread: Ravens (-1.5)" -> "Ravens (-1.5)"; "X vs. Y: O/U 24.5" -> "O/U 24.5"."""
    question = str(m.get("question") or m.get("groupItemTitle") or "")
    return question.rsplit(": ", 1)[-1]


def collect_markets(events: list[Json], include_all: bool) -> list[Market]:
    out: list[Market] = []
    seen: set[str] = set()
    for e in events:
        source = "companion" if is_companion(str(e.get("slug") or "")) else "main"
        for m in objs(e.get("markets")):
            mtype = str(m.get("sportsMarketType") or "none")
            if not include_all and mtype not in MAIN_LINES:
                continue
            cid = str(m.get("conditionId"))
            if cid in seen:
                continue
            seen.add(cid)
            ids, names, prices = (
                strs(m.get("clobTokenIds")),
                strs(m.get("outcomes")),
                strs(m.get("outcomePrices")),
            )
            outcomes = tuple(
                Outcome(
                    tid,
                    names[i] if i < len(names) else f"#{i}",
                    prices[i] if i < len(prices) else "?",
                )
                for i, tid in enumerate(ids)
            )
            out.append(
                Market(
                    market_type=mtype,
                    label=market_label(m),
                    closed=bool(m.get("closed")),
                    accepting=bool(m.get("acceptingOrders")),
                    volume=dec(m.get("volume")) or Decimal(0),
                    outcomes=outcomes,
                    delay=m.get("secondsDelay"),
                    source=source,
                )
            )
    rank = {t: i for i, t in enumerate(MAIN_LINES)}
    out.sort(key=lambda mk: (rank.get(mk.market_type, 9), -mk.volume))
    return out


def print_game(event: Json, markets: list[Market]) -> None:
    kick = min(
        (t for m in objs(event.get("markets")) if (t := parse_time(m.get("gameStartTime")))),
        default=parse_time(event.get("startTime")),
    )
    print(f"\n{event.get('title')}   [{event.get('slug')}]")
    print(f"  kickoff : {fmt_time(kick)}")
    state = [
        f"{k}={event[k]}"
        for k in ("live", "ended", "period", "elapsed", "score")
        if event.get(k) not in (None, "")
    ]
    print(f"  state   : {', '.join(state) or 'no live fields'}")
    print(
        f"  gameId  : {event.get('gameId')!r}   usId: {event.get('usId')!r}   "
        f"volume ${dec(event.get('volume')) or 0:,.0f}   "
        f"liquidity ${dec(event.get('liquidity')) or 0:,.0f}"
    )
    by_type: dict[str, int] = {}
    for mk in markets:
        by_type[mk.market_type] = by_type.get(mk.market_type, 0) + 1
    print(f"  markets : {len(markets)} shown {dict(by_type)}\n")
    print(
        f"  {'type':<10} {'line':<22} {'status':<10} {'delay':>5} {'volume':>12}  "
        "outcomes (Gamma price)"
    )
    for mk in markets:
        status = "closed" if mk.closed else ("open" if mk.accepting else "paused")
        outs = "  ".join(f"{o.name} {o.gamma_price}" for o in mk.outcomes)
        delay = "" if mk.delay in (None, "") else str(mk.delay)
        print(
            f"  {mk.market_type:<10} {mk.label[:22]:<22} {status:<10} {delay:>5} "
            f"${mk.volume:>11,.0f}  {outs}"
        )


# ------------------------------------------------------------------------ books


@dataclass
class Book:
    bids: Levels = field(default_factory=dict[Decimal, Decimal])
    asks: Levels = field(default_factory=dict[Decimal, Decimal])
    ready: bool = False

    def top(self) -> tuple[tuple[Decimal, Decimal] | None, tuple[Decimal, Decimal] | None]:
        bid = max(self.bids.items(), default=None)
        ask = min(self.asks.items(), default=None)
        return bid, ask


def levels(raw: Any) -> Levels:
    out: Levels = {}
    for lvl in objs(raw):
        p, s = dec(lvl.get("price")), dec(lvl.get("size"))
        if p is not None and s is not None and s != 0:
            out[p] = s
    return out


def print_book(name: str, label: str, book: Book, depth: int) -> None:
    bids = sorted(book.bids.items(), reverse=True)[:depth]
    asks = sorted(book.asks.items())[:depth]
    (bb, ba) = book.top()
    spread = f"{ba[0] - bb[0]:.3f}" if bb and ba else "n/a"
    print(f"\n  {name}  ({label})   spread {spread}")
    print(f"    {'bid size':>12} {'bid':>6} | {'ask':<6} {'ask size':<12}")
    for i in range(max(len(bids), len(asks), 1)):
        b = f"{fmt_size(bids[i][1]):>12} {bids[i][0]:>6}" if i < len(bids) else f"{'':>12} {'':>6}"
        a = f"{asks[i][0]:<6} {fmt_size(asks[i][1]):<12}" if i < len(asks) else ""
        print(f"    {b} | {a}")


def top_line(book: Book) -> str:
    bb, ba = book.top()
    b = f"{bb[0]} x {fmt_size(bb[1])}" if bb else "-"
    a = f"{ba[0]} x {fmt_size(ba[1])}" if ba else "-"
    return f"bid {b:<18} ask {a}"


async def stream_books(
    tokens: dict[str, tuple[str, str]], depth: int, watch: float, saver: Saver
) -> None:
    books = {t: Book() for t in tokens}
    log = (saver.dir / "ws.jsonl").open("w", encoding="utf-8", buffering=1)
    last_top: dict[str, str] = {}

    def record(direction: str, data: str) -> None:
        log.write(json.dumps({"recv_ns": time.time_ns(), "dir": direction, "data": data}) + "\n")

    async with connect(
        WS_URL, ssl=SSL_CONTEXT, ping_interval=None, max_size=None, open_timeout=15
    ) as ws:
        hello = json.dumps({"assets_ids": list(tokens), "type": "market"})
        await ws.send(hello)
        record("sent", hello)
        snapshot_deadline = time.monotonic() + 15
        end = time.monotonic() + 15 + watch
        next_ping = time.monotonic() + 10
        printed_snapshots = False
        while True:
            now = time.monotonic()
            if not printed_snapshots and (
                all(b.ready for b in books.values()) or now > snapshot_deadline
            ):
                printed_snapshots = True
                missing = [tokens[t][0] for t, b in books.items() if not b.ready]
                print(f"\nOrder books (best {depth} levels each side):")
                for tid, (name, label) in tokens.items():
                    if books[tid].ready:
                        print_book(name, label, books[tid], depth)
                        last_top[tid] = top_line(books[tid])
                if missing:
                    print(f"\n  ! no snapshot within 15 s for: {missing}")
                if watch <= 0:
                    break
                print(
                    f"\nWatching for {watch:.0f} s: top-of-book changes and trades (Ctrl+C stops)\n"
                )
                end = now + watch
            if printed_snapshots and now >= end:
                break
            if now >= next_ping:
                await ws.send("PING")
                next_ping = now + 10
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1)
            except TimeoutError:
                continue
            text = raw if isinstance(raw, str) else raw.decode()
            record("recv", text)
            if text.strip().upper() == "PONG":
                continue
            payload = json.loads(text)
            msgs = objs(payload) if isinstance(payload, list) else [m for m in [obj(payload)] if m]
            for msg in msgs:
                handle(msg, tokens, books, last_top, printed_snapshots)
    log.close()


def handle(
    msg: Json,
    tokens: dict[str, tuple[str, str]],
    books: dict[str, Book],
    last_top: dict[str, str],
    live_print: bool,
) -> None:
    etype = msg.get("event_type")
    stamp = datetime.now(UTC).astimezone().strftime("%H:%M:%S")
    changed: set[str] = set()
    if etype == "book":
        tid = str(msg.get("asset_id"))
        if tid in books:
            books[tid] = Book(levels(msg.get("bids")), levels(msg.get("asks")), ready=True)
            changed.add(tid)
    elif etype == "price_change":
        for c in objs(msg.get("price_changes")):
            tid = str(c.get("asset_id"))
            book = books.get(tid)
            price, size = dec(c.get("price")), dec(c.get("size"))
            if book is None or price is None or size is None:
                continue
            side = book.bids if str(c.get("side")).upper() == "BUY" else book.asks
            if size == 0:
                side.pop(price, None)
            else:
                side[price] = size  # size is the new total at this price (Q6, spike 2026-11-29)
            changed.add(tid)
    elif etype == "last_trade_price" and live_print:
        tid = str(msg.get("asset_id"))
        if tid in tokens:
            name, label = tokens[tid]
            size = dec(msg.get("size")) or Decimal(0)
            print(
                f"  {stamp}  TRADE  {name:<10} {label[:18]:<18} "
                f"{msg.get('side')} {msg.get('price')} x {fmt_size(size)}"
            )
    elif etype == "tick_size_change" and live_print:
        print(
            f"  {stamp}  TICK   {msg.get('asset_id')} "
            f"{msg.get('old_tick_size')} -> {msg.get('new_tick_size')}"
        )
    if live_print:
        for tid in changed:
            line = top_line(books[tid])
            if last_top.get(tid) != line:
                last_top[tid] = line
                name, label = tokens[tid]
                print(f"  {stamp}  BOOK   {name:<10} {label[:18]:<18} {line}")


# ------------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("slug", nargs="?", help="game event slug, e.g. nfl-bal-hou-2026-11-29")
    ap.add_argument(
        "--list",
        metavar="LEAGUE",
        help="list upcoming games for a /sports code (nba, nfl, epl, ...)",
    )
    ap.add_argument(
        "--books",
        choices=("moneyline", "main", "none"),
        default="moneyline",
        help="markets that get order books: moneyline (default), main (+spreads, totals), none",
    )
    ap.add_argument(
        "--all-markets", action="store_true", help="list every market type, not just main lines"
    )
    ap.add_argument("--depth", type=int, default=5, help="book levels per side to print")
    ap.add_argument(
        "--watch", type=float, default=0, help="seconds to stream live changes after the snapshot"
    )
    ap.add_argument(
        "--max-books", type=int, default=20, help="cap on markets whose books are fetched"
    )
    args = ap.parse_args()

    if not args.slug and not args.list:
        ap.print_help()
        return 2

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    name = f"list-{args.list}" if args.list else f"game-{args.slug}"
    saver = Saver(repo_root() / "data" / "spike" / f"{name}-{stamp}")
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    with httpx.Client(headers=headers, timeout=20) as client:
        if args.list:
            return list_games(client, args.list, saver)
        event = obj(gamma_get(client, f"/events/slug/{args.slug}", None, saver, "event.json"))
        if event is None:
            print(f"No event with slug {args.slug!r}. Try --list <league> to find one.")
            return 1
        events = [event]
        game_id = event.get("gameId")
        if game_id is not None:
            page = obj(
                gamma_get(
                    client,
                    "/events/keyset",
                    {"game_id": game_id, "limit": 50},
                    saver,
                    "companions.json",
                )
            )
            events += [
                e for e in objs((page or {}).get("events")) if e.get("slug") != event.get("slug")
            ]

    markets = collect_markets(events, args.all_markets)
    print_game(event, markets)
    print(f"\n  raw Gamma responses saved to {saver.dir}")

    if args.books == "none":
        return 0
    wanted = ("moneyline",) if args.books == "moneyline" else MAIN_LINES
    chosen = [m for m in markets if m.market_type in wanted and not m.closed][: args.max_books]
    if not chosen:
        print("\nNo open markets to fetch books for.")
        return 0
    tokens: dict[str, tuple[str, str]] = {}
    for mk in chosen:
        for o in mk.outcomes:
            tokens[o.token_id] = (o.name, f"{mk.market_type} {mk.label}".strip())
    print(f"\nFetching books for {len(chosen)} market(s), {len(tokens)} tokens ...")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(stream_books(tokens, args.depth, args.watch, saver))
    print(f"\nDone. Frames saved to {saver.dir / 'ws.jsonl'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
