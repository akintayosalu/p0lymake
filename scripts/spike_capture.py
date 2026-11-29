"""Spike: capture raw Gamma and CLOB market-WebSocket data for NBA, NFL and soccer.

Throwaway research tool (operator decision D7, 2026-11-28). Not part of the
system: nothing under ``src/`` imports it, and tests never run it.

What it does
  1. Gamma (public, no auth): ``/sports``, ``/sports/market-types``, then per
     league the open game events around now, full detail for a few games,
     their companion events (same ``game_id``) and a few recently closed
     events. Every response body is saved verbatim.
  2. CLOB market WebSocket (public, no auth): subscribes to the outcome tokens
     of the chosen games, sends ``PING`` every 10 s, and writes every frame
     (sent and received) with a local receive timestamp. Halfway through the
     first minute it adds the second half of the tokens with an
     ``operation: subscribe`` frame, and at the midpoint of the run it closes
     and reopens the connection, so the dump shows what a reconnect looks like.

It only reads public endpoints. It reads no credentials or environment
variables, sends no orders and nothing that identifies the operator.

Output (git-ignored): ``data/spike/<UTC run id>/``
  manifest.json   run parameters, every request made, chosen games and tokens
  gamma/*.json    raw Gamma response bodies
  ws.jsonl        one JSON object per frame: recv_ns, conn, dir, data

Run it yourself (it touches the network):
  uv run python scripts/spike_capture.py                # defaults: 10 min
  uv run python scripts/spike_capture.py --ws-minutes 30 --sports nba,epl
Then analyse offline:
  uv run python scripts/spike_analyze.py data/spike/<run id>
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
from pathlib import Path
from typing import Any, cast

import certifi
import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

GAMMA = "https://gamma-api.polymarket.com"
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
USER_AGENT = "polymake-spike/0.1"
# python.org builds ship without root certificates; use certifi's bundle (as httpx does).
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())

NBA_NFL = ("nba", "nfl")
SOCCER = ("epl", "ucl", "lal", "sea", "bun", "fl1", "mls", "uel")
DEFAULT_SPORTS = ",".join(NBA_NFL + SOCCER)

# Leagues that also get a "recently closed" sample (resolution shape).
CLOSED_SAMPLE_SPORTS = ("nba", "nfl", "epl")


def repo_root() -> Path:
    """Main checkout root, even when this file sits in .claude/worktrees/<name>/."""
    root = Path(__file__).resolve().parents[1]
    if root.parent.name == "worktrees" and root.parent.parent.name == ".claude":
        return root.parents[2]
    return root


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text)[:120]


Json = dict[str, Any]


def obj(value: Any) -> Json | None:
    return cast(Json, value) if isinstance(value, dict) else None


def objs(value: Any) -> list[Json]:
    if not isinstance(value, list):
        return []
    return [cast(Json, e) for e in cast(list[Any], value) if isinstance(e, dict)]


def strs(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(e) for e in cast(list[Any], value)]


def markets_of(event: Json) -> list[Json]:
    return objs(event.get("markets"))


def loads_maybe(value: Any) -> Any:
    """Gamma packs some arrays as JSON strings (clobTokenIds, outcomes)."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    return None


# --------------------------------------------------------------------------- Gamma


@dataclass
class Gamma:
    client: httpx.Client
    out_dir: Path
    requests: list[Json] = field(default_factory=list[Json])

    def get(self, path: str, params: dict[str, Any] | None, save_as: str) -> Any:
        """GET, save the body verbatim, return parsed JSON (None on failure)."""
        for attempt in range(3):
            started = time.monotonic()
            try:
                resp = self.client.get(GAMMA + path, params=params)
            except httpx.HTTPError as exc:
                self._log(path, params, save_as, None, started, repr(exc))
                time.sleep(1 + attempt)
                continue
            self._log(path, params, save_as, resp.status_code, started, None)
            (self.out_dir / save_as).write_text(resp.text, encoding="utf-8")
            if resp.status_code == 429 or resp.status_code >= 500:
                time.sleep(2 + 2 * attempt)
                continue
            if resp.status_code != 200:
                print(f"  ! {resp.status_code} {path} {params}", file=sys.stderr)
                return None
            try:
                return resp.json()
            except json.JSONDecodeError:
                print(f"  ! non-JSON body from {path}", file=sys.stderr)
                return None
        return None

    def _log(
        self,
        path: str,
        params: dict[str, Any] | None,
        save_as: str,
        status: int | None,
        started: float,
        error: str | None,
    ) -> None:
        self.requests.append(
            {
                "at": iso(utc_now()),
                "path": path,
                "params": params,
                "saved_as": f"gamma/{save_as}",
                "status": status,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
                "error": error,
            }
        )


def events_of(body: Any) -> tuple[list[Json], str | None]:
    """Pull the event list and next cursor out of a keyset page (envelope unverified)."""
    if isinstance(body, list):
        return objs(body), None
    page = obj(body)
    if page is None:
        return [], None
    events = objs(page.get("events", page.get("data")))
    cursor = page.get("next_cursor") or page.get("nextCursor")
    return events, cursor if isinstance(cursor, str) and cursor else None


def event_kickoff(event: Json) -> datetime | None:
    """Earliest market gameStartTime; falls back to event-level fields if present."""
    found = [t for m in markets_of(event) if (t := parse_time(m.get("gameStartTime")))]
    if found:
        return min(found)
    return parse_time(event.get("gameStartTime")) or parse_time(event.get("startTime"))


def is_game_event(event: Json, code: str) -> bool:
    if any(m.get("gameStartTime") or m.get("sportsMarketType") for m in markets_of(event)):
        return True
    slug = str(event.get("slug") or "")
    return bool(re.match(rf"^{re.escape(code)}-.+-\d{{4}}-\d{{2}}-\d{{2}}$", slug))


def is_companion(event: Json) -> bool:
    return not re.search(r"-\d{4}-\d{2}-\d{2}$", str(event.get("slug") or ""))


def game_id_of(event: Json) -> str | None:
    if event.get("gameId"):
        return str(event["gameId"])
    for m in markets_of(event):
        if m.get("gameId"):
            return str(m["gameId"])
    return None


MARKET_TYPE_RANK = {"moneyline": 0, "spreads": 1, "totals": 2}


def pick_markets(event: Json, per_game: int) -> list[Json]:
    live = [
        m
        for m in markets_of(event)
        if not m.get("closed") and m.get("enableOrderBook", True) and m.get("clobTokenIds")
    ]
    live.sort(key=lambda m: MARKET_TYPE_RANK.get(str(m.get("sportsMarketType")), 9))
    return live[:per_game]


def gamma_phase(args: argparse.Namespace, gamma: Gamma) -> list[dict[str, Any]]:
    """Run all Gamma requests; return the chosen games with their markets."""
    now = utc_now()
    wanted = [s.strip() for s in args.sports.split(",") if s.strip()]

    print("Gamma: /sports, /sports/market-types")
    sports = gamma.get("/sports", None, "sports.json")
    gamma.get("/sports/market-types", None, "sports_market_types.json")
    rows = {str(r.get("sport")): r for r in objs(sports)}
    missing = [code for code in wanted if code not in rows]
    if missing:
        print(f"  ! not in /sports: {missing}", file=sys.stderr)

    chosen: list[dict[str, Any]] = []
    for code in wanted:
        row = rows.get(code)
        if row is None or row.get("primaryTagId") is None:
            continue
        tag = row["primaryTagId"]
        params: dict[str, Any] = {
            "tag_id": tag,
            "closed": "false",
            "limit": 50,
            # Game events end at or near kickoff (one sample), so look a few
            # hours back to include games in play.
            "end_date_min": iso(now - timedelta(hours=args.lookback_hours)),
            "end_date_max": iso(now + timedelta(hours=args.horizon_hours)),
        }
        games: list[dict[str, Any]] = []
        cursor: str | None = None
        for page in range(1, args.max_pages + 1):
            if cursor:
                params["after_cursor"] = cursor
            body = gamma.get("/events/keyset", dict(params), f"events_{code}_p{page}.json")
            events, cursor = events_of(body)
            games += [e for e in events if is_game_event(e, code)]
            if not cursor:
                break
        kicked = sorted(
            (e for e in games if event_kickoff(e) is not None),
            # Main game events first; companions (slug suffix after the date, e.g.
            # "-more-markets", "-player-props") are fetched via game_id anyway.
            key=lambda e: (is_companion(e), event_kickoff(e) or now),
        )
        print(f"  {code}: tag {tag}, {len(games)} game events, {len(kicked)} with kickoff")
        for event in kicked[: args.games_per_league]:
            slug = str(event.get("slug") or event.get("id"))
            detail = gamma.get(f"/events/slug/{slug}", None, f"event_{safe_name(slug)}.json")
            full = detail_obj if (detail_obj := obj(detail)) and markets_of(detail_obj) else event
            gid = game_id_of(full)
            if gid:
                gamma.get(
                    "/events/keyset",
                    {"game_id": gid, "limit": 50},
                    f"companions_{safe_name(slug)}.json",
                )
            chosen.append({"league": code, "event": full})

        if code in CLOSED_SAMPLE_SPORTS:
            gamma.get(
                "/events/keyset",
                {
                    "tag_id": tag,
                    "closed": "true",
                    "limit": 10,
                    "end_date_min": iso(now - timedelta(hours=72)),
                    "end_date_max": iso(now),
                },
                f"closed_{code}.json",
            )
    return chosen


@dataclass(frozen=True)
class TokenInfo:
    token_id: str
    outcome: str
    condition_id: str
    question: str
    market_type: str | None
    league: str
    event_slug: str
    kickoff: str | None


def select_tokens(chosen: list[dict[str, Any]], per_game: int, cap: int) -> list[TokenInfo]:
    tokens: list[TokenInfo] = []
    seen: set[str] = set()
    for game in chosen:
        event = game["event"]
        kickoff = event_kickoff(event)
        for m in pick_markets(event, per_game):
            ids = strs(loads_maybe(m.get("clobTokenIds")))
            names = strs(loads_maybe(m.get("outcomes")))
            for i, tid in enumerate(ids):
                if tid in seen:
                    continue
                seen.add(tid)
                tokens.append(
                    TokenInfo(
                        token_id=tid,
                        outcome=names[i] if i < len(names) else f"#{i}",
                        condition_id=str(m.get("conditionId")),
                        question=str(m.get("question")),
                        market_type=m.get("sportsMarketType"),
                        league=game["league"],
                        event_slug=str(event.get("slug")),
                        kickoff=iso(kickoff) if kickoff else None,
                    )
                )
    if len(tokens) > cap:
        print(f"  capping tokens {len(tokens)} -> {cap}")
    return tokens[:cap]


# ----------------------------------------------------------------------- WebSocket


class FrameLog:
    def __init__(self, path: Path) -> None:
        self._fh = path.open("a", encoding="utf-8", buffering=1)
        self.counts: dict[str, int] = {}

    def write(self, conn: int, direction: str, data: str) -> None:
        self.counts[direction] = self.counts.get(direction, 0) + 1
        rec = {"recv_ns": time.time_ns(), "conn": conn, "dir": direction, "data": data}
        self._fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def close(self) -> None:
        self._fh.close()


async def pinger(ws: ClientConnection, log: FrameLog, conn: int) -> None:
    while True:
        await asyncio.sleep(10)
        await ws.send("PING")
        log.write(conn, "sent", "PING")


async def run_connection(
    conn: int,
    first: list[str],
    later: list[str],
    until: float,
    log: FrameLog,
) -> None:
    """One connection: subscribe ``first``, add ``later`` after 30 s, read until ``until``."""
    log.write(conn, "event", "connecting")
    async with connect(
        WS_URL, ssl=SSL_CONTEXT, ping_interval=None, max_size=None, open_timeout=15
    ) as ws:
        log.write(conn, "event", "open")
        hello = {"assets_ids": first, "type": "market", "custom_feature_enabled": True}
        await ws.send(json.dumps(hello))
        log.write(conn, "sent", json.dumps(hello))
        ping_task = asyncio.create_task(pinger(ws, log, conn))
        add_at = time.monotonic() + 30 if later else None
        try:
            while True:
                now = time.monotonic()
                if now >= until:
                    break
                if add_at is not None and now >= add_at:
                    add = {"assets_ids": later, "operation": "subscribe"}
                    await ws.send(json.dumps(add))
                    log.write(conn, "sent", json.dumps(add))
                    add_at = None
                timeout = min(until, add_at or until) - now
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=max(timeout, 0.05))
                except TimeoutError:
                    continue
                log.write(conn, "recv", msg if isinstance(msg, str) else msg.decode())
        finally:
            ping_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ping_task
    log.write(conn, "event", "closed_by_client")


async def ws_phase(tokens: list[str], minutes: float, reconnect_test: bool, log: FrameLog) -> None:
    end = time.monotonic() + minutes * 60
    midpoint = time.monotonic() + minutes * 30
    half = max(1, len(tokens) // 2)
    first, later = tokens[:half], tokens[half:]
    conn = 0
    did_reconnect_test = not reconnect_test
    backoff = 1.0
    while time.monotonic() < end:
        conn += 1
        stop_at = end if did_reconnect_test else midpoint
        print(f"WS: connection {conn} ({len(tokens)} tokens)")
        try:
            if conn == 1:
                await run_connection(conn, first, later, stop_at, log)
            else:
                await run_connection(conn, tokens, [], stop_at, log)
            backoff = 1.0
        except ConnectionClosed as exc:
            log.write(conn, "event", f"server_closed code={exc.code} reason={exc.reason!r}")
            print(f"  connection {conn} closed by server: {exc.code} {exc.reason!r}")
        except (OSError, TimeoutError) as exc:
            log.write(conn, "event", f"error {exc!r}")
            print(f"  connection {conn} error: {exc!r}")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)
        if not did_reconnect_test and time.monotonic() >= midpoint:
            did_reconnect_test = True
            log.write(conn, "event", "reconnect_test")
            print("  reconnect test: reopening")


# ---------------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--sports", default=DEFAULT_SPORTS, help="comma-separated /sports codes")
    ap.add_argument("--horizon-hours", type=float, default=96, help="look this far ahead")
    ap.add_argument("--lookback-hours", type=float, default=4, help="include games in play")
    ap.add_argument("--games-per-league", type=int, default=3)
    ap.add_argument("--markets-per-game", type=int, default=3)
    ap.add_argument("--max-pages", type=int, default=4, help="keyset pages per league")
    ap.add_argument("--max-tokens", type=int, default=120)
    ap.add_argument("--ws-minutes", type=float, default=10)
    ap.add_argument("--no-reconnect-test", action="store_true")
    ap.add_argument("--gamma-only", action="store_true", help="skip the WebSocket")
    ap.add_argument("--out", type=Path, default=repo_root() / "data" / "spike")
    args = ap.parse_args()

    started = utc_now()
    run_dir = args.out / started.strftime("%Y%m%dT%H%M%SZ")
    (run_dir / "gamma").mkdir(parents=True, exist_ok=True)
    print(f"Output: {run_dir}")

    manifest: dict[str, Any] = {
        "started_at": iso(started),
        "args": vars(args) | {"out": str(args.out)},
    }
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    with httpx.Client(headers=headers, timeout=20) as client:
        gamma = Gamma(client, run_dir / "gamma")
        try:
            chosen = gamma_phase(args, gamma)
        finally:
            manifest["requests"] = gamma.requests

    tokens = select_tokens(chosen, args.markets_per_game, args.max_tokens)
    manifest["games"] = [
        {
            "league": g["league"],
            "slug": g["event"].get("slug"),
            "title": g["event"].get("title"),
            "kickoff": (k := event_kickoff(g["event"])) and iso(k),
        }
        for g in chosen
    ]
    manifest["tokens"] = [t.__dict__ for t in tokens]
    write_manifest(run_dir, manifest)

    print(f"Chosen {len(chosen)} games, {len(tokens)} tokens:")
    for g in manifest["games"]:
        print(f"  {g['league']:>4}  {g['kickoff']}  {g['slug']}")

    if args.gamma_only or not tokens:
        if not tokens:
            print("No tokens selected; skipping WebSocket.", file=sys.stderr)
        manifest["finished_at"] = iso(utc_now())
        write_manifest(run_dir, manifest)
        return 0

    log = FrameLog(run_dir / "ws.jsonl")
    print(f"WS: recording {args.ws_minutes} min (Ctrl+C stops early, data is kept)")
    try:
        asyncio.run(
            ws_phase([t.token_id for t in tokens], args.ws_minutes, not args.no_reconnect_test, log)
        )
    except KeyboardInterrupt:
        print("Stopped early.")
    finally:
        log.close()
        manifest["ws_frame_counts"] = log.counts
        manifest["finished_at"] = iso(utc_now())
        write_manifest(run_dir, manifest)
    print(f"Done. Frames: {log.counts}. Next: uv run python scripts/spike_analyze.py {run_dir}")
    return 0


def write_manifest(run_dir: Path, manifest: dict[str, Any]) -> None:
    text = json.dumps(manifest, indent=2, default=str)
    (run_dir / "manifest.json").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
