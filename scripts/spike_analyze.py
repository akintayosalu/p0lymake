"""Spike: analyse a capture made by ``scripts/spike_capture.py``. Offline, no network.

Answers the open market-data questions from the raw frames:
  Q6  Is ``price_change.size`` the new total at that price (hypothesis A, "absolute")
      or a change to it (hypothesis B, "incremental")? Each hypothesis rebuilds
      every book from its snapshot; we check each against (1) the ``best_bid`` /
      ``best_ask`` the exchange sends on every price change and (2) any later
      ``book`` snapshot for the same token (mid-stream or after the reconnect).
  Also: message types seen, array-vs-object frames, size "0" levels, mid-stream
  snapshots, per-token timestamp regressions, latency, reconnect and subscribe
  behaviour, server close codes.

Usage:
  uv run python scripts/spike_analyze.py data/spike/<run id>
Writes ``report.md`` and ``samples.json`` (first raw message of each type) into
the run directory and prints the report.
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

Json = dict[str, Any]
Levels = dict[Decimal, Decimal]

# A snapshot this soon after a frame we sent counts as a reply to it, not a mid-stream re-send.
REPLY_WINDOW_NS = 5_000_000_000


def dec(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def levels_of(raw: Any) -> Levels:
    out: Levels = {}
    if not isinstance(raw, list):
        return out
    for lvl in cast(list[Any], raw):
        if isinstance(lvl, dict):
            d = cast(Json, lvl)
            p, s = dec(d.get("price")), dec(d.get("size"))
            if p is not None and s is not None and s != 0:
                out[p] = s
    return out


def order_of(raw: Any) -> str:
    """Direction of the price list as sent: asc, desc, or n/a."""
    if not isinstance(raw, list):
        return "n/a"
    prices: list[Decimal] = []
    for lvl in cast(list[Any], raw):
        if isinstance(lvl, dict) and (p := dec(cast(Json, lvl).get("price"))) is not None:
            prices.append(p)
    if len(prices) < 2:
        return "n/a"
    if prices == sorted(prices):
        return "asc"
    if prices == sorted(prices, reverse=True):
        return "desc"
    return "unsorted"


@dataclass
class Book:
    bids: Levels = field(default_factory=dict[Decimal, Decimal])
    asks: Levels = field(default_factory=dict[Decimal, Decimal])

    def best_bid(self) -> Decimal | None:
        return max(self.bids) if self.bids else None

    def best_ask(self) -> Decimal | None:
        return min(self.asks) if self.asks else None

    def side(self, side: str) -> Levels:
        return self.bids if side.upper() == "BUY" else self.asks


def apply_absolute(book: Book, side: str, price: Decimal, size: Decimal) -> None:
    lv = book.side(side)
    if size == 0:
        lv.pop(price, None)
    else:
        lv[price] = size


def apply_incremental(book: Book, side: str, price: Decimal, size: Decimal) -> None:
    lv = book.side(side)
    new = lv.get(price, Decimal(0)) + size
    if new <= 0:
        lv.pop(price, None)
    else:
        lv[price] = new


def level_diff(a: Levels, b: Levels) -> int:
    """Number of price levels that differ between two sides."""
    return sum(1 for p in set(a) | set(b) if a.get(p) != b.get(p))


@dataclass
class Hypothesis:
    name: str
    books: dict[str, Book] = field(default_factory=dict[str, Book])
    bbo_checks: int = 0
    bbo_matches: int = 0
    bbo_examples: list[str] = field(default_factory=list[str])
    snap_checks: int = 0
    snap_exact: int = 0
    snap_level_diffs: list[int] = field(default_factory=list[int])


def same(ours: Decimal | None, theirs: Decimal | None, empty: Decimal) -> bool:
    """Compare a best price; the exchange may report an empty side as None, "", or ``empty``."""
    if ours is None:
        return theirs is None or theirs == empty
    return ours == theirs


def flatten(payload: Any) -> list[Json]:
    if isinstance(payload, list):
        return [cast(Json, m) for m in cast(list[Any], payload) if isinstance(m, dict)]
    return [cast(Json, payload)] if isinstance(payload, dict) else []


def pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.1f}%)" if d else f"{n}/0"


def analyse(run_dir: Path) -> tuple[str, Json]:
    manifest = cast(Json, json.loads((run_dir / "manifest.json").read_text(encoding="utf-8")))
    labels: dict[str, str] = {}
    for t in cast(list[Json], manifest.get("tokens", [])):
        labels[str(t["token_id"])] = (
            f"{t.get('league')} {t.get('event_slug')} [{t.get('market_type')}] {t.get('outcome')}"
        )

    hyps = [
        Hypothesis("A absolute (size = new total)"),
        Hypothesis("B incremental (size = change)"),
    ]
    appliers = [apply_absolute, apply_incremental]

    types: Counter[str] = Counter()
    frame_shapes: Counter[str] = Counter()
    array_lengths: list[int] = []
    samples: Json = {}
    events: list[str] = []
    sent: list[tuple[int, int, str]] = []
    pongs = 0
    zero_sizes = 0
    multi_change_msgs = 0
    book_orders: Counter[str] = Counter()
    snapshots_reply = 0
    snapshots_midstream = 0
    midstream_after_trade = 0
    last_trade_ns: dict[str, int] = {}
    last_ts: dict[str, int] = {}
    ts_regressions = 0
    latencies_ms: list[float] = []
    first_book_after_open_ms: list[float] = []
    open_ns: dict[int, int] = {}
    seen_book_in_conn: set[tuple[int, str]] = set()
    tokens_with_book: set[str] = set()
    tokens_with_changes: set[str] = set()
    unknown: Counter[str] = Counter()
    last_sent_ns = 0

    with (run_dir / "ws.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            rec = cast(Json, json.loads(line))
            recv_ns, conn, direction, data = (
                int(rec["recv_ns"]),
                int(rec["conn"]),
                str(rec["dir"]),
                str(rec["data"]),
            )
            if direction == "event":
                events.append(f"conn {conn}: {data}")
                if data == "open":
                    open_ns[conn] = recv_ns
                continue
            if direction == "sent":
                if data != "PING":
                    sent.append((recv_ns, conn, data[:120]))
                    last_sent_ns = recv_ns
                continue
            if data.strip().upper() == "PONG":
                pongs += 1
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                unknown["non-json frame"] += 1
                samples.setdefault("non-json", data[:500])
                continue
            frame_shapes["array" if isinstance(payload, list) else "object"] += 1
            if isinstance(payload, list):
                array_lengths.append(len(cast(list[Any], payload)))
            for msg in flatten(payload):
                etype = str(msg.get("event_type", "<none>"))
                types[etype] += 1
                samples.setdefault(etype, msg)
                ts = msg.get("timestamp")
                if isinstance(ts, str) and ts.isdigit():
                    latencies_ms.append(recv_ns / 1e6 - int(ts))

                if etype == "book":
                    tok = str(msg.get("asset_id"))
                    tokens_with_book.add(tok)
                    book_orders[f"bids {order_of(msg.get('bids'))}"] += 1
                    book_orders[f"asks {order_of(msg.get('asks'))}"] += 1
                    if (conn, tok) not in seen_book_in_conn and conn in open_ns:
                        first_book_after_open_ms.append((recv_ns - open_ns[conn]) / 1e6)
                    seen_book_in_conn.add((conn, tok))
                    is_reply = recv_ns - last_sent_ns <= REPLY_WINDOW_NS
                    if is_reply:
                        snapshots_reply += 1
                    else:
                        snapshots_midstream += 1
                        if recv_ns - last_trade_ns.get(tok, -(10**18)) <= 2_000_000_000:
                            midstream_after_trade += 1
                    snap = Book(levels_of(msg.get("bids")), levels_of(msg.get("asks")))
                    for h in hyps:
                        prev = h.books.get(tok)
                        if prev is not None:
                            d = level_diff(prev.bids, snap.bids) + level_diff(prev.asks, snap.asks)
                            h.snap_checks += 1
                            h.snap_exact += d == 0
                            h.snap_level_diffs.append(d)
                        h.books[tok] = Book(dict(snap.bids), dict(snap.asks))
                    if isinstance(ts, str) and ts.isdigit():
                        last_ts[tok] = max(last_ts.get(tok, 0), int(ts))

                elif etype == "price_change":
                    changes = [
                        cast(Json, c)
                        for c in cast(list[Any], msg.get("price_changes") or [])
                        if isinstance(c, dict)
                    ]
                    if len({str(c.get("asset_id")) for c in changes}) < len(changes):
                        multi_change_msgs += 1
                    for c in changes:
                        tok = str(c.get("asset_id"))
                        tokens_with_changes.add(tok)
                        price, size = dec(c.get("price")), dec(c.get("size"))
                        if price is None or size is None:
                            continue
                        zero_sizes += size == 0
                        side = str(c.get("side", ""))
                        bb, ba = dec(c.get("best_bid")), dec(c.get("best_ask"))
                        for h, apply in zip(hyps, appliers, strict=True):
                            book = h.books.get(tok)
                            if book is None:
                                continue
                            apply(book, side, price, size)
                            if bb is not None or ba is not None:
                                h.bbo_checks += 1
                                ok = same(book.best_bid(), bb, Decimal(0)) and same(
                                    book.best_ask(), ba, Decimal(1)
                                )
                                h.bbo_matches += ok
                                if not ok and len(h.bbo_examples) < 3:
                                    h.bbo_examples.append(
                                        f"{side} {price}x{size}: ours {book.best_bid()}/"
                                        f"{book.best_ask()} vs exchange {bb}/{ba}"
                                    )
                    if isinstance(ts, str) and ts.isdigit():
                        for tok in {str(c.get("asset_id")) for c in changes}:
                            if int(ts) < last_ts.get(tok, 0):
                                ts_regressions += 1
                            last_ts[tok] = max(last_ts.get(tok, 0), int(ts))

                elif etype == "last_trade_price":
                    last_trade_ns[str(msg.get("asset_id"))] = recv_ns

    subscribed = {str(t["token_id"]) for t in cast(list[Json], manifest.get("tokens", []))}
    no_book = sorted(subscribed - tokens_with_book)

    out: list[str] = []
    w = out.append
    w(f"# Spike capture report: {run_dir.name}\n")
    w(f"Run {manifest.get('started_at')} to {manifest.get('finished_at')}. ")
    w(f"{len(manifest.get('games', []))} games, {len(subscribed)} tokens subscribed.\n")
    w("## Q6: what does `price_change.size` mean?\n")
    w("| hypothesis | best bid/ask matches exchange | later snapshot matches exactly |")
    w("|---|---|---|")
    for h in hyps:
        w(f"| {h.name} | {pct(h.bbo_matches, h.bbo_checks)} | {pct(h.snap_exact, h.snap_checks)} |")
    for h in hyps:
        if h.snap_level_diffs:
            w(
                f"\n{h.name}: differing levels per snapshot check: median "
                f"{statistics.median(h.snap_level_diffs)}, max {max(h.snap_level_diffs)}."
            )
        for ex in h.bbo_examples:
            w(f"- {h.name} mismatch: {ex}")
    w("\nSnapshots taken right after a reconnect can differ legitimately (changes during the gap).")
    w(f'\nprice_change entries with size "0": {zero_sizes}. ')
    w(f"Messages with several changes for one token: {multi_change_msgs}.\n")

    w("## Message types\n")
    for etype, n in types.most_common():
        w(f"- `{etype}`: {n}")
    w(f"- `PONG` frames: {pongs}")
    for k, n in unknown.items():
        w(f"- {k}: {n}")
    w(f"\nFrame shapes: {dict(frame_shapes)}. ")
    if array_lengths:
        w(
            f"Array frames: length median {statistics.median(array_lengths)}, "
            f"max {max(array_lengths)}."
        )
    w(f"\nBook level order as sent: {dict(book_orders)}.\n")

    w("## Snapshots, subscribe and reconnect\n")
    w(f"- `book` within 5 s of a frame we sent (replies): {snapshots_reply}")
    w(
        f"- `book` mid-stream (unprompted): {snapshots_midstream}, "
        f"of which within 2 s after a trade: {midstream_after_trade}"
    )
    if first_book_after_open_ms:
        w(
            f"- first book per token after connect: median "
            f"{statistics.median(first_book_after_open_ms):.0f} ms, "
            f"max {max(first_book_after_open_ms):.0f} ms"
        )
    w(f"- tokens subscribed but never got a `book`: {len(no_book)}")
    for tok in no_book[:10]:
        w(f"  - {labels.get(tok, tok)}")
    w(f"- tokens with price changes: {len(tokens_with_changes)}")
    w(f"- per-token exchange timestamp regressions: {ts_regressions}")
    if latencies_ms:
        q = statistics.quantiles(latencies_ms, n=20) if len(latencies_ms) > 1 else latencies_ms
        w(
            f"- receive time minus exchange timestamp: "
            f"median {statistics.median(latencies_ms):.0f} ms, "
            f"p95 {q[-1]:.0f} ms (includes clock skew)"
        )
    w("\nFrames we sent:")
    for ns, conn, text in sent:
        w(f"- conn {conn} @ {ns}: `{text}`")
    w("\nConnection events:")
    for e in events:
        w(f"- {e}")
    return "\n".join(out) + "\n", samples


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    run_dir = Path(sys.argv[1])
    if not (run_dir / "ws.jsonl").exists():
        print(f"no ws.jsonl in {run_dir}", file=sys.stderr)
        return 1
    report, samples = analyse(run_dir)
    (run_dir / "report.md").write_text(report, encoding="utf-8")
    (run_dir / "samples.json").write_text(json.dumps(samples, indent=2), encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
