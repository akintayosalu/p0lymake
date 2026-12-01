"""Spike run 2: settle the facts the first capture could not. Operator-run, needs network.

Research tool only (discovery CF19 / OD15 and the market-data plan's run-2 checklist).
Nothing under ``src/`` imports it; tests never run it. Public endpoints only: no
credentials, no environment reads, no orders, generic User-Agent.

Every subcommand writes raw responses / frames plus a ``summary.json`` under
``data/spike/run2-<command>-<UTC>/`` (git-ignored) and prints the summary.

Discovery facts (Gamma, quick, a few dozen requests):
  gamma-id      F-ID: fetch markets by id via /markets/keyset (and legacy /markets
                for comparison) with closed=any: open ids, closed ids, an unknown id,
                and 101 ids. Records status, envelope keys and returned ids.
  gamma-v2      F-V2: league listings with version=v2 only. Do v2 sports markets exist?
  gamma-watch   F-AO / F-RES / kickoff changes: re-capture given game events every
                --every seconds for --hours hours (run across kickoff and settlement).

Market-data facts (CLOB WebSocket):
  ws-limits     W-LIMIT: one connection subscribing 250, 500, 1000 tokens; then
                5 / 10 / 20 parallel connections. Did every token get a book?
  ws-one        W-ONE: subscribe only the first token of each market of a game;
                do the other tokens' price changes / trades still arrive?
  ws-resub      W-RESUB: re-subscribe an already-subscribed token (book again?),
                unsubscribe one token (do its frames stop?).
  ws-custom     W-CUSTOM: custom features OFF; are tick_size_change frames still sent?
  ws-idle       W-IDLE: stop sending PING; when / how does the server close?
  ws-slow       W-SLOW: stop reading for 60 s, then resume; what arrives, does it survive?
  ws-record     W-CLEAR / W-RATE / W-RESOLVED: record every main-line token of the
                given games for --minutes (run across kickoff or settlement).

Examples:
  uv run python scripts/spike_run2.py gamma-id
  uv run python scripts/spike_run2.py gamma-v2
  uv run python scripts/spike_run2.py gamma-watch nba-lal-mem-2026-12-01 --hours 6
  uv run python scripts/spike_run2.py ws-limits
  uv run python scripts/spike_run2.py ws-one nfl-kc-la-2026-12-04
  uv run python scripts/spike_run2.py ws-record nfl-kc-la-2026-12-04 --minutes 40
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
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import certifi
import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

GAMMA = "https://gamma-api.polymarket.com"
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
USER_AGENT = "polymake-spike/0.2"
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
LEAGUES = ("nba", "nfl", "epl", "lal", "bun", "sea", "fl1", "ucl")
MAIN_LINES = ("moneyline", "spreads", "totals")

Json = dict[str, Any]


# --------------------------------------------------------------------- helpers


def repo_root() -> Path:
    root = Path(__file__).resolve().parents[1]
    if root.parent.name == "worktrees" and root.parent.parent.name == ".claude":
        return root.parents[2]
    return root


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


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


def is_companion(slug: str) -> bool:
    return not re.search(r"-\d{4}-\d{2}-\d{2}$", slug)


class Run:
    """One run directory: raw files, a request log and a summary."""

    def __init__(self, command: str) -> None:
        stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
        self.dir = repo_root() / "data" / "spike" / f"run2-{command}-{stamp}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.summary: Json = {"command": command, "started_at": iso(utc_now())}
        self.requests: list[Json] = []
        self._n = 0

    def save(self, name: str, text: str) -> str:
        self._n += 1
        fname = f"{self._n:03d}_{re.sub(r'[^A-Za-z0-9._-]+', '_', name)[:80]}"
        (self.dir / fname).write_text(text, encoding="utf-8")
        return fname

    def finish(self) -> None:
        self.summary["finished_at"] = iso(utc_now())
        self.summary["requests"] = self.requests
        text = json.dumps(self.summary, indent=2, default=str)
        (self.dir / "summary.json").write_text(text, encoding="utf-8")
        brief = {k: v for k, v in self.summary.items() if k != "requests"}
        print(json.dumps(brief, indent=2, default=str))
        print(f"\nSaved to {self.dir}")


def gamma_client() -> httpx.Client:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    return httpx.Client(headers=headers, timeout=20)


def gamma_get(
    client: httpx.Client, run: Run, path: str, params: list[tuple[str, str]], label: str
) -> tuple[int, Any]:
    """GET once; save the body; log status and size. Returns (status, parsed JSON or None)."""
    try:
        resp = client.get(GAMMA + path, params=cast(Any, params))
    except httpx.HTTPError as exc:
        run.requests.append({"label": label, "path": path, "error": repr(exc)})
        return 0, None
    fname = run.save(label, resp.text)
    body: Any = None
    with contextlib.suppress(json.JSONDecodeError):
        body = resp.json()
    run.requests.append(
        {
            "label": label,
            "path": path,
            "params": params[:6] + ([("...", f"{len(params)} params")] if len(params) > 6 else []),
            "status": resp.status_code,
            "bytes": len(resp.content),
            "saved_as": fname,
        }
    )
    return resp.status_code, body


def envelope(body: Any) -> Json:
    """Describe a response shape: top-level type, keys, list length, cursor."""
    if isinstance(body, list):
        return {"type": "list", "len": len(cast(list[Any], body))}
    page = obj(body)
    if page is None:
        return {"type": type(body).__name__}
    lists = {k: len(cast(list[Any], v)) for k, v in page.items() if isinstance(v, list)}
    return {
        "type": "object",
        "keys": sorted(page),
        "list_lengths": lists,
        "next_cursor_present": "next_cursor" in page,
    }


def items_of(body: Any) -> list[Json]:
    if isinstance(body, list):
        return objs(body)
    page = obj(body) or {}
    for key in ("markets", "data", "events"):
        if isinstance(page.get(key), list):
            return objs(page[key])
    return []


def sports_tags(client: httpx.Client, run: Run) -> dict[str, int]:
    _, body = gamma_get(client, run, "/sports", [], "sports")
    tags: dict[str, int] = {}
    for row in objs(body):
        code, tag = row.get("sport"), row.get("primaryTagId")
        if isinstance(code, str) and isinstance(tag, int):
            tags.setdefault(code, tag)
    return tags


def league_events(
    client: httpx.Client, run: Run, tag: int, *, closed: str, hours_back: float, hours_fwd: float
) -> list[Json]:
    now = utc_now()
    params = [
        ("tag_id", str(tag)),
        ("closed", closed),
        ("limit", "50"),
        ("end_date_min", iso(now - timedelta(hours=hours_back))),
        ("end_date_max", iso(now + timedelta(hours=hours_fwd))),
    ]
    _, body = gamma_get(client, run, "/events/keyset", params, f"events_tag{tag}_closed{closed}")
    return items_of(body)


def game_markets(events: list[Json]) -> list[Json]:
    return [
        m
        for e in events
        if not is_companion(str(e.get("slug") or ""))
        for m in objs(e.get("markets"))
        if m.get("sportsMarketType") in MAIN_LINES
    ]


# ----------------------------------------------------------------- gamma-id


def cmd_gamma_id(args: argparse.Namespace) -> None:
    run = Run("gamma-id")
    with gamma_client() as client:
        tags = sports_tags(client, run)
        open_ids: list[str] = []
        closed_ids: list[str] = []
        for code in ("nba", "nfl", "epl"):
            if code not in tags:
                continue
            open_ids += [
                str(m["id"])
                for m in game_markets(
                    league_events(
                        client, run, tags[code], closed="false", hours_back=4, hours_fwd=72
                    )
                )
                if m.get("id")
            ][:3]
            closed_ids += [
                str(m["id"])
                for m in game_markets(
                    league_events(
                        client, run, tags[code], closed="true", hours_back=72, hours_fwd=0
                    )
                )
                if m.get("id")
            ][:3]
        run.summary["open_ids"] = open_ids
        run.summary["closed_ids"] = closed_ids
        unknown = "999999999999"
        sample = open_ids[:3] + closed_ids[:3] + [unknown]
        results: Json = {}
        for path in ("/markets/keyset", "/markets"):
            for form, params in (
                ("repeated_id", [("id", i) for i in sample] + [("closed", "any")]),
                ("comma_id", [("id", ",".join(sample)), ("closed", "any")]),
                ("repeated_id_no_closed", [("id", i) for i in sample]),
            ):
                params = [*params, ("limit", str(len(sample)))]
                status, body = gamma_get(client, run, path, params, f"{path}_{form}")
                got = [str(m.get("id")) for m in items_of(body)]
                results[f"{path} {form}"] = {
                    "status": status,
                    "envelope": envelope(body),
                    "returned_ids": got,
                    "missing": [i for i in sample if i not in got],
                    "closed_returned": [
                        str(m.get("id")) for m in items_of(body) if m.get("closed")
                    ],
                }
        # 101 ids (the documented per-filter cap is 100).
        many = (open_ids + closed_ids) * 30
        params = [("id", i) for i in many[:101]] + [("closed", "any"), ("limit", "101")]
        status, body = gamma_get(client, run, "/markets/keyset", params, "keyset_101_ids")
        results["/markets/keyset 101 ids"] = {"status": status, "envelope": envelope(body)}
        # Does a 100-id request page? Use limit smaller than the id count.
        params = [("id", i) for i in sample] + [("closed", "any"), ("limit", "2")]
        status, body = gamma_get(client, run, "/markets/keyset", params, "keyset_limit_2")
        results["/markets/keyset ids with limit=2"] = {
            "status": status,
            "envelope": envelope(body),
            "returned": len(items_of(body)),
        }
        run.summary["results"] = results
    run.finish()


# ----------------------------------------------------------------- gamma-v2


def cmd_gamma_v2(args: argparse.Namespace) -> None:
    run = Run("gamma-v2")
    now = utc_now()
    found: Json = {}
    with gamma_client() as client:
        tags = sports_tags(client, run)
        for code in LEAGUES:
            if code not in tags:
                continue
            for closed in ("false", "true"):
                params = [
                    ("tag_id", str(tags[code])),
                    ("closed", closed),
                    ("limit", "50"),
                    ("version", "v2"),
                    ("end_date_min", iso(now - timedelta(days=7))),
                    ("end_date_max", iso(now + timedelta(days=7))),
                ]
                status, body = gamma_get(
                    client, run, "/events/keyset", params, f"v2_{code}_{closed}"
                )
                events = items_of(body)
                versions = Counter(
                    str(m.get("version")) for e in events for m in objs(e.get("markets"))
                )
                found[f"{code} closed={closed}"] = {
                    "status": status,
                    "events": len(events),
                    "market_versions": dict(versions),
                    "sample_slugs": [str(e.get("slug")) for e in events[:3]],
                }
    run.summary["v2_listings"] = found
    run.finish()


# -------------------------------------------------------------- gamma-watch


def cmd_gamma_watch(args: argparse.Namespace) -> None:
    run = Run("gamma-watch")
    run.summary["slugs"] = args.slugs
    timeline: list[Json] = []
    end = time.monotonic() + args.hours * 3600
    with gamma_client() as client:
        try:
            while True:
                for slug in args.slugs:
                    status, body = gamma_get(
                        client, run, f"/events/slug/{slug}", [], f"event_{slug}"
                    )
                    event = obj(body) or {}
                    for m in objs(event.get("markets")):
                        if m.get("sportsMarketType") not in MAIN_LINES:
                            continue
                        timeline.append(
                            {
                                "at": iso(utc_now()),
                                "slug": slug,
                                "status": status,
                                "market": m.get("id"),
                                "type": m.get("sportsMarketType"),
                                "question": m.get("question"),
                                "gameStartTime": m.get("gameStartTime"),
                                "acceptingOrders": m.get("acceptingOrders"),
                                "active": m.get("active"),
                                "closed": m.get("closed"),
                                "archived": m.get("archived"),
                                "outcomePrices": m.get("outcomePrices"),
                                "umaResolutionStatus": m.get("umaResolutionStatus"),
                                "event_live": event.get("live"),
                                "event_ended": event.get("ended"),
                                "period": event.get("period"),
                                "score": event.get("score"),
                            }
                        )
                print(f"{iso(utc_now())}: captured {len(args.slugs)} events")
                run.summary["timeline"] = timeline
                (run.dir / "timeline.json").write_text(json.dumps(timeline, indent=1), "utf-8")
                if time.monotonic() + args.every > end:
                    break
                time.sleep(args.every)
        except KeyboardInterrupt:
            print("Stopped early; data kept.")
    run.summary["timeline_rows"] = len(timeline)
    run.summary.pop("timeline", None)
    run.finish()


# ------------------------------------------------------------- WebSocket base


def game_tokens(slugs: list[str], run: Run, *, first_only: bool = False) -> list[Json]:
    """Main-line tokens of the given games (main event + companions)."""
    tokens: list[Json] = []
    with gamma_client() as client:
        for slug in slugs:
            _, body = gamma_get(client, run, f"/events/slug/{slug}", [], f"event_{slug}")
            event = obj(body) or {}
            events = [event]
            gid = event.get("gameId")
            if gid is not None:
                _, comp = gamma_get(
                    client,
                    run,
                    "/events/keyset",
                    [("game_id", str(gid)), ("limit", "50")],
                    f"companions_{slug}",
                )
                events += [e for e in items_of(comp) if e.get("slug") != slug]
            for e in events:
                for m in objs(e.get("markets")):
                    if m.get("sportsMarketType") not in MAIN_LINES or m.get("closed"):
                        continue
                    ids, names = strs(m.get("clobTokenIds")), strs(m.get("outcomes"))
                    for i, tid in enumerate(ids[:1] if first_only else ids):
                        tokens.append(
                            {
                                "token": tid,
                                "slug": slug,
                                "market": m.get("id"),
                                "type": m.get("sportsMarketType"),
                                "outcome": names[i] if i < len(names) else "",
                                "pair": ids,
                            }
                        )
    return tokens


def liquid_tokens(n: int, run: Run) -> list[str]:
    """Up to n main-line tokens from open games across the leagues (for limit tests)."""
    out: list[str] = []
    with gamma_client() as client:
        tags = sports_tags(client, run)
        for code in LEAGUES:
            if code not in tags:
                continue
            for m in game_markets(
                league_events(client, run, tags[code], closed="false", hours_back=4, hours_fwd=168)
            ):
                out += strs(m.get("clobTokenIds"))
                if len(out) >= n:
                    return out[:n]
    return out


class Recorder:
    def __init__(self, path: Path) -> None:
        self._fh = path.open("a", encoding="utf-8", buffering=1)

    def write(self, conn: int, direction: str, data: str) -> None:
        rec = {"recv_ns": time.time_ns(), "conn": conn, "dir": direction, "data": data}
        self._fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def close(self) -> None:
        self._fh.close()


def messages(text: str) -> list[Json]:
    if text.strip().upper() == "PONG":
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return []
    return objs(payload) if isinstance(payload, list) else [m for m in [obj(payload)] if m]


def token_ids_in(msg: Json) -> list[str]:
    if msg.get("event_type") == "price_change":
        return [str(c.get("asset_id")) for c in objs(msg.get("price_changes"))]
    return [str(msg["asset_id"])] if msg.get("asset_id") else []


async def ws_open(conn: int, rec: Recorder) -> ClientConnection:
    ws = await connect(WS_URL, ssl=SSL_CONTEXT, ping_interval=None, max_size=None, open_timeout=15)
    rec.write(conn, "event", "open")
    return ws


async def send(ws: ClientConnection, conn: int, rec: Recorder, payload: Json | str) -> None:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    await ws.send(text)
    rec.write(conn, "sent", text if len(text) < 2000 else text[:2000] + "...")


async def read_for(
    ws: ClientConnection, conn: int, rec: Recorder, seconds: float, *, ping: bool = True
) -> tuple[Counter[str], Counter[str], str | None]:
    """Read frames for `seconds`. Returns (types, per-token counts by 'type:token'), close info."""
    types: Counter[str] = Counter()
    per_token: Counter[str] = Counter()
    end = time.monotonic() + seconds
    next_ping = time.monotonic() + 10
    while (left := end - time.monotonic()) > 0:
        if ping and time.monotonic() >= next_ping:
            await send(ws, conn, rec, "PING")
            next_ping = time.monotonic() + 10
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=min(left, 1.0))
        except TimeoutError:
            continue
        except ConnectionClosed as exc:
            info = f"closed code={exc.code} reason={exc.reason!r}"
            rec.write(conn, "event", info)
            return types, per_token, info
        text = raw if isinstance(raw, str) else raw.decode()
        rec.write(conn, "recv", text)
        if text.strip().upper() == "PONG":
            types["PONG"] += 1
        for msg in messages(text):
            et = str(msg.get("event_type"))
            types[et] += 1
            for tid in token_ids_in(msg):
                per_token[f"{et}:{tid}"] += 1
    return types, per_token, None


def books_for(per_token: Counter[str], tokens: list[str]) -> Json:
    got = {t for t in tokens if per_token.get(f"book:{t}")}
    return {"subscribed": len(tokens), "got_book": len(got), "missing": len(tokens) - len(got)}


# ---------------------------------------------------------------- ws commands


def cmd_ws_limits(args: argparse.Namespace) -> None:
    run = Run("ws-limits")
    tokens = liquid_tokens(1000, run)
    run.summary["tokens_available"] = len(tokens)
    rec = Recorder(run.dir / "ws.jsonl")

    async def one_connection(conn: int, toks: list[str], per_frame: int, seconds: float) -> Json:
        try:
            ws = await ws_open(conn, rec)
        except Exception as exc:
            return {"error": repr(exc)}
        try:
            first, rest = toks[:per_frame], toks[per_frame:]
            await send(
                ws,
                conn,
                rec,
                {"assets_ids": first, "type": "market", "custom_feature_enabled": True},
            )
            for i in range(0, len(rest), per_frame):
                await send(
                    ws, conn, rec, {"assets_ids": rest[i : i + per_frame], "operation": "subscribe"}
                )
            types, per_token, closed = await read_for(ws, conn, rec, seconds)
            return {**books_for(per_token, toks), "types": dict(types), "closed": closed}
        finally:
            await ws.close()

    async def main() -> None:
        results: Json = {}
        conn = 0
        for n in (250, 500, 1000):
            if len(tokens) < n:
                results[f"single_{n}"] = "skipped: not enough tokens"
                continue
            conn += 1
            print(f"one connection, {n} tokens ...")
            results[f"single_{n}_frames_of_100"] = await one_connection(conn, tokens[:n], 100, 45)
        conn += 1
        print("one opening frame with 250 ids ...")
        results["single_250_one_frame"] = await one_connection(conn, tokens[:250], 250, 30)
        for k in (5, 10, 20):
            print(f"{k} parallel connections x 50 tokens ...")
            chunk = [tokens[(i * 50) % max(len(tokens), 1) :][:50] for i in range(k)]
            outs = await asyncio.gather(
                *(one_connection(conn + 1 + i, chunk[i], 50, 30) for i in range(k)),
                return_exceptions=True,
            )
            conn += k
            results[f"parallel_{k}"] = [o if isinstance(o, dict) else repr(o) for o in outs]
        run.summary["results"] = results

    try:
        asyncio.run(main())
    finally:
        rec.close()
    run.finish()


def cmd_ws_one(args: argparse.Namespace) -> None:
    run = Run("ws-one")
    allt = game_tokens(args.slugs, run)
    first = [t for t in allt if t["token"] == t["pair"][0]][: args.max_markets]
    subscribed = [str(t["token"]) for t in first]
    others = {str(p) for t in first for p in t["pair"] if p != t["token"]}
    rec = Recorder(run.dir / "ws.jsonl")

    async def main() -> None:
        ws = await ws_open(1, rec)
        try:
            await send(
                ws,
                1,
                rec,
                {"assets_ids": subscribed, "type": "market", "custom_feature_enabled": True},
            )
            types, per_token, closed = await read_for(ws, 1, rec, args.minutes * 60)
        finally:
            await ws.close()
        other_hits = {k: v for k, v in per_token.items() if k.split(":", 1)[1] in others}
        by_type: Counter[str] = Counter()
        for key, count in other_hits.items():
            by_type[key.split(":", 1)[0]] += count
        run.summary.update(
            {
                "subscribed_first_tokens": len(subscribed),
                "types": dict(types),
                "frames_mentioning_unsubscribed_pair_tokens": sum(other_hits.values()),
                "by_type_for_pair_tokens": dict(by_type),
                "closed": closed,
                "answer": "W-ONE: other token's entries DO arrive"
                if other_hits
                else "W-ONE: other token's entries do NOT arrive",
            }
        )

    try:
        asyncio.run(main())
    finally:
        rec.close()
    run.finish()


def cmd_ws_resub(args: argparse.Namespace) -> None:
    run = Run("ws-resub")
    toks = [str(t["token"]) for t in game_tokens(args.slugs, run)][:20]
    rec = Recorder(run.dir / "ws.jsonl")

    async def main() -> None:
        ws = await ws_open(1, rec)
        try:
            await send(
                ws, 1, rec, {"assets_ids": toks, "type": "market", "custom_feature_enabled": True}
            )
            _, base, _ = await read_for(ws, 1, rec, 20)
            target, victim = toks[0], toks[1]
            await send(ws, 1, rec, {"assets_ids": [target], "operation": "subscribe"})
            _, after_resub, _ = await read_for(ws, 1, rec, 15)
            await send(ws, 1, rec, {"assets_ids": [victim], "operation": "unsubscribe"})
            _, after_unsub, closed = await read_for(ws, 1, rec, 120)
        finally:
            await ws.close()
        run.summary.update(
            {
                "initial_books": books_for(base, toks),
                "resubscribe_gives_new_book": bool(after_resub.get(f"book:{target}")),
                "frames_for_unsubscribed_token_after_unsubscribe": sum(
                    v for k, v in after_unsub.items() if k.endswith(f":{victim}")
                ),
                "frames_for_others_after_unsubscribe": sum(
                    v for k, v in after_unsub.items() if not k.endswith(f":{victim}")
                ),
                "closed": closed,
            }
        )

    try:
        asyncio.run(main())
    finally:
        rec.close()
    run.finish()


def cmd_ws_custom(args: argparse.Namespace) -> None:
    run = Run("ws-custom")
    toks = liquid_tokens(args.tokens, run)
    rec = Recorder(run.dir / "ws.jsonl")

    async def main() -> None:
        ws = await ws_open(1, rec)
        try:
            await send(ws, 1, rec, {"assets_ids": toks[:100], "type": "market"})
            for i in range(100, len(toks), 100):
                await send(ws, 1, rec, {"assets_ids": toks[i : i + 100], "operation": "subscribe"})
            types, _, closed = await read_for(ws, 1, rec, args.minutes * 60)
        finally:
            await ws.close()
        run.summary.update(
            {
                "custom_features": False,
                "tokens": len(toks),
                "types": dict(types),
                "tick_size_change_seen": types.get("tick_size_change", 0),
                "closed": closed,
            }
        )

    try:
        asyncio.run(main())
    finally:
        rec.close()
    run.finish()


def cmd_ws_idle(args: argparse.Namespace) -> None:
    run = Run("ws-idle")
    toks = liquid_tokens(20, run)
    rec = Recorder(run.dir / "ws.jsonl")

    async def main() -> None:
        ws = await ws_open(1, rec)
        started = time.monotonic()
        try:
            await send(ws, 1, rec, {"assets_ids": toks, "type": "market"})
            types, _, closed = await read_for(ws, 1, rec, args.seconds, ping=False)
        finally:
            await ws.close()
        elapsed = round(time.monotonic() - started)
        run.summary.update(
            {
                "pings_sent": 0,
                "listened_s": round(time.monotonic() - started, 1),
                "server_closed": closed,
                "types": dict(types),
                "answer": f"W-IDLE: server closed after ~{elapsed} s: {closed}"
                if closed
                else f"W-IDLE: no close within {args.seconds} s without PING",
            }
        )

    try:
        asyncio.run(main())
    finally:
        rec.close()
    run.finish()


def cmd_ws_slow(args: argparse.Namespace) -> None:
    run = Run("ws-slow")
    toks = liquid_tokens(100, run)
    rec = Recorder(run.dir / "ws.jsonl")

    async def main() -> None:
        ws = await ws_open(1, rec)
        try:
            await send(
                ws, 1, rec, {"assets_ids": toks, "type": "market", "custom_feature_enabled": True}
            )
            before, _, _ = await read_for(ws, 1, rec, 20)
            rec.write(1, "event", f"pause reading {args.pause}s (still pinging)")
            pause_end = time.monotonic() + args.pause
            while time.monotonic() < pause_end:
                await asyncio.sleep(10)
                with contextlib.suppress(ConnectionClosed):
                    await send(ws, 1, rec, "PING")
            rec.write(1, "event", "resume reading")
            after, per_token, closed = await read_for(ws, 1, rec, 60)
        finally:
            await ws.close()
        run.summary.update(
            {
                "types_before": dict(before),
                "types_after_resume": dict(after),
                "books_after_resume": books_for(per_token, toks),
                "closed": closed,
                "survived": closed is None,
            }
        )

    try:
        asyncio.run(main())
    finally:
        rec.close()
    run.finish()


def cmd_ws_record(args: argparse.Namespace) -> None:
    run = Run("ws-record")
    toks = game_tokens(args.slugs, run)
    ids = [str(t["token"]) for t in toks]
    (run.dir / "tokens.json").write_text(json.dumps(toks, indent=1), "utf-8")
    rec = Recorder(run.dir / "ws.jsonl")

    async def main() -> None:
        ws = await ws_open(1, rec)
        try:
            await send(
                ws,
                1,
                rec,
                {"assets_ids": ids[:100], "type": "market", "custom_feature_enabled": True},
            )
            for i in range(100, len(ids), 100):
                await send(ws, 1, rec, {"assets_ids": ids[i : i + 100], "operation": "subscribe"})
            types, per_token, closed = await read_for(ws, 1, rec, args.minutes * 60)
        finally:
            await ws.close()
        run.summary.update(
            {
                "games": args.slugs,
                "tokens": len(ids),
                "types": dict(types),
                "books": books_for(per_token, ids),
                "closed": closed,
                "analyse_with": f"uv run python scripts/spike_analyze.py {run.dir}",
            }
        )

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped early; data kept.")
    finally:
        rec.close()
    run.finish()


# ----------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("gamma-id").set_defaults(fn=cmd_gamma_id)
    sub.add_parser("gamma-v2").set_defaults(fn=cmd_gamma_v2)
    p = sub.add_parser("gamma-watch")
    p.add_argument("slugs", nargs="+")
    p.add_argument("--every", type=float, default=3600, help="seconds between captures")
    p.add_argument("--hours", type=float, default=6)
    p.set_defaults(fn=cmd_gamma_watch)
    sub.add_parser("ws-limits").set_defaults(fn=cmd_ws_limits)
    p = sub.add_parser("ws-one")
    p.add_argument("slugs", nargs="+")
    p.add_argument("--minutes", type=float, default=15)
    p.add_argument("--max-markets", type=int, default=10)
    p.set_defaults(fn=cmd_ws_one)
    p = sub.add_parser("ws-resub")
    p.add_argument("slugs", nargs="+")
    p.set_defaults(fn=cmd_ws_resub)
    p = sub.add_parser("ws-custom")
    p.add_argument("--minutes", type=float, default=15)
    p.add_argument("--tokens", type=int, default=200)
    p.set_defaults(fn=cmd_ws_custom)
    p = sub.add_parser("ws-idle")
    p.add_argument("--seconds", type=float, default=150)
    p.set_defaults(fn=cmd_ws_idle)
    p = sub.add_parser("ws-slow")
    p.add_argument("--pause", type=float, default=60)
    p.set_defaults(fn=cmd_ws_slow)
    p = sub.add_parser("ws-record")
    p.add_argument("slugs", nargs="+")
    p.add_argument("--minutes", type=float, default=30)
    p.set_defaults(fn=cmd_ws_record)
    args = ap.parse_args()
    args.fn(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
