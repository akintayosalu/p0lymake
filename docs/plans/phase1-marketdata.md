# Plan: Phase 1 Market Data (`marketdata/`)

Status: **APPROVED by operator 2026-11-30.** The operator decided MD1 to MD11 and MD9b on 2026-11-30 (section 0.2a). The whole plan is written against those decisions.
Author: planner, 2026-11-29. Revised 2026-11-30 to fold in the operator's decisions.
Architecture refs: `docs/architecture.md` (component 3, Data sources, Concurrency, Build phase 1), `CLAUDE.md` hard rules 1 to 6.
Foundation refs: `docs/plans/phase1-foundation.md`. O1 to O12 are binding. This plan resolves **CF1** (`feed.status`) and **CF2** (`local_seq`). It follows **CF3** (`raw`, as amended for array frames by MD10) and **CF6** (shutdown order).
Discovery refs: `docs/plans/phase1-discovery.md`. Decisions 0.1 are binding. This plan follows **CF8** (act on lifecycle fields, never on `reason`), **CF9** (a repeat `market.discovered` is an idempotent update) and **CF11** (runner order), and resolves **CF12** (subscription scope and sharding).
Research refs: `docs/polymarket/clob-market-websocket.md` (including "Observed 2026-11-30"), `docs/polymarket/lifecycle-and-ws-sequencing.md`, `docs/polymarket/sports-kickoff-resting-orders.md`, `docs/polymarket/gamma-sports-markets.md`.
Spike refs (read-only, git-ignored): `data/spike/20261129T201328Z/` (`report.md`, `manifest.json`, `ws.jsonl` with 365,870 frames), `data/spike/game-nfl-car-tb-2026-12-01-20261130T023953Z/` (`ws.jsonl`: one sent frame and one initial-dump array).

---

## 0. Decisions

### 0.1 Settled facts (binding, from the spike capture and the operator's game run)

These come from the spike report and the operator's run. They are not up for decision. Section 4.2 gives each one an id (`W-*`) for the criteria.

| Id | Fact |
|---|---|
| W-ABS | `price_change.size` is the **absolute new size** of the level, and `"0"` removes the level. Under that reading the local best bid/ask matched the exchange's 99.9% of the time (710,648 of 711,382), against 45.9% for the incremental reading. |
| W-SENTINEL | The exchange reports an empty bid side as `best_bid` `"0"` and an empty ask side as `best_ask` `"1"`, in `price_change` and `best_bid_ask` (22,590 entries each). Every comparison with the exchange's best bid/ask must treat them as "no level" (S6, CF13, CF15). Settled in S2, 2026-12-01. |
| W-ARRAYSHAPE | Elements of subscribe-reply arrays carry `tick_size` and `last_trade_price` besides the book fields, but unprompted `book` objects do not. Array frames are fully compact JSON, while object frames use `", "` between keys. Settled in S2. |
| W-BOOK | **Unprompted mid-stream `book` snapshots are common** (1,704 in 15 minutes, 363 of them within 2 s after a trade). Every `book` replaces the whole book for its token. |
| W-ORDER | Levels arrive **worst-first**: bids ascending, asks descending. The best level is the last element. |
| W-ARRAY | Replies to a subscribe frame (the opening frame, and also, by the S2 check, a mid-stream `operation: subscribe`) arrive as one JSON **array** of `book` objects (median 60 elements, max 120). Every other message is a single JSON object. |
| W-TSMONO | Exchange timestamps never went backwards for any token. |
| W-SUBOP | A mid-stream `{"assets_ids": [...], "operation": "subscribe"}` works and delivers snapshots for the added tokens. |
| W-RECON | A deliberate reconnect gives a clean set of fresh snapshots. |
| W-TYPES | Message types seen: `price_change` (355,691), `best_bid_ask` (7,346), `book` (1,972), `last_trade_price` (866), `new_market` (113), `tick_size_change` (32), plus 87 `PONG` frames. Per the caller's reading of the capture, `tick_size_change` and `new_market` were seen only with `custom_feature_enabled` (the capture always had it on, see W-CUSTOM). |
| W-PING | The client sends the text `PING` every 10 s and the server answers `PONG`. |
| W-AUTH | The endpoint is public and needs no auth. |
| W-MIRROR | **The two outcome books of a binary market mirror each other**: a bid at p for size s on one token is an ask at 1 − p for size s on the other, at every level. |
| W-PAIR | A `price_change` frame is for one market (`market` = condition id) and carries one entry per token of that market (711,382 entries over 355,691 frames, about 2 each). No frame had several changes for one token. |
| W-FIRSTBOOK | The first `book` per token after connecting came after a median of 450 ms and a **maximum of 30.2 s**. Every subscribed token got one. |
| W-LAG | Receive time minus exchange timestamp: median 34 ms, p95 484 ms (clock skew included). |
| W-LIQ | From the operator's NFL game: 56 main-line markets, about 35 of them with $0 to $100 volume. Nearly all volume was in the moneyline and about 4 spreads near the line. |
| W-NOWALLET | `last_trade_price` has **no wallet address**. Its only trade id is `transaction_hash`. Wallet-level trades come from the Data API in Phase 2. That join is not planned here. |

Inherited and binding: O1 to O12 and CF1 to CF7 (foundation, with CF3 as amended by MD10), and 0.1 and CF8 to CF12 (discovery). The ones that matter most here:
- O3: the bus blocks by default, and `DROP_OLDEST` is a per-subscriber opt-in.
- O6/CF3: `raw` is kept on external events, and the recorder has a flag for book events.
- O9: Decimal or str only.
- O12/CF2: `local_seq`, and no exchange sequence field.
- CF6/CF11: shutdown and startup order.
- OD10: rebuild state by folding past events.
- OD13: the composition root belongs to a separate `phase1-runner` plan.

### 0.2a Operator decisions

| # | Decision | Where it lands |
|---|---|---|
| MD1 | **Operator decision (2026-11-30): B.** Subscribe to every moneyline market of a game plus the top N other main lines per game by discovery-time `liquidity` (N = 4, no floor, both in config). Subscriptions are sticky. | S8, S13 |
| MD2 | **Operator decision (2026-11-30): A, kept switchable.** Both tokens per binary market by default (`tokens_per_market: "both" \| "first"`), switched to `"first"` by config once spike run 2 settles W-ONE. | S7, S8 |
| MD3 | **Operator decision (2026-11-30): B.** Subscribed while the state is `watching`, `entry_window` or `in_play` and `accepting_orders` is not `False`. Unsubscribe on `RESOLVED`, on `accepting_orders=False`, or on a move back to `discovered`. Re-subscribe when `accepting_orders` returns to `True`. | S7 |
| MD4 | **Operator decision (2026-11-30): B.** A fixed cap per connection, filled game by game: `max_tokens_per_connection = 250`, `max_connections = 20`, `max_tokens_per_frame = 100`, all in config and tuned after spike run 2. A game's tokens stay together, and tokens never move between connections once placed. | S9, S13 |
| MD5 | **Operator decision (2026-11-30): A.** Enable custom features (for `tick_size_change`). Drop `best_bid_ask`, `new_market` and `market_resolved` with per-type counters and a DEBUG log, and publish nothing for them. | S3, S5, S9 |
| MD6 | **Operator decision (2026-11-30): A.** A new event `book.tick_size_changed` is recorded. No forced resync. Revisit when S2 settles W-TICK. | S1, S5 |
| MD7 | **Operator decision (2026-11-30): rely on snapshots, with a slow backstop.** This is not the drafted option B. Every exchange `book` snapshot replaces the local book. A best-bid/ask mismatch is counted and recorded, with no immediate resync. A token is resynced only when it has stayed mismatched for longer than `drift_backstop` (default 60 s) **with no snapshot arriving** in that time, and no more often than once per `min_resync_interval` per token. There is no periodic resync. S2 measures mismatch durations to tune the 60 s. S6 and S10 must be revised to this rule. | S6, S10 |
| MD8 | **Operator decision (2026-11-30): A.** Everything stays `BLOCK`. Each connection has a bounded inbound queue (`inbound_queue_max`, default 10,000 frames), so the reader never waits on the bus. On overflow, market data records `feed.status RESYNC_REQUESTED(reason=backpressure)` for that connection's tokens and re-subscribes them. | S11 |
| MD9 | **Operator decision (2026-11-30): raw on for the first 24 h only.** This is not the drafted option C. `retain_raw_book_events` stays on for the first 24 hours of real recording, to check the parsing on live data, and is then switched off by config. Discovery and trade events keep `raw` always. The operator runs the app **locally**, so disk use must stay modest. | S13 (runbook note) |
| MD9b | **Operator decision (2026-11-30): measure first, then add retention.** The first live recording run measures the real book-event rate and the store growth per day. A rolling-retention step, which deletes `book.snapshot`/`book.delta` events older than N days while keeping discovery, lifecycle, trade and `feed.status` events forever, is then planned. N is set from the operator's disk budget. This belongs to the store and runner plans, not this one (CF20). | runner/store plan |
| MD10 | **Operator decision (2026-11-30): A. This amends foundation CF3 for array frames.** When a WS frame is a top-level JSON array, each element is its own message. Its events' `raw` is the **exact verbatim substring** of that element in the frame, the bytes as received with no re-serialisation. Single-object frames, including multi-asset `price_change`, keep the whole frame, as CF3 says. | S4, S5; foundation CF3 |
| MD11 | **Operator decision (2026-11-30): A.** At startup, market data rebuilds its universe by folding past `market.discovered` and `market.lifecycle_changed` events, using the same pattern as discovery's OD10. It is a pure function over an iterable of events, and market data never imports the store. The runner feeds it the same replay it feeds discovery (CF14). | S7, S13 |
| MD3b | **Operator decision (2026-12-02): considered and dropped.** "Remember prior picks" (restoring a game's earlier selections when it reopens after a game-wide stop of `accepting_orders`) is not built. Known limit: after such a stop and reopen, scope re-ranks from scratch, so a line that was only sticky can stop being recorded. Lines that merely go quiet (e.g. close spreads in a blowout) still accept orders and stay recorded. Revisit if the first live run shows lines dropping out. | S8 |
| MD12 | **Operator decision (2026-12-02): stop market data on persistent parse errors.** A one-off bad frame still recovers through one `PARSE_ERROR` resync. A true format change must fail loudly: when a token's parse errors persist (more than `max_snapshot_retries` consecutive parse-error resyncs with no clean snapshot in between), market data stops every connection, logs one CRITICAL line naming the event type and asset, and publishes `DISCONNECTED(ERROR, detail)` per shard and then `STOPPED`. Discovery keeps running. The parse-error resync loop is bounded by the same count. No new event type or reason. | S10, S13 |

### 0.2 Open decisions

The operator decided all of them on 2026-11-30; see 0.2a. The draft's options are kept below for the record only.

<details>
<summary>Background: options that were considered (NOT binding; 0.2a is the decision)</summary>

How the draft's labels map to the picks:
- MD1 to MD6, MD8 and MD11 were picked as drafted: MD1 B, MD2 A (switchable), MD3 B, MD4 B, MD5 A, MD6 A, MD8 A, MD11 A.
- **MD7** was picked as "rely on snapshots, with a slow backstop". That was not one of the drafted options; it is closest to C with a backstop.
- **MD9** was picked as "raw on for 24 h". That was not one of the drafted options, and MD9b was added.
- **MD10**: the operator's "A" is the draft's option B, element substring.

- **MD1, subscription scope.** A: every main-line token (about 40 tokens per game on average, about 4,000 at a rough 100 games in the 48 h window). B: every moneyline plus the top N other lines per game by discovery-time liquidity, sticky (about 1,300 tokens). C: a global liquidity threshold. The draft recommended B. `liquidity` is a snapshot from first discovery, and volume is not in `MarketInfo` (CF17).
- **MD2, tokens per binary market.** A: both. B: the first only, which halves volume but risks missing trades until W-ONE is settled. C: both now, then switch. The draft recommended A, kept switchable.
- **MD3, subscribe and unsubscribe timing.** A: `watching` to `RESOLVED` (keeps dead subscriptions for up to 7 days after a game closes, under OD7). B: subscribed while active and `accepting_orders` is not `False`. C: like B, but from `entry_window`, which loses 36 h of pre-window flow. The draft recommended B.
- **MD4, sharding.** A: a single connection. B: a fixed cap per connection, filled by game. C: one connection per game. The draft recommended B (250/20/100).
- **MD5, custom features.** A: enable, and drop `best_bid_ask`, `new_market` and `market_resolved`. B: enable, and record `best_bid_ask` as an event. C: disable. The draft recommended A.
- **MD6, tick size.** A: a new event, no forced resync. B: log only. C: an event plus a forced resync. The draft recommended A.
- **MD7, drift.** A: resync on the first mismatch (about 50 resyncs a minute at the spike rate). B: debounced, 3 deltas or 5 s, with an optional periodic resync. C: detect only. The draft recommended B; the operator chose the snapshot-reliant backstop in 0.2a.
- **MD8, backpressure.** A: everything stays BLOCK, with a bounded inbound queue whose overflow is recorded as a resync. B: the recorder on DROP_OLDEST, which breaks CF1. C: an unbounded queue. The draft recommended A.
- **MD9, raw retention.** A: on. B: off. C: on for 7 days or 20 GB. The draft recommended C; the operator chose 24 h and added MD9b.
- **MD10, raw for arrays.** Draft A: CF3 literally, which copies the whole array (about 14 MB per 60-token reply) into every snapshot. Draft B: each element's exact substring. Draft C: small subscribe frames. The draft recommended B (the operator's "A").
- **MD11, startup universe.** A: fold past events from the store. B: discovery re-announces on startup. C: a fresh start, up to 36 h blind. The draft recommended A.
</details>

### 0.3 Carry-forward notes (binding on later plans)

- **CF13, how gaps are read from the store (resolves CF1 for replay and backtest).** Every `feed.status` below is one **for the same `feed`** as T's book events (`clob_market`); other feeds' statuses never affect CLOB book validity. For a token T, within one market-data run (between a `feed.status` `STARTED` and the next `STARTED` of that feed), T's recorded book is **valid** from a `book.snapshot` for T until the first of these:
  - a `feed.status` whose `token_ids` contains T and whose `kind` is `RESYNC_REQUESTED`, `UNSUBSCRIBED` or `DISCONNECTED`
  - a `feed.status` `STOPPED` or `STARTED`
  - a `local_seq` discontinuity for T: the next book event's `local_seq` is not the previous one plus 1. This catches events lost after publishing, for example `failed` or `abandoned` in the recorder (CF7).

  At every other time T is **in a gap**. That includes the time between `CONNECTED`/`SUBSCRIBED` and T's first snapshot. Book events and trades recorded during a gap are still kept, but a book rebuilt from them is not trusted. A run with no `STOPPED` before the next `STARTED` ended in a crash.

  "Valid" means "not inside a recorded gap". It does **not** mean "verified". Under MD7 a book may disagree with the exchange's best bid/ask for up to `drift_backstop` before a gap is recorded. Every `book.delta` keeps the exchange's `best_bid`/`best_ask`, so replay can find those intervals itself. When doing so, apply W-SENTINEL: a reported bid of `0` or ask of `1` means that side is empty.

  The backtest plan (Phase 3) implements this rule as a pure function. This plan's tests use a test-only helper with the same rule (S14).
- **CF14, wiring market data (for `phase1-runner`, OD13).**
  - **Startup:** open the store, then fold one replay of `market.discovered` and `market.lifecycle_changed` into both `discovery.rehydrate` and `marketdata.rehydrate_universe` (MD11), then `marketdata.start()` (which creates its bus subscription), then the recorder, then discovery's first tick. Market data's subscription must exist before discovery publishes anything.
  - **Shutdown (CF6, CF11):** `discovery.stop()` and `marketdata.stop()` (the feeds; market data publishes `DISCONNECTED(shutdown)` and `STOPPED` while the bus is still open), then `bus.close(drain=True)`, then `recorder.stop()`, then `store.close()`.
  - **Raw retention (MD9):** the runner starts the first real recording with `RecorderConfig(retain_raw_book_events=True)` and switches it to `False` after 24 h. A restart with the changed config is acceptable.
  - **First-run measurement (MD9b, CF20):** the runner must report the following, at least hourly, to a log line and to a small report file under `data/`, which is git-ignored:
    - book events per hour by type, taken from `MarketDataService.stats` (S13)
    - subscribed tokens and open connections
    - the size of the SQLite file plus its WAL
    - growth per day, extrapolated from the last 24 h
    - the share of the store taken by book events against everything else, from a read-only `SELECT type, count(*), sum(length(body)) FROM events GROUP BY type`

    That query is the store plan's to provide. The runner plan should also decide whether to add a free-disk guard that stops the feeds cleanly, in CF6 order, below a threshold.
- **CF15, book validity for live consumers (signals, watchers).** A consumer may trust a token's book only under the CF13 rule, applied live. `best_bid`/`best_ask` are `None` on every `book.snapshot`, because the exchange does not send them there (S5). Consumers compute the best levels from the snapshot's levels, where the best is the last element (W-ORDER). A consumer that needs a stricter check can compare each `book.delta`'s exchange `best_bid`/`best_ask` with its own book, since under MD7 a mismatch can last up to `drift_backstop` without a gap. **That comparison must apply W-SENTINEL:** a reported bid of `0` means no bid, and a reported ask of `1` means no ask.
- **CF16, mirrored flow.** With `tokens_per_market="both"`, the two tokens' deltas are one book seen from both sides (W-MIRROR). Signals must not count the same liquidity or flow twice. WS trades carry `tx_hash` for the Phase 2 Data API join (W-NOWALLET). Whether a trade appears on one token or both is checked in S2 (W-TRADEPAIR).
- **CF17, stale liquidity ranking.** Under MD1, ranking uses `MarketInfo.liquidity` from first discovery. If that proves too stale, a later discovery plan may add a refresh event or `MarketInfo.volume`. Market data would then rank on it without any other change.
- **CF18, WS-observed lifecycle hints.** `market_resolved` frames are dropped (MD5), and the kickoff book clear is only recorded as ordinary book events. If a later plan wants either as a signal (discovery CF10), market data publishes a new observation event that discovery subscribes to. Market data never publishes `market.lifecycle_changed`.
- **CF20, a disk budget for book data (MD9b).** The operator runs locally. The first live run must report the book-event rate, store growth per day, and the share taken by book events versus everything else. A follow-up plan then adds rolling retention for book events (older than N days), sized to the operator's disk budget. That plan should also look at compact storage (compressed payloads, so the repeated 77-digit token ids don't dominate) and MD2's one-token switch once W-ONE is settled.

---

## 1. Goal

Build architecture component 3, **Market Data Feed** (`src/polymake/marketdata/`), plus a small addition to the shared event types in `src/polymake/events/`:
- **New events.** Define `feed.status` (CF1) and `book.tick_size_changed` (MD6), and register both.
- **Subscriptions from the bus.** Consume discovery's `market.discovered` and `market.lifecycle_changed` events from the bus, never importing discovery (hard rule 4). Keep a pure "universe" fold that can be rebuilt from past events (MD11). Subscribe tokens by lifecycle fields only (CF8, MD3), within the moneyline-plus-top-4 scope (MD1), with both tokens per market by default (MD2).
- **Connections.** Run the public CLOB market WebSocket (`wss://ws-subscriptions-clob.polymarket.com/ws/market`, no auth, custom features on, MD5) over up to 20 connections of at most 250 tokens, filled game by game (MD4). This covers subscribe, mid-stream subscribe and unsubscribe, the app-level `PING`, and reconnect with backoff.
- **Events.** Turn frames into `book.snapshot`, `book.delta`, `trade.observed` and `book.tick_size_changed` events with pure functions. Array elements carry their own verbatim `raw` (MD10). Assign a per-token `local_seq` (CF2).
- **Drift.** Keep a pure in-memory book per token that every snapshot replaces. Count mismatches against the exchange's best bid/ask, and resync a token through a re-subscribe only under the slow backstop (MD7).
- **Gaps.** Record every gap as a `feed.status` event, so replay can find gaps from the store alone (CF13).
- **Backpressure.** Keep socket reading separate from publishing, so a slow store gives a recorded gap rather than a stalled socket (MD8).
- **Measurement.** Expose per-type event counts so the first live run can measure book-event rates (MD9b, CF14).

I/O stays at the edges:
- a thin `websockets` adapter behind a small `WsTransport` interface
- pure parsing, mapping, book, universe, scope and sharding functions
- a session core that turns inputs into actions
- an async connection runner and a service that wire these to the `EventBus` with an injected `Clock`

Tests are offline. They use real frames curated from the spike, the way discovery's S2 did.

Out of scope: wallets and the Data API, signals, anything that places orders, the sports WebSocket, the runner/composition root (discovery OD13), and book-event retention (MD9b, CF20).

---

## 2. Contracts (define and merge these first)

**Merge gate 1:** S1 must be merged to `main` before any `marketdata/` step starts in a parallel worktree.

No new `contracts/` Protocol is needed. `WsTransport` is used only inside `marketdata/`, so it lives there (2.4). Market data depends on `EventBus` and `Clock` from `contracts/`, and on `events/`.

### 2.1 `feed.status` (`src/polymake/events/feed.py`, S1)

```python
class FeedName(StrEnum):
    CLOB_MARKET = "clob_market"  # later feeds (sports WS) add members


class FeedStatusKind(StrEnum):
    STARTED = "started"  # a market-data run began (run_id is new)
    CONNECTED = "connected"  # connection open; token_ids = everything it subscribes on connect
    SUBSCRIBED = "subscribed"  # tokens added mid-stream on an open connection
    RESYNC_REQUESTED = (
        "resync_requested"  # tokens declared untrusted; a fresh snapshot is requested
    )
    UNSUBSCRIBED = "unsubscribed"  # tokens removed (lifecycle or scope)
    DISCONNECTED = "disconnected"  # connection lost or closed; all its tokens are in a gap
    STOPPED = "stopped"  # the run ended cleanly


class FeedReason(StrEnum):
    # DISCONNECTED
    SERVER_CLOSE = "server_close"
    CLIENT_CLOSE = "client_close"
    ERROR = "error"
    PING_TIMEOUT = "ping_timeout"
    SHUTDOWN = "shutdown"
    # RESYNC_REQUESTED
    BBO_MISMATCH = "bbo_mismatch"
    CROSSED_BOOK = "crossed_book"
    PARSE_ERROR = "parse_error"
    BACKPRESSURE = "backpressure"
    SNAPSHOT_TIMEOUT = "snapshot_timeout"
    # UNSUBSCRIBED
    LIFECYCLE = "lifecycle"
    SCOPE = "scope"


class FeedStatusPayload(BaseModel):  # frozen, extra="forbid"
    feed: FeedName = FeedName.CLOB_MARKET
    run_id: UUID
    kind: FeedStatusKind
    connection_id: str | None = None  # e.g. "s3.c2": shard 3, connection attempt 2; informational
    token_ids: tuple[str, ...] = ()  # the per-token scope (CF1); sorted ascending, no duplicates
    reason: FeedReason | None = None
    detail: str | None = None  # informational, e.g. a close code "1006"; never branched on


class FeedStatus(EventBase):
    type: Literal["feed.status"] = "feed.status"
    schema_version: Literal[1] = 1
    payload: FeedStatusPayload
```

There is no `PERIODIC` reason, because MD7 has no periodic resync.

Shape rules, enforced by the model:
- **FS1.** For `STARTED` and `STOPPED`: `connection_id is None` and `token_ids == ()`.
- **FS2.** Every other kind needs a `connection_id` and at least one token id.
- **FS3.** `token_ids` must be strictly ascending (sorted, with no duplicates). The producer sorts, so the canonical dump is deterministic.
- **FS4.** When a reason is required:
  - `reason` is required for `RESYNC_REQUESTED`, `UNSUBSCRIBED` and `DISCONNECTED`
  - it must be `None` for `STARTED`, `CONNECTED` and `SUBSCRIBED`
  - for `STOPPED` it is optional (`SHUTDOWN` or `None`)
- **FS5.** The reason must belong to its kind's group, as grouped in the comments above. `STOPPED` may use only `SHUTDOWN`.

The payload has no `raw`, because the event is not externally sourced. The docstring states the CF13 gap rule word for word.

How CF1's wording maps onto the kinds:
- "connected" is `CONNECTED`, and "disconnected" is `DISCONNECTED`.
- "resubscribed/resynced" is `RESYNC_REQUESTED` followed by the token's next `book.snapshot`. The snapshot is the authoritative end of the gap. There is no separate "resynced" event, so the two can never disagree.
- The per-token scope is `token_ids`.

### 2.2 `book.tick_size_changed` (`src/polymake/events/marketdata.py`, S1, MD6)

```python
class TickSizeChangedPayload(BaseModel):  # frozen, extra="forbid"
    token_id: str
    condition_id: str
    old_tick_size: Price  # > 0 (validator)
    new_tick_size: Price  # > 0
    exchange_timestamp_ms: int | None = Field(default=None, ge=0, strict=True)
    raw: str | None = None


class TickSizeChanged(EventBase):
    type: Literal["book.tick_size_changed"] = "book.tick_size_changed"
    schema_version: Literal[1] = 1
    payload: TickSizeChangedPayload
```

There is no `local_seq`: this is not a book change, and O12/CF2 cover book events only. The recorder's raw flag does not strip it, since it is not a `book.snapshot` or `book.delta`. That is fine at about 30 events per 15 minutes.

### 2.3 Registry (`src/polymake/events/registry.py`, S1)

- `FeedStatus` and `TickSizeChanged` join `AnyEvent` and `EVENT_TYPES`.
- `RESERVED_EVENT_TYPES` stays as a constant, now empty (`frozenset()`).
- Existing `schema_version`s are unchanged.

### 2.4 Market-data internal values (merge gate 2, S3)

These are defined in `marketdata/` and not shared. They are listed here because S4 to S13 build on them. **Merge gate 2:** S3 must be merged before S4 to S13 start in parallel worktrees.

- **`config.py`:** `MarketDataConfig` and `ScopeConfig` (S3).
- **`frames.py`:** types only in S3; S4 adds the parser. All frozen. Decimal fields come from strings only (O9).
  - `BookMsg(market, asset_id, timestamp_ms: int | None, hash: str | None, bids: tuple[tuple[Decimal, Decimal], ...], asks: ..., raw: str)`
  - `PriceChangeEntry(asset_id, price, size, side: Side, hash: str | None, best_bid: Decimal | None, best_ask: Decimal | None)` and `PriceChangeMsg(market, timestamp_ms, entries: tuple[PriceChangeEntry, ...], raw)`
  - `LastTradeMsg(market, asset_id, price, size, side: Side | None, fee_rate_bps: str | None, timestamp_ms, transaction_hash: str | None, raw)`
  - `TickSizeMsg(market, asset_id, old_tick_size, new_tick_size, timestamp_ms, raw)`
  - `BestBidAskMsg(market, asset_id, best_bid, best_ask, timestamp_ms, raw)`
  - `NewMarketMsg(market, assets_ids: tuple[str, ...], raw)`
  - `MarketResolvedMsg(market, assets_ids, winning_asset_id: str | None, raw)`
  - `Pong()` and `UnknownMsg(event_type: str, raw)`
  - `Malformed(error: str, raw: str, event_type: str | None, asset_ids: tuple[str, ...])`
  - `Msg` is the union of these.
- **`transport.py`:** the Protocol in S3, the adapter in S12.

```python
class WsClosed(Exception):
    code: int | None
    reason: str


class WsConnection(Protocol):
    async def send(self, text: str) -> None: ...
    async def recv(self) -> str: ...  # raises WsClosed when the connection ends
    async def close(self) -> None: ...  # idempotent


class WsTransport(Protocol):
    async def connect(self, url: str) -> WsConnection: ...  # raises OSError or WsClosed on failure
```

- **`stats.py`:** `MarketDataStats`, plain counters:
  - frames received by message type, and events published by event type
  - dropped messages by reason, and BBO mismatches (`Mismatch` and `Crossed`) by token count and in total
  - resyncs by reason, reconnects, inbound overflows, snapshot-diff levels, and unassigned tokens

  It also keeps `started_at` from the clock. The service exposes it read-only, and it is what the first-run measurement reads (CF14).

---

## 3. Steps

Conventions (as in the foundation and discovery plans):
- **Tests and time.** Market-data tests live in `tests/marketdata/`. Time comes from `FixedClock` / `StepClock` in `tests/conftest.py`, with `T0 = 2026-11-27T12:00:00+00:00`. Tests never sleep or read the real clock. Async waits use `asyncio.wait_for(..., timeout=1)` only as a hang guard.
- **Fixtures.** Fixture frames are referred to by curated file and line (section 4.1). Synthetic variants are made in test code by copying a real fixture frame and changing named fields. They are never written as fixture files.
- **Facts.** `W-*` facts are in section 4.2. A criterion that depends on a fact marked *run 2* or *researcher* is `xfail(strict=True, reason="W-x unsettled")` until it is settled.
- **Done** means `uv run ruff check . && uv run pyright && uv run pytest` passes.

Dependencies:
- S1 goes first (merge gate 1). S2 (fixtures) can run in parallel with S1.
- S3 (merge gate 2) comes after S1.
- S4 needs S2 and S3, and S5 needs S4.
- S6, S7, S8, S9 and S12 need S3 only.
- S10 needs S5 and S6, and S11 needs S10.
- S13 needs S7 to S12, and S14 needs all.

### S1. events: `feed.status`, `book.tick_size_changed`, registry
Files:
- `src/polymake/events/feed.py` (new)
- `src/polymake/events/marketdata.py`
- `src/polymake/events/registry.py`
- `src/polymake/events/__init__.py`
- `tests/events/test_feed_status.py` (new)
- `tests/events/test_marketdata.py`
- `tests/events/test_registry.py`
- new golden files in `tests/fixtures/events/golden/` (`event_id = UUID(int=11..15)`): `feed.status.started.json`, `feed.status.connected.json`, `feed.status.resync_requested.json`, `feed.status.disconnected.json`, `book.tick_size_changed.json`
- `tests/fixtures/README.md`
- `tests/test_architecture.py`, only if the foundation S18.7 `"feed.status"` string guard exists. If it does, allow the string in `events/feed.py` and `events/registry.py`.

Behaviour: as in 2.1 to 2.3.

Acceptance criteria:
1. `FeedStatus(ts=T0, source=MARKETDATA, payload=FeedStatusPayload(run_id=U1, kind=STARTED))` builds. `feed == CLOB_MARKET`, `token_ids == ()`, `type == "feed.status"` and `schema_version == 1`.
2. FS1: `STARTED` with `connection_id="s0.c1"` raises. `STOPPED` with `token_ids=("a",)` raises.
3. FS2: `CONNECTED` with `connection_id=None` raises, and so does `CONNECTED` with `token_ids=()`. `CONNECTED` with `connection_id="s0.c1"` and `token_ids=("a","b")` builds.
4. FS3: `token_ids=("b","a")` raises, and so does `("a","a")`.
5. FS4:
   - `DISCONNECTED` without a reason raises
   - `DISCONNECTED(reason=SERVER_CLOSE, detail="1006")` builds
   - `CONNECTED(reason=SHUTDOWN)` raises
   - `STOPPED(reason=None)` and `STOPPED(reason=SHUTDOWN)` build
6. FS5: `RESYNC_REQUESTED(reason=SERVER_CLOSE)` raises, `UNSUBSCRIBED(reason=BBO_MISMATCH)` raises, `RESYNC_REQUESTED(reason=BACKPRESSURE)` builds and `STOPPED(reason=ERROR)` raises.
7. `FeedStatusPayload` has no `raw` field, and `FeedReason` has no `periodic` member.
8. `TickSizeChanged` with `old_tick_size="0.01"`, `new_tick_size="0.001"`, `exchange_timestamp_ms=1795983603316` and a `raw` builds, and keeps `raw` byte-for-byte. `new_tick_size="0"` raises. The float `0.01` raises (O9).
9. `set(EVENT_TYPES)` is the five foundation types plus `"feed.status"` and `"book.tick_size_changed"`, and `RESERVED_EVENT_TYPES == frozenset()`. Foundation S6 criteria 1, 2 and 6 are updated to match. `parse_event` of a `feed.status` body returns a `FeedStatus`.
10. Every golden file, old and new, parses to the expected class and re-dumps byte-identically. `phase1_sample_stream.jsonl` is unchanged and still round-trips.
11. `FeedStatus`, `FeedStatusPayload`, `FeedStatusKind`, `FeedReason`, `FeedName`, `TickSizeChanged` and `TickSizeChangedPayload` are importable from `polymake.events`.
12. The `feed.status` docstring contains the CF13 rule: it mentions `local_seq`, `RESYNC_REQUESTED`, and that "valid" is not "verified".

**MERGE GATE 1: merge S1 before starting S3 or later in parallel worktrees.**

### S2. fixtures: curate CLOB WS fixtures from the spike (tests only)
Files: `tests/fixtures/clob_ws/*.jsonl` (section 4.1), `tests/fixtures/clob_ws/README.md`, `tests/marketdata/test_clob_ws_fixtures.py`

Behaviour: the tester, together with the operator who owns the spike output, copies selected lines from the two spike `ws.jsonl` files into `tests/fixtures/clob_ws/`. Any helper script is never imported by tests. (S2 used one-off cutting scripts outside the repo. The README records every window and trim exactly, and the S2 review reproduced the cut from it.)

Curation rules:
- **Line format.** Each curated line is one source line, re-written as compact JSON with the keys `recv_ns`, `conn`, `dir` and `data`. `conn` is set to `1` for the game capture, which has none. `data` is never edited, except for the array trim below.
- **Choosing lines.** A curated file is a contiguous window of source lines, filtered to a chosen set of markets (by `market`/`asset_id`). The filter always keeps every `sent` line, every `event` line (`connecting`, `open`, `closed_by_client`, `reconnect_test`) and every `PONG` frame. The README records the window's first and last source line numbers.
- **Trimming arrays.** Array frames (W-ARRAY) may be trimmed to the elements for the chosen markets. The trimmed `data` is `"[" + ",".join(<kept element substrings, verbatim>) + "]"`. The README notes the trim: the frame no longer matches the wire, but each element still does.
- **README.** It records, per file: the source run, the source line range, the conns, the first and last `recv_ns` as ISO UTC, the chosen markets (condition id, token ids and the market question from `manifest.json`), and the trimming notes. It also holds the facts table from section 4.2: *settled* facts copied as given, *S2* facts filled in from the capture, and *run 2* / *researcher* facts marked `UNSETTLED`.
- **Size.** Each file is at most 1.5 MB.
- `polymarket-researcher` copies the facts settled here into `docs/polymarket/clob-market-websocket.md`, citing the run and its date.

Facts measured in S2 from the **full** capture, with the numbers written into the README:
- **W-PAIR:** entries per frame.
- **W-ARRAY:** whether the mid-stream subscribe reply is an array, and whether elements are separated by `,` or `, `.
- **W-TRADEPAIR:** for each `transaction_hash`, on how many tokens `last_trade_price` appeared.
- **W-TICK:** whether a `book` for the same token followed a `tick_size_change`, and how many ms later; whether the token was one of the 120 subscribed.
- **W-NEWMKT:** whether `new_market` frames name subscribed markets.
- **W-DRIFT, which tunes MD7's `drift_backstop`:** under the absolute reading, per token, every mismatch episode. An episode starts at the first `Mismatch`/`Crossed` delta after a `Match` or snapshot. It ends at the next `Match` delta or the next snapshot, whichever comes first, and the end kind is recorded.
  - Report the median, p95, p99 and max duration in ms, and the share ended by a snapshot against a `Match`.
  - Report how many episodes would have lasted longer than 15, 30, 60 and 120 s with no snapshot, and so how many resyncs each `drift_backstop` value would cause in 15 minutes.
  - The README states the default it supports. If it is not 60 s, S3 changes the default after operator sign-off.
- **W-SNAPCHECK:** for each pair of consecutive snapshots of a token with no reconnect between them, whether deltas applied to the first reproduce the second exactly (the spike says 95.5%). Pick one exact case and one non-exact case.

Acceptance criteria:
1. Every file listed in the README exists, and every line in it is a JSON object with exactly the keys `recv_ns`, `conn`, `dir` and `data`, where `dir` is one of `sent`, `recv` or `event`. Every `.jsonl` file in the directory is listed in the README.
2. Each README entry has a source run id (`20261129T201328Z` or `game-nfl-car-tb-2026-12-01-20261130T023953Z`), a source line range, first and last receive times ending in `Z`, and a trimming note (possibly "none").
3. `recv_ns` does not decrease within a file.
4. `session_nba_ml.jsonl` contains, for its market, at least:
   - one `sent` opening frame with `custom_feature_enabled`
   - an array reply containing books for both tokens
   - 200 or more `price_change` frames
   - one `last_trade_price` and one `best_bid_ask`
   - one unprompted mid-stream `book`
   - at least three `PING`/`PONG` pairs
5. `reconnect.jsonl` contains, in order: `closed_by_client`, `reconnect_test`, conn 2 `connecting` and `open`, a `sent` opening frame, an array reply including the chosen tokens, and at least 20 `price_change` frames on conn 2.
6. `midstream_subscribe.jsonl` contains a `sent` frame with `"operation": "subscribe"`, followed by at least one `book` for a token named in it.
7. `tick_size_change.jsonl` contains the two `tick_size_change` frames from source lines 159785 and 159786, and the 50 source lines on either side for that market.
8. `game_nfl_car_tb_initial_dump.jsonl` is the game capture's 2 lines (one `sent`, and one `recv` array of 2 books), untrimmed.
9. `drift_cases.jsonl` holds at least 3 mismatch episodes, including the report's `BUY 0.24x60`. The README marks each episode by line numbers, end kind and duration. (Settled in S2: under the sentinel rule (W-SENTINEL) the capture has **no** real episode that ends with a snapshot or lasts over 60 s. The longest is 13 ms. The file therefore also holds sentinel-literal **artefact** episodes, labelled as such, which are **negative** regression cases: under the correct rule they must give no resync. Positive backstop cases are built from synthetic deltas in S6/S10 tests.)
10. `snapshot_check.jsonl` holds two consecutive snapshots of one token and every delta between them (the exact case). The README also names the non-exact case and how many levels differ.
11. No file contains the case-insensitive strings `authorization`, `cookie`, `api_key`, `apikey`, `secret` or `passphrase`.
12. Every fact in section 4.2 has a value or `UNSETTLED` in the README, and W-DRIFT includes the over-15/30/60/120 s counts.

### S3. marketdata: config and internal types (merge gate 2)
Files:
- `src/polymake/marketdata/config.py`
- `src/polymake/marketdata/frames.py` (types only)
- `src/polymake/marketdata/transport.py` (the Protocol and `WsClosed` only)
- `src/polymake/marketdata/stats.py`
- `tests/marketdata/test_config.py`

Behaviour: frozen pydantic models. No environment variables are read. The fixed behaviour from the decisions is **not** config: custom features always on (MD5), subscribed states and the `accepting_orders` rule (MD3), and no periodic resync (MD7).

Defaults:

| Field | Type | Default | Source |
|---|---|---|---|
| `ws_url` | `str` | `wss://ws-subscriptions-clob.polymarket.com/ws/market` | research note |
| `ping_interval` | `timedelta` | 10 s | W-PING |
| `pong_timeout` | `timedelta` | 30 s (no frame at all, including `PONG`, for this long means the connection is dead) | planner |
| `backoff_initial` / `backoff_max` / `backoff_multiplier` / `backoff_jitter` | `timedelta` / `timedelta` / `Decimal` / `Decimal` | 0.5 s / 30 s / 2 / 0.2 | planner |
| `backoff_reset_after` | `timedelta` | 60 s of stable connection | planner |
| `max_tokens_per_connection` | `int` | 250 | MD4 |
| `max_connections` | `int` | 20 | MD4 |
| `max_tokens_per_frame` | `int` | 100 | MD4 |
| `max_frame_bytes` | `int` | 16 MiB | W-ARRAY (120 full books) |
| `snapshot_timeout` | `timedelta` | 60 s (above W-FIRSTBOOK's 30.2 s max) | W-FIRSTBOOK |
| `max_snapshot_retries` | `int` | 3 | planner |
| `drift_backstop` | `timedelta` | 60 s (tuned from W-DRIFT in S2) | MD7 |
| `min_resync_interval` | `timedelta` | 30 s per token | MD7 (value: planner) |
| `inbound_queue_max` | `int` | 10,000 frames per connection | MD8 |
| `tokens_per_market` | `Literal["both", "first"]` | `"both"` | MD2 |
| `scope` | `ScopeConfig` | see below | MD1 |

`ScopeConfig` fields (MD1):
- `market_types: frozenset[str] = {"moneyline", "spreads", "totals"}`
- `moneyline_types: frozenset[str] = {"moneyline"}`
- `top_n_per_game: int = 4`
- `min_liquidity: Decimal | None = None` (no floor)

Acceptance criteria:
1. `MarketDataConfig()` equals the defaults table field by field. It has no fields named `custom_feature_enabled`, `subscribe_states`, `periodic_resync_interval`, `drift_mismatch_deltas` or `drift_mismatch_window`.
2. `ping_interval >= pong_timeout` raises, and so does `ping_interval < 1s`.
3. These raise: `backoff_initial > backoff_max`, `backoff_jitter` outside `[0, 1)`, and `backoff_multiplier < 1`.
4. `max_tokens_per_frame > max_tokens_per_connection` raises. Any of the three MD4 limits `< 1` raises.
5. `snapshot_timeout < 31s` raises, because it must exceed W-FIRSTBOOK's observed maximum.
6. `drift_backstop <= 0` raises, and so does `min_resync_interval <= 0`.
7. Scope: `top_n_per_game=-1` raises, and `top_n_per_game=0` is accepted (moneylines only). `moneyline_types` that is not a subset of `market_types` raises. `min_liquidity=Decimal("-1")` raises.
8. `MarketDataConfig.model_validate({...})` from a plain dict works, with ISO 8601 durations such as `"PT60S"`, and the model is frozen.
9. `WsClosed(1006, "abnormal")` exposes `code == 1006` and `reason == "abnormal"`. Pyright accepts a fake class as a `WsTransport` (shape test).
10. No module in `marketdata/` imports `polymake.discovery`, `polymake.store` or `polymake.bus`. The foundation S18 guard already covers this; S3 adds one explicit test.

**MERGE GATE 2: merge S3 before starting S4 to S13 in parallel worktrees.**

### S4. marketdata: frame parser (pure)
Files: `src/polymake/marketdata/frames.py`, `tests/marketdata/test_frames.py`

Behaviour: `parse_frame(text: str) -> tuple[Msg, ...]`.
- **Pong.** Exactly `"PONG"` gives `(Pong(),)`.
- **Objects.** A JSON object gives one message, whose `raw` is the whole `text` (CF3).
- **Arrays.** A top-level JSON array gives one message per element, in order. Each element's `raw` is the **exact substring** of `text` for that element (MD10). It is found with `json.JSONDecoder().raw_decode` at each element's start, skipping whitespace and `,`. `"[]"` gives `()`.
- **Numbers.** Numeric fields are read only from JSON strings, into `Decimal`. A JSON number in a price, size, tick or best field gives `Malformed`. `timestamp` strings become `int`.
- **Errors.** An unknown `event_type` gives `UnknownMsg`. A missing `event_type`, non-JSON, or a required field that is missing or of the wrong type gives `Malformed`. `Malformed` keeps whatever `event_type` and asset ids it could read, so S10 can resync those tokens.
- The parser does not range-check prices or validate the book (S5 does).

Acceptance criteria:
1. `parse_frame("PONG") == (Pong(),)`. `parse_frame("pong")` and `parse_frame("")` each give a single `Malformed`.
2. `game_nfl_car_tb_initial_dump.jsonl` line 2's `data` gives two `BookMsg` in array order. For each one, `raw == data[start:end]` for that element's span (checked by `raw in data` and by `json.loads(raw) == json.loads(data)[i]`). `raw` starts with `{` and ends with `}`, and it is not the whole frame.
3. For that first book, `market`, `asset_id`, `timestamp_ms == int(<timestamp string>)` and `hash` equal the source. `bids` and `asks` are Decimal tuples in the order sent, with `bids[0] == (Decimal("0.01"), Decimal("23677"))`.
4. The `price_change` frame from source line 159780 (in `tick_size_change.jsonl`) gives one `PriceChangeMsg` with `timestamp_ms == 1795983603314` and `raw == data`, holding two entries:
   - the first has asset_id `3432…3675`, `price Decimal("0.15")`, `size Decimal("3075.33")`, `side BUY`, `best_bid Decimal("0.25")` and `best_ask Decimal("0.26")`
   - the second has `side SELL` and `price Decimal("0.85")`
5. A `last_trade_price` frame (source line 71, kept in `custom_feature.jsonl`) gives a `LastTradeMsg` with `price Decimal("0.65")`, `size Decimal("10002")`, `side BUY`, `fee_rate_bps "0"`, `timestamp_ms 1795983221375` and the `transaction_hash` string.
6. A `tick_size_change` frame gives `TickSizeMsg(old Decimal("0.01"), new Decimal("0.001"), timestamp_ms 1795983603316)`. A `best_bid_ask` frame gives `BestBidAskMsg`. A `new_market` frame gives `NewMarketMsg` with a tuple `assets_ids`.
7. Synthetic variants of real frames:
   - `event_type` changed to `"foo"` gives `UnknownMsg("foo")`
   - `event_type` removed gives `Malformed`
   - `price` replaced by the JSON number `0.15` gives `Malformed` with `event_type == "price_change"` and the asset ids filled in
   - `"{not json"` gives `Malformed` with `event_type None`
   - a `book` without `bids` gives `Malformed`
8. A `price_change` entry whose `best_bid` key is missing or `""` gives `best_bid=None`. A `book` with `"bids": []` gives `bids=()`.
9. Sweep: every `recv` `data` in every curated fixture parses with no `Malformed` and no `UnknownMsg`.
10. Pure: the same input twice gives equal output, and no global state is touched.

### S5. marketdata: frame-to-event mapping and `local_seq` (pure apart from the clock and the counter)
Files: `src/polymake/marketdata/mapping.py`, `tests/marketdata/test_mapping.py`

Behaviour:
- **`SeqCounter`** implements CF2. `next(token_id) -> int` starts at 1 for each token and increases by exactly 1. One instance lives for one process run. It is never reset by a resync, reconnect, unsubscribe or re-subscribe.
- **`map_message(msg, *, subscribed: Collection[str], seq: SeqCounter, clock: Clock) -> MapResult(events: tuple[EventBase, ...], dropped: Counter[str], resync_tokens: frozenset[str])`.** Every event gets `source=MARKETDATA` and `ts=clock.now()`.
  - **`BookMsg` becomes `BookSnapshot`.** `condition_id` comes from `market` and `local_seq` from `seq.next(asset_id)`. `hash` and `exchange_timestamp_ms` come from the message. Levels keep the order sent. `best_bid` and `best_ask` are **`None`**, because the exchange does not send them on `book` (CF15). `raw` is the message's `raw`, which is the element substring for an array element (MD10).
  - **`PriceChangeMsg` becomes one `BookDelta` per distinct `asset_id`**, in order of each asset's first entry. Each delta's changes are that asset's entries in order (`BUY` is a bid level and `SELL` an ask level, absolute size per W-ABS). `hash`, `best_bid` and `best_ask` come from the asset's last entry. `exchange_timestamp_ms` is the frame `timestamp`. `raw` is the whole frame (CF3).
  - **`LastTradeMsg` becomes `TradeObserved`:**
    - `price`, `size` and `side` from the message
    - `source_ts = datetime(1970,1,1,tzinfo=UTC) + timedelta(milliseconds=timestamp_ms)`, using integer arithmetic
    - `tx_hash = transaction_hash`
    - `trade_id`, `maker_address` and `taker_address` all `None`
    - `origin="clob_ws"` and `raw`
    - no `local_seq`
  - **`TickSizeMsg` becomes `TickSizeChanged`** (MD6).
  - **No event:** `BestBidAskMsg`, `NewMarketMsg` and `MarketResolvedMsg` are counted in `dropped` by kind and logged at DEBUG (MD5). `UnknownMsg`, `Pong` and `Malformed` are counted too.
- **Dropping.**
  - A message or entry for an asset not in `subscribed` is dropped as `unsubscribed_asset`, and uses no `local_seq`.
  - A level or entry with a price outside `[0, 1]` or a negative size is dropped as `invalid_level`, and its asset goes into `resync_tokens`.
  - A trade with size `0` is dropped as `zero_size_trade`.

Acceptance criteria:
1. The game fixture's first book gives a `BookSnapshot` with:
   - `local_seq == 1` and `token_id == asset_id`
   - bids and asks equal to the message's levels, in order
   - `best_bid is None` and `best_ask is None`
   - `raw` equal to the element substring (MD10), and not the whole array
2. CF2: for token A, a snapshot followed by three deltas gives `local_seq` 1, 2, 3 and 4. Token B's first event on the same counter gets 1.
3. CF2: after A's 4 events, a resync snapshot for A gets 5, a following delta gets 6, and after an unsubscribe and re-subscribe the next snapshot gets 7. A new `SeqCounter` (a new run) gives A 1 again.
4. The two-entry `price_change` from S4 criterion 4, with both assets subscribed, gives two `BookDelta`s in entry order. Each has one change, its own entry's `hash`/`best_bid`/`best_ask`, `exchange_timestamp_ms == 1795983603314`, and `raw == data`.
5. A synthetic frame (a real frame with its first entry duplicated at another price) gives one `BookDelta` for that asset with two changes in order, and `hash`/`best_*` taken from the second.
6. With only the first asset subscribed, the same frame gives one `BookDelta` and `dropped["unsubscribed_asset"] == 1`. The unsubscribed asset's counter is untouched.
7. A change with size `"0"` gives `LevelChange(size=Decimal("0"))`.
8. The `last_trade_price` from S4 criterion 5 gives a `TradeObserved` with:
   - `source_ts == datetime(1970,1,1,tzinfo=UTC) + timedelta(milliseconds=1795983221375)` exactly
   - `tx_hash` set, `origin == "clob_ws"` and `raw == data`
   - no `local_seq` used (A's next book event still gets the next number)
9. A synthetic trade with size `"0"` gives no event and `dropped["zero_size_trade"] == 1`.
10. A `tick_size_change` gives `TickSizeChanged(old "0.01", new "0.001")` with `raw`.
11. `best_bid_ask`, `new_market` and `market_resolved` (a synthetic object with the documented fields), `UnknownMsg` and `Malformed` each give no events and one `dropped` count by kind.
12. A synthetic entry with `price "1.5"` is dropped, its asset is in `resync_tokens`, and the other asset's delta is still produced.
13. With `StepClock(T0)`, the events of one call have `ts` `T0`, `T0+1µs`, and so on, in output order.
14. Every produced event satisfies `parse_event(dump_event(e)) == e`.
15. Over the whole of `session_nba_ml.jsonl`, each token's `local_seq` values on its book events are exactly `1..n`.
16. **Tick-size range (added 2026-12-01 after the S3 review).** Frame types carry finite but unbounded decimals, so S4 never range-checks. A `TickSizeMsg` whose `new_tick_size` or `old_tick_size` is not in `(0, 1]` is dropped as `invalid_tick_size`: it is counted in `dropped_by_reason`, no `TickSizeChanged` is built, and no exception escapes. Out-of-range prices or sizes in book levels and price-change entries are dropped per entry as `invalid_level` (criterion 12), while the frame's other entries are still mapped.

### S6. marketdata: book model and drift backstop (pure)
Files: `src/polymake/marketdata/book.py`, `tests/marketdata/test_book.py`

Behaviour:
- **`TokenBook`:**
  - It starts with no base.
  - `apply_snapshot(bids, asks)` replaces the whole book (W-BOOK).
  - `apply_changes(changes)` sets each level to its absolute size, and size 0 removes the level (W-ABS). Removing a missing level does nothing. Before any snapshot, changes are ignored and the result is `NoBase`.
  - `best_bid()` and `best_ask()` give the highest bid and the lowest ask, or `None`.
  - `levels()` gives the bids ascending and the asks descending.
- **`check(book, reported_bid, reported_ask) -> Match | Mismatch(ours, theirs) | Crossed | NoBase`.** `Crossed` means the model's best bid is at or above its best ask, with both present. **Empty-side sentinels (W-SENTINEL, settled in S2 on 2026-12-01):** the exchange reports an empty bid side as `best_bid` `"0"` and an empty ask side as `best_ask` `"1"` (22,590 entries each in the capture). `check()` treats a reported bid of `0` or `None` as "no bid" and a reported ask of `1` or `None` as "no ask", and compares them against the model's empty side. Comparing the sentinels literally gives 45,888 mismatching entries (6.45%, of which only 734 are real) and 46 false backstop episodes over 60 s in the capture. See criterion 17. With the sentinel rule, the capture's 734 real mismatches (0.103%) form 572 episodes that last at most 13 ms, a median of 0.23 ms, and none exceeds 15 s (W-DRIFT). So MD7's `drift_backstop` default of 60 s is confirmed.
- **`diff_levels(book, bids, asks) -> int`:** the number of (side, price) levels whose sizes differ. A level missing on one side counts as a difference.
- **`DriftBackstop(drift_backstop)` (MD7):** one per token.
  - `observe(result, now)`: a `Mismatch` or `Crossed` starts an episode at `now` if none is open. Further mismatches do **not** move the start. `Match` ends the episode. `NoBase` changes nothing. Each `Mismatch`/`Crossed` is counted, by kind.
  - `on_snapshot(now)`: ends any open episode, because a snapshot replaced the book.
  - `due(now) -> bool`: true iff an episode is open and `now - episode_start > drift_backstop` (strictly greater). Because a snapshot or a `Match` ends the episode, "open for longer than the backstop" already means "no snapshot arrived in that time".
  - `last_kind` is the kind of the latest mismatch (`Mismatch` or `Crossed`), used for the resync reason.
  - `clear()` is called when a resync is requested.

  The backstop does not apply `min_resync_interval`; S10 does that.

Acceptance criteria:
1. A snapshot with bids `[(0.08,100),(0.09,250)]` and asks `[(0.99,80),(0.98,40)]` gives `best_bid 0.09` and `best_ask 0.98`.
2. A bids-only snapshot gives `best_ask is None`. An empty snapshot gives `None` on both sides.
3. Absolute reading: a bid at 0.50 for 100, then the change `(BUY, 0.50, 30)`, gives 30 and not 130. `(BUY, 0.50, 0)` removes the level. `(SELL, 0.70, 0)` on a missing level does nothing.
4. A second snapshot drops every level that is not in it.
5. Before any snapshot, `apply_changes` returns `NoBase` and the book stays empty, and `check` returns `NoBase`.
6. `check` gives `Match` when the best levels are equal. It gives `Mismatch(ours=(0.25,0.26), theirs=(0.24,0.26))` for the report's example, built synthetically. It gives `Crossed` for a model with bid 0.60 and ask 0.55.
7. `snapshot_check.jsonl`, exact case: snapshot 1 plus every delta for the token gives `diff_levels` against snapshot 2 of `0`. The non-exact case named in the README gives the README's number.
8. Over `session_nba_ml.jsonl`, the share of `Match` among checked deltas (base present) is `>= 0.99` (W-ABS).
9. W-MIRROR fact test on `game_nfl_car_tb_initial_dump.jsonl`: for every bid level (p, s) of token A there is an ask level (1 − p, s) of token B, and the reverse.
10. `levels()` after deltas gives the bids ascending and the asks descending.
11. `DriftBackstop(60s)`, with mismatches at T0, T0+10s and T0+59s:
    - `due(T0+60s)` is `False` (not longer than 60 s)
    - `due(T0+60s+1µs)` is `True` (the start did not move)
    - the mismatch count is 3
12. A mismatch at T0, then `on_snapshot(T0+30s)`, then a new mismatch at T0+40s: `due(T0+100s)` is `False`, and `due(T0+100s+1µs)` is `True` (the episode restarted at T0+40s).
13. A mismatch at T0 and a `Match` at T0+10s: `due(T0+1h)` is `False`.
14. A `Crossed` result at T0 opens an episode, `due(T0+61s)` is `True` and `last_kind` is `Crossed`. A `NoBase` result opens nothing.
15. After `clear()`, `due` is `False` at any time until a new mismatch arrives.
16. Pure: no I/O, and one token's `TokenBook` or `DriftBackstop` never affects another's.
17. **W-SENTINEL (added 2026-12-01).** `check(<book with no asks>, its best bid, Decimal("1")) == Match`, `check(<book with no bids>, Decimal("0"), its best ask) == Match`, and a reported bid of `0` against a model that **has** a bid gives `Mismatch` (12 such real entries, in 6 frames, exist in the capture). Replaying the Toulouse sentinel entries in `drift_cases.jsonl` (lines 114143–189853 of the source) gives no `Mismatch`.

### S7. marketdata: universe fold and subscription eligibility (pure)
Files: `src/polymake/marketdata/universe.py`, `tests/marketdata/test_universe.py`

Behaviour:
- **Types.** `MarketView(info: MarketInfo, state: LifecycleState | None, accepting_orders: bool | None)`. `Universe(markets: Mapping[market_id, MarketView])`.
- **`apply(universe, event) -> (Universe, warnings)`** is idempotent.
  - `MarketDiscovered` creates the view, or updates `info` (CF9). If the outcome token ids differ, the old view is kept with the warning `identity_conflict`.
  - `MarketLifecycleChanged` sets `state = to_state`, and sets `accepting_orders` when the payload's value is not `None`. **`reason` is never read** (CF8). A lifecycle event for an unknown market gives the warning `orphan` and is ignored. A `RESOLVED` view ignores all later events.
  - Other event types are ignored.
- **`rehydrate_universe(events: Iterable[EventBase]) -> (Universe, RehydrateReport)`** folds `apply` over the events in order (MD11).
- **`eligible(view) -> bool`** (MD3, fixed rule, not config): `state in {WATCHING, ENTRY_WINDOW, IN_PLAY}` and `accepting_orders is not False`.

Tests use `make_discovered` and `make_lifecycle` from `tests/conftest.py`, with real token ids from the fixtures.

Acceptance criteria:
1. `market.discovered` followed by `None→DISCOVERED (accepting True)` gives state `DISCOVERED`, not eligible.
2. `DISCOVERED→WATCHING` makes it eligible. `→ENTRY_WINDOW` and `→IN_PLAY` keep it eligible.
3. A same-state `accepting_orders=False` makes it not eligible. A later same-state `accepting_orders=True` makes it eligible again.
4. A same-state kickoff change with `accepting_orders=None` keeps the previous `accepting_orders`.
5. `→RESOLVED` makes it not eligible. A later `MarketDiscovered` or lifecycle event for that market leaves the view unchanged.
6. `ENTRY_WINDOW→DISCOVERED` (kickoff moved far out) makes it not eligible.
7. A lifecycle event for a market never discovered gives `warnings == ("orphan",)` and no view.
8. A repeat `MarketDiscovered` with the same tokens updates `info` (for example a new `liquidity`). One with different token ids gives `identity_conflict` and keeps the old view.
9. CF8: two event lists that differ only in their `reason` strings fold to equal universes.
10. `rehydrate_universe` over `phase1_sample_stream.jsonl` gives one market, `m1`, `RESOLVED` and not eligible. Book, trade and `feed.status` events in the input are ignored.
11. `rehydrate_universe(events)` equals folding `apply` one event at a time.
12. A market discovered with `accepting_orders=False` that enters `WATCHING` is not eligible until a same-state `accepting_orders=True` arrives.

### S8. marketdata: subscription scope (pure)
Files: `src/polymake/marketdata/scope.py`, `tests/marketdata/test_scope.py`

Behaviour (MD1, MD2):
- **`select_markets(universe, cfg, *, sticky: frozenset[str]) -> frozenset[str]`.**
  - Candidates are eligible markets (S7) whose `sports_market_type` is in `scope.market_types`.
  - Candidates are grouped by `info.game_id`. A market with `game_id=None` is its own group.
  - Per group, the result has every candidate in `moneyline_types`, plus the top `top_n_per_game` other candidates. "Top" means by `liquidity` descending, with `None` last and ties broken by `market_id` ascending, among those with `liquidity >= min_liquidity` when a floor is set. The default is no floor.
  - Sticky: markets in `sticky` (the currently subscribed ones) that are still candidates stay selected, whatever their rank.
- **`tokens_for(markets, universe, cfg) -> frozenset[TokenRef]`**, where `TokenRef(token_id, condition_id, market_id, game_id)`. It gives both outcome tokens (`tokens_per_market="both"`, the default), or only `outcomes[0]` when the config is `"first"`.

Acceptance criteria (synthetic `MarketInfo`s with real-looking ids):
1. One NFL game with 1 moneyline, 30 spreads and 25 totals, all eligible and with distinct liquidities, under the defaults: the moneyline plus the 4 highest-liquidity spreads or totals. That is 5 markets and 10 tokens.
2. The same game with `top_n_per_game=0` gives only the moneyline. With `top_n_per_game=100` it gives all 56.
3. A soccer game with 3 moneyline markets and 8 lines gives 3 + 4 = 7 markets and 14 tokens.
4. `min_liquidity=Decimal("1000")` with only 2 lines at or above 1000 gives the moneyline plus those 2.
5. Ties in liquidity are broken by `market_id` ascending. `liquidity=None` ranks below every value.
6. Sticky: a spread selected at T1 stays selected after a higher-liquidity spread of the same game becomes eligible at T2 (it is in `sticky`), giving 6 markets. Once the sticky spread is no longer eligible (for example `accepting_orders=False`), it drops out.
7. A market whose `sports_market_type` is outside `market_types` (for example `"first_half_spreads"`) is never selected.
8. A non-eligible market (`DISCOVERED`, `RESOLVED`) is never selected, even when sticky.
9. `game_id=None`: a moneyline market is selected, and a lone spread is selected as the top 1 of its own group.
10. `tokens_per_market="first"` gives one token per market, `outcomes[0]`. The default gives both.
11. Pure and deterministic: the same inputs give the same set, whatever order the universe mapping was built in.

### S9. marketdata: shard planner and outgoing frames (pure)
Files: `src/polymake/marketdata/shards.py`, `src/polymake/marketdata/protocol.py`, `tests/marketdata/test_shards.py`, `tests/marketdata/test_protocol.py`

Behaviour (MD4, MD5):
- **`plan_shards(desired: frozenset[TokenRef], current: Mapping[int, frozenset[str]], cfg) -> ShardPlan(add: Mapping[int, tuple[str, ...]], remove: Mapping[int, tuple[str, ...]], new_shards: tuple[int, ...], close: tuple[int, ...], unassigned: tuple[str, ...])`.**
  - Tokens already on a shard **never move**.
  - Removed tokens leave their shard, and a shard left empty is closed.
  - New tokens are grouped by game (`game_id`, or `condition_id` when it is `None`), in `(game key, condition_id, token_id)` order. Each game goes to:
    1. the first shard already holding that game's tokens, if it has room
    2. otherwise the shard with the most room that can take the whole game
    3. otherwise a new shard (the lowest unused id), if fewer than `max_connections` are open
    4. otherwise it is split across the shards that have room

    Anything still left over is `unassigned`.
- **`protocol.py`** builds compact JSON, using the key `assets_ids`:
  - `opening_frames(tokens, cfg)` gives `{"assets_ids": [<= max_tokens_per_frame>], "type": "market", "custom_feature_enabled": true}`, followed by `{"assets_ids": [...], "operation": "subscribe"}` for the remaining chunks. Custom features are always on (MD5).
  - `subscribe_frames(tokens, cfg)` and `unsubscribe_frames(tokens, cfg)` are chunked the same way.
  - `PING = "PING"`.

Acceptance criteria:
1. Three games of 4 tokens each, `max_tokens_per_connection=8`, from empty: shard 0 gets games 1 and 2 (8 tokens), shard 1 gets game 3, and `new_shards == (0, 1)`.
2. Adding 2 tokens of game 3 puts them on shard 1. No existing token moves.
3. Removing all of game 3 gives `remove[1]` with its tokens and `close == (1,)`.
4. With `max_connections=1`, 12 tokens and `max_tokens_per_connection=8`: 8 tokens are assigned, `unassigned` holds the last game's 4 tokens in order, and no new shard opens.
5. A single game of 10 tokens with `max_tokens_per_connection=8` is split 8 + 2 over two shards.
6. Determinism: the same inputs in any insertion order give equal plans.
7. Under the defaults (250/20/100), 600 tokens across 60 games of 10 tokens from empty use 3 shards (250, 250, 100), and every game sits on one shard.
8. `opening_frames` of 250 tokens with `max_tokens_per_frame=100` gives 3 frames:
   - frame 1 parses to the keys `{"assets_ids", "type", "custom_feature_enabled"}`, with 100 ids, `type == "market"` and `custom_feature_enabled is True`
   - frames 2 and 3 have `"operation": "subscribe"`, with 100 and 50 ids
   - every token appears exactly once
9. `unsubscribe_frames(["a"])` parses to `{"assets_ids": ["a"], "operation": "unsubscribe"}`.
10. The opening frame's key set equals that of the spike's sent opening frame (the first `sent` line of `session_nba_ml.jsonl`).

### S10. marketdata: session core (pure apart from the clock and the counter)
Files: `src/polymake/marketdata/session.py`, `tests/marketdata/test_session.py`

Behaviour: `SessionCore(shard_id, run_id, cfg, seq: SeqCounter, clock)` holds one connection's token set and per-token state:
- `awaiting_snapshot`, with since when and the retry count
- `TokenBook` and `DriftBackstop`
- the time of the last resync

It does no I/O. Every method returns `Actions(send: tuple[str, ...], publish: tuple[EventBase, ...])`, and the runner (S11) carries them out in order. `feed.status` events are built here with `clock.now()`.

Methods:
- **`on_connected(conn_id)`:** sends `opening_frames(all tokens)`, publishes `CONNECTED(token_ids=all)`, and marks every token awaiting. It resets every book and backstop.
- **`on_frame(msgs)`:** maps each message (S5) and publishes in order.
  - **A snapshot:** compares it with the previous book and adds `diff_levels` to stats, then replaces the book, clears the awaiting flag and calls `backstop.on_snapshot`.
  - **A delta for a token that is not awaiting:** applied and checked (S6), with the result fed to `backstop.observe`. Mismatches are counted in stats and **trigger no resync on their own** (MD7). They are recorded because each `book.delta` carries the exchange's `best_bid`/`best_ask`.
  - **A delta for an awaiting token:** still published, but not applied or checked.
  - **Parse errors:** `MapResult.resync_tokens`, and the asset ids of a `Malformed` `book` or `price_change`, cause an immediate resync with `PARSE_ERROR`.
- **`on_tick()`, called at least once a second:**
  - **Drift backstop:** any non-awaiting token whose `backstop.due(now)` is true, and whose last resync was at least `min_resync_interval` ago, is resynced. The reason is `BBO_MISMATCH`, or `CROSSED_BOOK` if `last_kind` is `Crossed`. The backstop is checked on the tick, not only on deltas, so a token that goes quiet while mismatched is still caught.
  - **Snapshot timeout:** a token that has been awaiting for at least `snapshot_timeout` is resynced with `SNAPSHOT_TIMEOUT`, while its retries are below `max_snapshot_retries`. After that, one ERROR is logged and the token is counted; it stays in a gap until the next connect.
  - There is no periodic resync (MD7).
- **Requesting a resync of a token set:**
  - publishes `RESYNC_REQUESTED(tokens, reason)`
  - sends `unsubscribe_frames(tokens)` and then `subscribe_frames(tokens)`. Whether the unsubscribe is needed is W-RESUB (run 2); until then both are sent
  - marks the tokens awaiting, calls `backstop.clear()`, and sets the last-resync time
- **`add_tokens(tokens)`:** while connected, sends `subscribe_frames`, publishes `SUBSCRIBED` and marks the tokens awaiting. While not connected, it only records them, and the next `on_connected` covers them.
- **`remove_tokens(tokens, reason)`:** while connected, sends `unsubscribe_frames` and publishes `UNSUBSCRIBED(reason)`. It forgets the tokens' state. Later frames for them are dropped by S5 as `unsubscribed_asset`.
- **`on_disconnected(reason, detail)`:** publishes `DISCONNECTED(all tokens, reason, detail)` and marks every token awaiting.
- **`on_overflow()`:** resyncs every token with `BACKPRESSURE` (MD8). This is not subject to `min_resync_interval`.
- **`on_stop()`:** publishes `DISCONNECTED(all tokens, SHUTDOWN)` if connected.

Acceptance criteria (tokens `a` and `b` are the two `session_nba_ml.jsonl` tokens; `StepClock(T0)` unless stated):
1. `on_connected("s0.c1")` with `{a,b}` sends exactly one opening frame containing both, and publishes one `CONNECTED(token_ids=sorted((a,b)), connection_id="s0.c1")`.
2. The fixture's array reply publishes `BookSnapshot`s for a and b with `local_seq == 1`, and neither is awaiting any more.
3. The fixture's first 200 frames after the reply publish events in frame order. Each token's `local_seq` is contiguous, and there is no `RESYNC_REQUESTED`.
4. `add_tokens({c})` while connected sends one `operation: subscribe` frame with `c` and publishes `SUBSCRIBED((c,))`. While disconnected it sends and publishes nothing, and the next `on_connected` opening frame holds a, b and c.
5. `remove_tokens({a}, LIFECYCLE)` sends `{"assets_ids":[a],"operation":"unsubscribe"}` and publishes `UNSUBSCRIBED((a,), reason=LIFECYCLE)`. A later frame for `a` publishes nothing.
6. With a `FixedClock` moved by the test, after a snapshot for `a` at T0:
   - three synthetic deltas whose reported best bid disagrees with the model arrive at T0+1s, T0+2s and T0+3s, and are published with no `RESYNC_REQUESTED`
   - `stats` counts 3 mismatches
   - `on_tick()` at T0+61s publishes nothing (the episode started at T0+1s, so 60 s have not been exceeded)
   - `on_tick()` at T0+61s+1µs publishes `RESYNC_REQUESTED((a,), BBO_MISMATCH)`, sends an unsubscribe then a subscribe frame for `a`, and marks `a` awaiting
7. As in 6, but an unprompted snapshot for `a` arrives at T0+30s: no `on_tick()` up to T0+120s publishes a resync.
8. As in 6, but a `Match` delta arrives at T0+20s: no resync at T0+70s.
9. `min_resync_interval`: after the resync in 6, the new snapshot arrives at T0+62s and a new mismatch episode starts at T0+63s. `on_tick()` at T0+124s resyncs again (about 62 s after the last one, which is above 30 s). With `min_resync_interval=120s` instead, the same tick publishes nothing, and a resync follows at the first tick at or after T0+181s+1µs.
10. A token that goes quiet while mismatched (no frames after T0+1s) is still resynced by `on_tick()` at T0+61s+1µs.
11. `drift_cases.jsonl` episodes replayed through the core (with the clock set from `recv_ns`), using the sentinel rule, give **zero** `RESYNC_REQUESTED(BBO_MISMATCH | CROSSED_BOOK)` events for `drift_backstop = 60s`. The README states this expected count; the literal rule would give 2, from the Toulouse artefact pair. `SNAPSHOT_TIMEOUT` resyncs caused by the file's segment gaps are not counted.
12. Snapshot timeout (`FixedClock`), with `a` awaiting since T0:
    - `on_tick()` at T0+59s does nothing
    - at T0+60s it gives `RESYNC_REQUESTED((a,), SNAPSHOT_TIMEOUT)` and the resubscribe frames
    - after 3 retries with no snapshot, the next timeout gives no action, one ERROR log and a stats count
13. `on_disconnected(SERVER_CLOSE, "1006")` publishes `DISCONNECTED(sorted((a,b)), SERVER_CLOSE, detail="1006")`. After `on_connected("s0.c2")`, a snapshot for `a` gets the next `local_seq`, not 1 (CF2).
14. Parse errors:
    - an S5 `invalid_level` on `a` gives an immediate `RESYNC_REQUESTED((a,), PARSE_ERROR)`
    - a `Malformed` `price_change` with asset ids `(a,b)` gives `RESYNC_REQUESTED((a,b), PARSE_ERROR)`
    - a `Malformed` frame without asset ids gives no resync, only a stats count
15. An unprompted snapshot that differs from the model by 3 levels replaces the model and adds 3 to `stats.snapshot_diff_levels`. No `feed.status` is published.
16. `on_overflow()` publishes `RESYNC_REQUESTED(sorted(all), BACKPRESSURE)`, even if a resync happened less than `min_resync_interval` ago.
17. Over 24 simulated hours of ticks with no mismatches and no awaiting tokens, nothing is resynced (there is no periodic resync).
18. CF13: for every published sequence in criteria 1 to 17, the S14 helper's gap rule gives "valid" from each snapshot to the next `RESYNC_REQUESTED`, `DISCONNECTED` or `UNSUBSCRIBED` for that token.
19. Every `feed.status` built satisfies FS1 to FS5.
20. **Empty scope publishes nothing (added 2026-11-30 after the S1 review).** `on_stop`, `on_disconnected`, `on_overflow` and any resync publish no `feed.status` when the token set they would report is empty. For example, after every token of a shard is removed (`UNSUBSCRIBED` already ended their validity), stopping or disconnecting that shard publishes nothing and raises nothing.
21. **Parse-error tokens are cleaned (added 2026-11-30).** The asset ids taken from a `Malformed` frame are intersected with this core's current token set and de-duplicated with `tuple(sorted(set(...)))` before a `RESYNC_REQUESTED(PARSE_ERROR)`. Repeated ids give one entry. Ids this core does not hold are ignored, so another shard's tokens are never marked as in a gap. An empty result means no resync.
22. **Parse-error loop is bounded (MD12, added 2026-12-02).** Each token counts consecutive parse-error resyncs; a snapshot for it with no parse error resets the count to 0. A parse error on a token that is already awaiting:
    - from a `book` (a `Malformed` book, or a snapshot with an `invalid_level`) counts and resyncs again, because it is the failed reply
    - from a `price_change` neither counts nor resyncs, because the token is already in a gap
23. **Fail loudly (MD12).** When a token's count would exceed `max_snapshot_retries` (default 3, so on the 4th consecutive failure), `on_frame` sends no further resync for it and returns `Actions(fatal=<detail>)`, where the detail names the event type and the token. `Actions.fatal` is `None` otherwise. The core publishes nothing extra; S13 stops the service.
24. **Frames after disconnect are ignored (added 2026-12-02).** `on_frame` while not connected returns empty `Actions` and uses no `local_seq`, so nothing is published after `DISCONNECTED`.
25. **Opening frame is never skipped (added 2026-12-02).** If `on_connected` ran with an empty token set (no opening frame sent), the next `add_tokens` sends `opening_frames` (with `type: market` and `custom_feature_enabled: true`, MD5) instead of a bare subscribe frame.

### S11. marketdata: connection runner (async: reader, pinger, processor, reconnect)
Files: `src/polymake/marketdata/connection.py`, `tests/marketdata/test_connection.py`, `tests/marketdata/fakes.py` (test-only `ScriptedWsTransport`)

Behaviour: `ShardConnection(shard_id, core: SessionCore, transport: WsTransport, publish: Callable[[EventBase], Awaitable[None]], clock, cfg, *, sleep=asyncio.sleep, rng: Callable[[], float] = random.random)`.
- **`async run()`, per attempt:**
  - connect, call `core.on_connected`, and carry out the actions (send, then publish)
  - run three tasks:
    - the **reader** calls `recv()` in a loop and appends each frame to a bounded inbound queue of `inbound_queue_max` frames. It **never awaits the bus** (MD8). On overflow it clears the queue, counts the overflow and sets an overflow flag
    - the **pinger** sends `PING` every `ping_interval`. If no frame at all has arrived for `pong_timeout`, it declares the connection dead (`PING_TIMEOUT`)
    - the **processor** pops a frame, runs `parse_frame` and then `core.on_frame`, and carries out the actions, awaiting `publish` for each event. If the overflow flag is set, it calls `core.on_overflow()` first. It calls `core.on_tick()` at least once a second
- **Errors and backoff.** On `WsClosed` or another error, the runner calls `core.on_disconnected(reason, detail)`, carries out the actions, and waits through `sleep`. The wait is `min(backoff_max, backoff_initial × multiplier^k) × (1 + backoff_jitter × (2·rng() − 1))`. `k` resets after a connection that stayed up for `backoff_reset_after`. Then it reconnects.
- **Failed connects.** A failed `connect` is one more backoff step. No extra `DISCONNECTED` is published, because the gap is already open.
- **`async stop()`** is idempotent. It ends `run` within one event-loop turn, even during a backoff sleep. It calls `core.on_stop()` and publishes its actions, then closes the connection and never reconnects.
- **`BusClosedError`.** If `publish` raises it, the runner closes the connection and `run` returns without publishing anything more.
- **`ScriptedWsTransport`** takes one script per attempt, made of:
  - `Recv(text)`, from the `recv` lines of a curated fixture
  - `AwaitSend(predicate)`
  - `Close(code, reason)`
  - `ConnectError()`

  It records every sent frame with its clock time.

Acceptance criteria (a fake `sleep` advances a `FixedClock` by the requested time):
1. One attempt scripted from `session_nba_ml.jsonl` (`AwaitSend(opening)`, then its `recv` frames): the first frame sent is the opening frame. The published events equal those of S10 criterion 3 for the same frames. `PONG` frames publish nothing.
2. `PING` is sent every `ping_interval`: sent `PING`s are 10 s apart while frames keep flowing.
3. A script that goes silent for 30 s gives `DISCONNECTED(PING_TIMEOUT)`, then a reconnect attempt.
4. `Close(1006, "")` gives `DISCONNECTED(SERVER_CLOSE, detail="1006")`. With `rng` returning 0.5 (no jitter), the backoff sleeps across 6 consecutive failures are `0.5, 1, 2, 4, 8, 16` s, and the 7th is capped at 30. With `rng` returning 1.0, the first sleep is `0.6`.
5. After a connection that stayed up 60 s and then closed, the next backoff sleep is 0.5 again.
6. Two `ConnectError`s, then success: exactly one `DISCONNECTED` (the original drop), then one `CONNECTED`, and the opening frame lists the current tokens.
7. Two attempts, **attempt 1 = `session_nba_ml.jsonl` and attempt 2 = the conn-2 part of `reconnect.jsonl`** (together they are one contiguous conn-1 to conn-2 sequence; S2 review), publish for the chosen tokens: `CONNECTED`, snapshots (`local_seq` 1), deltas, `DISCONNECTED` (as scripted), `CONNECTED`, then snapshots whose `local_seq` continues from the last delta.
8. Backpressure (MD8): `inbound_queue_max=5`, a `publish` that blocks on an `asyncio.Event`, and a script that delivers 8 frames before the event is set:
   - the reader receives all 8 without waiting on the publisher
   - `stats.inbound_overflows == 1`
   - the next `feed.status` published is `RESYNC_REQUESTED(all tokens, BACKPRESSURE)`, followed by resubscribe frames being sent
9. `stop()` during a backoff sleep: `run` returns within the hang guard, nothing is published after the sleep is interrupted, and no connect is attempted afterwards. `stop()` while connected publishes `DISCONNECTED(SHUTDOWN)` as its last event. A second `stop()` raises nothing.
10. `publish` raising `BusClosedError`: `run` returns, the connection is closed, and nothing more is published or sent.
11. With the clock advanced 62 s while connected and a token mismatched, `core.on_tick()` is called at least once a second, so the drift backstop of S10 criterion 10 fires through the runner.
12. The reader, pinger and processor tasks are all finished after `run` returns. No task leaks (checked with `asyncio.all_tasks()`).
13. **Interface details (added 2026-12-02, settled while writing S11 tests).**
    - The constructor also takes keyword-only `stats: MarketDataStats`; the runner increments `stats.inbound_overflows`.
    - `sleep` is the only way the runner waits (backoff, ping interval, the 1 s tick), so a fake clock drives everything. The first `PING` is sent one `ping_interval` after connect. Timeouts fire at `>=` the configured value, measured from the last frame received.
    - Any error other than `WsClosed` or a ping timeout gives `DISCONNECTED(ERROR, detail="<ExceptionType>: <message>")`. Frames still queued at disconnect are dropped. `stop()` also ends `run` while `connect` is pending.
14. **`async apply(actions)` (for S13).** Carries out actions produced outside the runner (from `core.add_tokens` / `core.remove_tokens`): sends their frames if connected (otherwise the frames are dropped; the core has already recorded the change and sends the right opening frame on the next connect), then publishes their events.
15. **Fatal hand-off (MD12).** When actions from `on_frame`, `on_tick` or `on_overflow` have `fatal` set, it publishes their events, then carries out `core.on_disconnected(ERROR, fatal)`, closes the connection, sets `self.fatal = <detail>`, and `run()` returns without reconnecting. S13 sees the task finish with `fatal` set and stops the other shards with `stop(reason=ERROR, detail=...)`.
16. **`async stop(reason=SHUTDOWN, detail=None)`.** With the default it behaves as above (`core.on_stop()`). With `reason=ERROR` it publishes `DISCONNECTED(ERROR, detail)` instead of `SHUTDOWN` (via `core.on_disconnected`).
17. **One ordered output per shard (added 2026-12-02 after the S11 review).** Every place that carries out actions (`on_connected`, the processor, the DISCONNECTED carry, `apply`, `stop`) takes one per-shard `asyncio.Lock` right after the actions are computed, with no await in between. So publish order and wire order equal compute order (FIFO), and a disconnect waits for the processor to finish carrying out its current actions, so no numbered event is dropped. Each processor pass handles overflow first, then a due tick, then one frame, re-checking overflow every pass. The runner has four tasks: reader, pinger, processor and a 1 s ticker.
18. **No lost DISCONNECTED (added 2026-12-02).** Actions computed but not yet published when `stop()` interrupts are published by `stop()` before its own; `self.fatal` is set before publishing. A cancelled `close()` is retried by the next `close()`. A second, concurrent `stop()` waits for the first. The pong timeout is measured from the later of the last frame and the end of the `on_connected` carry. After a stall the next `PING` is scheduled `ping_interval` from now (no burst).
19. **Counters (added 2026-12-02).** The runner adds 1 to `stats.reconnects` on every successful connect after the first. `SessionCore.on_frame` adds 1 to `stats.frames_by_type[<message type>]` per parsed message (S10). `events_by_type` is counted by S13's publish wrapper, after a successful publish.

### S12. marketdata: `websockets` transport adapter and live smoke test
Files: `src/polymake/marketdata/transport.py`, `tests/marketdata/test_transport.py`, `tests/marketdata/test_live_smoke.py`

Behaviour: `WebsocketsTransport(cfg, *, connect_fn=websockets.asyncio.client.connect)` implements `WsTransport`.
- It calls `connect_fn(url, ping_interval=None, max_size=cfg.max_frame_bytes, open_timeout=10, close_timeout=5, user_agent_header="polymake/<version>")`. Library pings are off, because the app-level `PING` is used (W-PING).
- It sends no auth headers or cookies, and reads no environment variables.
- `recv()` returns `str`, decoding `bytes` as UTF-8. `ConnectionClosed` becomes `WsClosed(code, reason)`.

Acceptance criteria:
1. With a fake `connect_fn` that records its kwargs: `ping_interval is None`, `max_size == cfg.max_frame_bytes`, and the user agent starts with `polymake/`. No headers include `Authorization` or `Cookie`.
2. A fake connection whose `recv` returns `b"PONG"` gives `"PONG"`. One that raises `ConnectionClosedError(rcvd=Close(1006, ""))` makes `recv()` raise `WsClosed` with `code == 1006`.
3. Calling `close()` twice raises nothing.
4. `@pytest.mark.live`, excluded by default (hard rule 3):
   - the test fetches one open game market's two `clobTokenIds` from Gamma (`/markets/keyset?closed=false&limit=1&sports_market_types=moneyline`, using `httpx` directly in the test)
   - it connects through `WebsocketsTransport` and sends the S9 opening frame
   - a `book` arrives for both tokens within 35 s (W-FIRSTBOOK)
   - after a `PING`, a `PONG` arrives within 15 s
   - every frame parses with no `Malformed` (S4)
5. `@pytest.mark.live`: a `MarketDataService` (S13) with a fake bus runs for 20 s on those two tokens. It publishes `STARTED`, `CONNECTED` and two snapshots with `local_seq == 1`. On `stop()` it publishes `DISCONNECTED(SHUTDOWN)` and then `STOPPED`, and `stats` shows events per type greater than 0 for `book.snapshot`.

### S13. marketdata: service (bus consumer, reconciler, lifecycle of connections)
Files: `src/polymake/marketdata/service.py`, `tests/marketdata/test_service.py`

Behaviour: `MarketDataService(bus: EventBus, clock: Clock, cfg, transport: WsTransport, *, universe: Universe | None = None, sleep=asyncio.sleep, rng=random.random, run_id: UUID | None = None)`.
- **Clock.** The clock is wrapped in a `MonotonicClock`, so every market-data event has a `ts` that does not decrease. This keeps replay order (`ts`, `seq`, O4) consistent with publish order.
- **`async start()`:**
  - publishes `STARTED(run_id)`
  - subscribes `bus.subscribe(MarketDiscovered, MarketLifecycleChanged, name="marketdata.universe", policy=BLOCK)`
  - reconciles once from the given universe (MD11)
  - starts a task that applies each bus event (S7) and reconciles
  - calling it twice raises `RuntimeError`
- **Reconcile:**
  - `select_markets` (S8, with `sticky` = the markets currently subscribed) feeds `tokens_for`, which feeds `plan_shards` (S9)
  - new shards get a `SessionCore` and a `ShardConnection` task
  - `add` and `remove` are applied through the cores. The remove reason is `LIFECYCLE` when the market is no longer eligible, and `SCOPE` otherwise
  - closed shards are stopped
  - `unassigned` tokens are logged at ERROR once per reconcile, with the count, and counted in stats
- **Publishing.** Connections publish through `bus.publish`.
- **Rate log (MD9b).** Once an hour by the clock, the service logs one INFO line on `polymake.marketdata` with the events published per type over the last hour, the tokens subscribed, the connections open, and the BBO mismatches and resyncs by reason.
- **`async stop()`** is idempotent. It stops the universe task and closes the subscription, then stops every connection (each publishes `DISCONNECTED(SHUTDOWN)`), then publishes `STOPPED(reason=SHUTDOWN)`. All of this happens while the bus is still open (CF6, CF14).
- **`BusClosedError`** from the subscription or a publish ends the service cleanly, and `stop()` then raises nothing.
- **`stats`** exposes the merged `MarketDataStats`, which CF14's first-run measurement reads.
- **Runbook note (MD9)**, in the `service.py` docstring: raw retention for book events is the recorder's `retain_raw_book_events`, not a market-data setting. Keep it `True` for the first 24 h of real recording, then set it to `False`. Discovery, trade, tick-size and `feed.status` events always keep `raw`. Book-event retention is a later store/runner plan (MD9b, CF20).

Tests use `InProcessBus` (or a recording fake bus where noted) and `ScriptedWsTransport`.

Acceptance criteria:
1. `start()` publishes exactly one `STARTED` with the service's `run_id`, before any other market-data event. Calling `start()` twice raises `RuntimeError`.
2. A pre-hydrated universe with 2 `WATCHING` moneyline markets (4 tokens) gives one connection, whose opening frame holds the 4 tokens, and one `CONNECTED`.
3. Publishing `MarketDiscovered` and `None→DISCOVERED→WATCHING` for a third market on the bus gives an `operation: subscribe` frame for its 2 tokens on the existing connection, and one `SUBSCRIBED`.
4. For that market:
   - a same-state `accepting_orders=False` gives an unsubscribe frame and `UNSUBSCRIBED(LIFECYCLE)`
   - `accepting_orders=True` subscribes it again
   - `→RESOLVED` unsubscribes it, and later events for it change nothing
5. With `max_tokens_per_connection=4`, the third market opens a second connection (`CONNECTED` with a `connection_id` starting `s1.`).
6. MD1 over the bus: a game whose 1 moneyline and 6 spreads enter `WATCHING` together subscribes 5 markets (10 tokens). A 7th spread entering later with the highest liquidity is added, giving 6 markets, and none of the first 5 is removed (sticky).
7. `stop()` publishes one `DISCONNECTED(SHUTDOWN)` per connection and then `STOPPED`, in that order. Nothing is published after `stop()` returns. The `marketdata.universe` subscription is closed, so a later `bus.publish(lifecycle)` does not block on it. A second `stop()` raises nothing.
8. Closing the bus while the service runs ends it. `stop()` afterwards raises nothing and publishes nothing.
9. `MonotonicClock`: with an injected clock that returns T5 and then T3, the second event's `ts == T5`.
10. Every published event's `source == MARKETDATA`.
11. Rate log: with the clock advanced 1 h after the `session_nba_ml.jsonl` script runs, exactly one INFO line is logged. Its per-type counts equal `stats` and equal the number of events of each type the fake bus received.
12. Architecture: `polymake.marketdata.service` imports nothing from `polymake.discovery`, `polymake.store`, `polymake.bus` or `polymake.execution`.
13. **Stop on fatal (MD12, added 2026-12-02).** When any shard's core returns `Actions(fatal=detail)`, the service logs one CRITICAL line with the detail, stops every connection, publishes `DISCONNECTED(ERROR, detail)` for each connected shard's tokens and then `STOPPED`, and does not reconnect. Discovery is unaffected.
14. **Batching and small details (added 2026-12-03, settled while writing S13 tests).**
    - The service applies every event already waiting on its subscription before it reconciles once. So markets that arrive in one discovery burst are ranked together, and the top N by liquidity win whatever their arrival order (stickiness only then protects them). No timer or debounce.
    - Logs use `logging.getLogger(__name__)`. The hourly rate line is one INFO record listing `<type>=<count>` for the last hour; the window resets after each line.
    - On MD12 fatal every shard gets the same `DISCONNECTED(ERROR, detail)`, and `STOPPED` carries no reason. After a fatal stop, `stop()` is a no-op. `stop()` before `start()` is a no-op.
15. **Never stall the bus (added 2026-12-03 after the S13 review).** The task that reads the `marketdata.universe` subscription only folds events into the universe and sets a flag; it never awaits `bus.publish`. A separate task waits for the flag and reconciles (a burst is folded before it runs, which gives criterion 14's batching). A `stop()` that arrives while `start()` is publishing `STARTED` makes `start()` return without subscribing or opening shards. A shard task that ends with any exception other than cancellation takes the fatal path with detail `"<Type>: <message>"`.

### S14. integration: market data through the real bus, recorder and SQLite store (tests only)
Files: `tests/integration/test_marketdata_record.py`, `tests/integration/gaps.py` (the test-only CF13 helper)

Behaviour:
- **Wiring.** The test wires `MarketDataService` (with `ScriptedWsTransport` over `session_nba_ml.jsonl` and `reconnect.jsonl`), `InProcessBus`, `Recorder` and `SqliteEventStore` in `tmp_path`, following CF14. The only wiring is in the test.
- **Discovery events** are synthetic `MarketDiscovered` and lifecycle events built from the fixture market's real token ids and condition id, and published by the test.
- **`gaps.py`** implements CF13 as a pure function. Its input is the replayed events. Its output is the valid intervals per token.

Acceptance criteria:
1. **Session run.** Start the recorder and the service, publish `market.discovered` and `→WATCHING`, let the script run out, and shut down in CF14 order (`service.stop()`, `bus.close(drain=True)`, `recorder.stop()`, `store.close()`):
   - the store holds, in replay order: `STARTED`, `CONNECTED` (both tokens), snapshots (`local_seq == 1`), deltas and trades, `DISCONNECTED(SHUTDOWN)`, `STOPPED`
   - every event passes `parse_event`, and `duplicate_conflicts == 0`
2. Each token's `local_seq` values in the store are exactly `1..n`.
3. `gaps.py` over the replay says each token is valid from its first snapshot to `DISCONNECTED(SHUTDOWN)`, and in a gap before that.
4. **Reconnect run** (two attempts: `session_nba_ml.jsonl` then the conn-2 part of `reconnect.jsonl`): `DISCONNECTED`, then `CONNECTED`, then new snapshots whose `local_seq` continues. `gaps.py` reports exactly one gap per token, from the disconnect to its next snapshot.
5. **Raw.** With the default config, a snapshot's `raw` equals its array-element substring (MD10) and a delta's `raw` equals its whole frame. With `RecorderConfig(retain_raw_book_events=False)` (the post-24 h setting, MD9), book events replay with `raw is None`, while `trade.observed`, `book.tick_size_changed` and `feed.status` are unchanged.
6. **Restart (MD11).** Reopen the store, fold `store.replay(types=[MarketDiscovered, MarketLifecycleChanged])` with `rehydrate_universe`, and start a new bus, recorder and service with that universe:
   - with no new discovery event, the new service opens a connection for the fixture market's tokens
   - its first event is a new `STARTED` with a different `run_id`
   - its snapshots start again at `local_seq == 1`
   - `gaps.py` treats the new `STARTED` as a run boundary
7. A `→RESOLVED` lifecycle event published mid-run gives `UNSUBSCRIBED(LIFECYCLE)` in the store, and the script records an unsubscribe frame being sent.
8. Recorder failure accounting: a store wrapper that permanently fails the write of one book event (so it is counted in `Recorder.failed`) makes `gaps.py` find the `local_seq` discontinuity and report a gap for that token (CF13).
9. **Measurement check (MD9b, CF14).** After the session run:
   - the service's `stats` per-type published counts equal the store's per-type counts from `replay`
   - the test computes, with a read-only `sqlite3` query on the closed file, `SELECT type, count(*), sum(length(body)) FROM events GROUP BY type`
   - the book types' `sum(length(body))` is reported (in the test output, via `print` under `-s`) together with the file size, as a template for the first-run report
   - the counts equal the replay counts

   This proves the first live run can measure the book-event rate and the book share of the store with what exists.

---

## 4. Fixtures needed

All CLOB WS fixtures are real frames from the two spike captures, curated in S2. Synthetic variants are built in test code by copying a real frame and overriding named fields. They are never written as new fixture files, and never use a shape the captures do not show. Universe and scope tests (S7, S8) use synthetic `MarketInfo` and lifecycle events from the `tests/conftest.py` factories. S1 adds synthetic golden event files. Tests never read `data/`.

### 4.1 Files (`tests/fixtures/clob_ws/`)

| Curated file | Source | Used by |
|---|---|---|
| `session_nba_ml.jsonl` | `20261129T201328Z/ws.jsonl`, conn 1, from the opening frame (line 3) onward. Filtered to the Heat vs. Cavaliers moneyline (`0xb44b…5184`, tokens `5949…0804` and `6308…1959`). About 2,000 lines, including `PING`/`PONG`. | S4, S5, S6, S9, S10, S11, S13, S14 |
| `reconnect.jsonl` | the same capture, about lines 189,700 to 190,400, around `closed_by_client`, `reconnect_test` and conn 2's `connecting`/`open`. Filtered to the same market. | S11, S14 |
| `midstream_subscribe.jsonl` | the same capture, about lines 9,480 to 9,700: the `operation: subscribe` sent at line 9484 and its reply, filtered to two of the added tokens | S4, S10 |
| `tick_size_change.jsonl` | the same capture, lines 159,735 to 159,836, for market `0xaf3d…250d`, plus the `price_change` frame at line 159,780 | S4, S5 |
| `drift_cases.jsonl` | the same capture: at least 3 BBO-mismatch episodes under the absolute reading (one is the report's `BUY 0.24x60`). Real episodes are all under 13 ms and end with a `Match`. Sentinel-literal artefact episodes are labelled as negative cases (see S2 criterion 9). Line numbers, end kind, duration and the expected resync count (0 at 60 s) are in the README. | S6, S10 |
| `snapshot_check.jsonl` | the same capture: two consecutive unprompted snapshots of one token, and every frame for that token between them | S6 |
| `custom_feature.jsonl` | the same capture: the shortest `new_market` frame and 3 `best_bid_ask` frames | S4, S5 |
| `game_nfl_car_tb_initial_dump.jsonl` | `game-nfl-car-tb-2026-12-01-20261130T023953Z/ws.jsonl`, both lines, untrimmed (`conn` set to 1) | S4, S5, S6 (W-MIRROR) |

Not curated: everything else in the two `ws.jsonl` files, and `samples.json`.

### 4.2 Facts

| Id | Fact | Status |
|---|---|---|
| W-ABS, W-BOOK, W-ORDER, W-TSMONO, W-SUBOP, W-RECON, W-TYPES, W-PING, W-AUTH, W-MIRROR, W-FIRSTBOOK, W-LAG, W-LIQ, W-NOWALLET | see 0.1 | **settled** |
| W-ARRAY | Subscribe replies are arrays: 3 array frames, the two opening replies and (to be confirmed) the mid-stream subscribe reply. The element separator is read off the capture. | **settled**; details in S2 |
| W-PAIR | One entry per token of the market in each `price_change` frame, and never several for one token | **settled** (counts); S2 confirms per frame |
| W-TRADEPAIR | Whether one trade appears as `last_trade_price` on one token or on both | S2 |
| W-TICK | Whether a `book` follows `tick_size_change`; whether the token was subscribed | S2 |
| W-NEWMKT | Whether `new_market` frames concern subscribed markets (expected: no, they are global) | S2 |
| W-DRIFT | Mismatch episode durations and end kinds (snapshot or `Match`); how many episodes exceed 15, 30, 60 and 120 s with no snapshot. Tunes `drift_backstop` (MD7). | S2 |
| W-SNAPCHECK | One exact and one non-exact reconstruction across consecutive snapshots | S2 |
| W-CUSTOM | Whether `tick_size_change` arrives without `custom_feature_enabled` | **unsettled** (run 2) |
| W-ONE | Subscribing one token of a pair: are the other token's `price_change` entries and trades delivered? (Gates the MD2 switch.) | **unsettled** (run 2) |
| W-RESUB | Does re-subscribing an already-subscribed token give a fresh `book` without an unsubscribe first? Does `operation: unsubscribe` work? It was never exercised. | **unsettled** (run 2) |
| W-LIMIT | Maximum tokens per connection and per frame; maximum connections per IP; rate limits (tune MD4) | **unsettled** (run 2 / researcher) |
| W-IDLE | Server behaviour when `PING` is skipped; idle timeout; close codes | **unsettled** (run 2) |
| W-SLOW | Server behaviour when the client stops reading | **unsettled** (run 2) |
| W-RATE | `price_change` rate per token by phase: more than 24 h before kickoff, T−12 h, T−1 h, and in play (for the storage estimate in 5.3) | **unsettled** (run 2, and the first live run, MD9b) |
| W-CLEAR | What the feed shows at the kickoff book clear | **unsettled** (run 2) |
| W-RESOLVED | The shape and timing of `market_resolved`, and whether it fires for a 50-50 | **unsettled** (run 2 / researcher) |
| W-V2 | Whether v2 tokens (discovery OD9) use this same WebSocket | **unsettled** (researcher; same as discovery RQ9) |

**Spike run 2 checklist** (for the operator's capture script; market-data items only):
- **W-LIMIT:** one connection subscribing 250, then 500, then 1,000 main-line tokens, recording whether every token gets a `book`, and any close or error frames. Also an opening frame with 250 ids, and 5, 10 and 20 simultaneous connections.
- **W-ONE:** subscribe only token A of two liquid markets for 15 minutes, and log whether entries or trades for token B appear.
- **W-RESUB:** send `operation: subscribe` for an already-subscribed token and check whether a `book` follows. Send `operation: unsubscribe` for one token and check whether its frames stop.
- **W-CUSTOM:** run 15 minutes with `custom_feature_enabled` off, and count `tick_size_change`.
- **W-IDLE:** stop sending `PING` for 2 minutes, and note the close code and the time.
- **W-SLOW:** stop reading for 60 s and then resume. Note what arrives and whether the connection survives.
- **W-RATE:** 20 tokens each at T−48 h, T−12 h, T−1 h and in play (one NFL, one NBA and one soccer game), 30 minutes per phase.
- **W-CLEAR:** one NFL and one soccer game, from T−15 min to T+15 min around kickoff, covering every token of their moneylines.
- **W-RESOLVED:** keep one game's moneyline subscribed through the final whistle and settlement, and capture `market_resolved` if it arrives.

---

## 5. Risks and open questions

### 5.1 Questions for `polymarket-researcher`
None of these block plan approval. The criteria that depend on them are `xfail` or use configurable defaults.
- **RQ-M1 (W-LIMIT).** Are there documented or community-known limits on asset ids per market-channel connection or per subscribe frame, on connections per IP, or on message rate? Does the server close the connection, or silently drop subscriptions, when a limit is exceeded?
- **RQ-M2 (W-IDLE, W-SLOW).** What are the close codes and the idle timeout? Does the server disconnect a client that skips `PING` or reads slowly?
- **RQ-M3 (W-ONE).** Does a market-channel subscription to one outcome token deliver the sibling token's `price_change` entries or `last_trade_price`?
- **RQ-M4 (W-RESUB).** Is re-subscribing an already-subscribed id documented to resend a `book`? Is `operation: unsubscribe` honoured immediately?
- **RQ-M5 (W-TICK, W-CUSTOM).** Does `tick_size_change` need `custom_feature_enabled`? Is the book re-sent after a tick change? Can levels exist at the old granularity?
- **RQ-M6 (`last_trade_price.side`).** Is `side` the taker's side? Is it relative to `asset_id`? This matters for `TradeObserved.side` and the Phase 2 join with Data API rows.
- **RQ-M7 (W-RESOLVED, W-CLEAR).** What do `market_resolved` and the kickoff book clear look like on the market channel? Does `market_resolved` fire for a 50-50?
- **RQ-M8 (W-V2).** Do v2 (Polymarket Protocol V2) markets stream on the same endpoint, with the same messages?
- **RQ-M9 (hash).** Is the `hash` algorithm documented anywhere now? If so, S6 could verify books directly, and MD7's backstop could be tightened.

### 5.2 Engineering risks
- **R1, disk use on a local machine.** See 5.3. The first live run measures it (MD9b, CF14, CF20). Until rolling retention exists, the store only grows.
- **R2, CPU.** Building pydantic events at about 800/s (the spike rate) is fine. Ten times that may not be. Mitigations: the narrow scope (MD1), the MD2 one-token switch once W-ONE allows it, and profiling during the S12 live test.
- **R3, unknown server limits.** A per-connection cap that silently ignores tokens would show only as `SNAPSHOT_TIMEOUT` resyncs that never succeed. S10 criterion 12 makes this visible (an ERROR and a stats count) and keeps those tokens in a recorded gap.
- **R4, books tolerated as wrong for up to a minute (MD7).** A mismatched book is not marked as a gap until `drift_backstop` (60 s) passes with no snapshot. In play, that is long. This is acceptable for Phase 1 recording, because the exchange's best bid/ask on every delta lets replay find mismatch intervals (CF13, CF15). Later live consumers that need stricter checks must apply them themselves. S2's W-DRIFT numbers show how often the backstop fires. The kickoff book clear (W-CLEAR) could open many mismatch episodes at once; because they wait 60 s, a burst of snapshots after the clear would normally close them first.
- **R5, ordering in replay.** Replay orders by (`ts`, `seq`). Market data's `MonotonicClock` keeps its own events in publish order. Events from other components may interleave by their own clocks. That is acceptable, because CF13 depends only on market-data events and `local_seq`.
- **R6, stale liquidity ranking (MD1).** See CF17.
- **R7, fixture fidelity.** Trimmed array frames are no longer byte-identical to the wire, although each element is. This is documented per file (S2). Tests that rely on exact frame bytes use untrimmed files only: `game_nfl_car_tb_initial_dump.jsonl`, and the single-object frames.
- **R8, recorder trip.** If the recorder trips (CF7), it closes its subscription. The feed keeps running, but nothing is stored. The runner plan should treat `RecorderFailedError` as fatal and stop the feeds.

### 5.3 Storage expectations (MD9, MD9b), and why they are uncertain

The operator runs locally, so this matters, and the honest answer is that **the real rate is not known yet**. The only measurement is the 15-minute spike, which is biased high:
- The spike recorded 711,382 `book.delta` events for 114 active tokens, about **25,000 deltas per token-hour**.
- Those tokens were the three most prominent markets of each game, and most were at or past kickoff: NFL in play, LaLiga at 20:00, NBA at 20:30.
- Under MD1 and MD3, most subscribed tokens are 12 to 48 h before kickoff on quieter books. The rate for those phases has never been measured (W-RATE).

Sizes per event (planner estimates from frame lengths):
- A `book.delta` row is about **0.7 KB without raw** and about **1.35 KB with raw**, counting the row, its indexes, and each of a frame's two deltas carrying the whole ~600-byte frame.
- Snapshots are a few KB each and, with MD10, are small in total next to the deltas.
- Trades, tick sizes, lifecycle and `feed.status` events are negligible.

The count of subscribed tokens is also an estimate. MD1 gives about 12 to 14 tokens per game. With a rough guess of about 100 games inside the 48 h watch window, that is **about 1,300 tokens**, but weekday and weekend counts differ a lot.

Book data per day for about 1,300 tokens, if their average rate is a given fraction of the spike's active-token rate (illustration, not a forecast):

| Average rate vs spike | Deltas per day | Raw off | Raw on (first 24 h only, MD9) |
|---|---|---|---|
| 1% | about 8 M | about 5 GB/day | about 10 GB |
| 5% | about 39 M | about 27 GB/day | about 53 GB |
| 25% | about 195 M | about 137 GB/day | about 263 GB |

So the first day may cost several times a normal day, and the steady state could be anywhere from a few GB to over 100 GB a day. That range is why MD9b says to measure first:
- CF14 makes the first live run report the real per-type rates and the store growth per day.
- S13's hourly rate log and S14 criterion 9 make sure those numbers can be produced.
- If the first hours look like the high rows, the operator can stop and re-run with a lower `top_n_per_game`, or with fewer leagues in discovery's config, before any retention plan exists. Both are config-only changes.
- The ADR 0001 revisit trigger ("tens of GB") and CF20's retention plan are the follow-ups.

---

## 6. Out of scope

- **Phase 2 work:** wallets, the Data API, and the `tx_hash` join.
- **Downstream components:** signals, strategy, risk, watchers, and anything that places or cancels orders.
- **Other feeds and checks:** the sports WebSocket (in-play scores), and REST `GET /book` cross-checks.
- **The runner/composition root** (discovery OD13). CF14 is its contract, including the first-run measurement.
- **Storage work:** rolling retention of book events, compact storage, and the disk budget (MD9b, CF20). The Parquet archive (CF4) and store compaction.
- **Gap derivation in `backtest/`** (CF13). This plan has only a test helper.
- **WS lifecycle hints:** acting on `market_resolved`, `new_market` or the kickoff book clear (MD5, CF18).
- **Discovery changes:** refreshing liquidity or volume (CF17).
- **Tooling:** a config file loader (only the `MarketDataConfig` model exists) and the spike capture scripts (operator-owned).
- **The Polymarket US feed.**

---

## 7. Hard-rule check

| Rule | Compliance |
|---|---|
| 1. Paper default | There is no order or live-trading code. `POLYMAKE_LIVE` is never read or written, and the foundation's S18.5 guard still applies. |
| 2. No secrets | The market channel is public (W-AUTH). The transport sends no credentials or cookies and reads no environment variables (S12 criterion 1). Fixtures hold no credentials (S2 criterion 11). |
| 3. Offline tests | All tests use curated fixtures, `ScriptedWsTransport`, a fake `connect_fn`, and injected clocks, sleep and random functions. The only network tests are marked `@pytest.mark.live` (S12 criteria 4 and 5). The foundation's session-wide network block still applies, and tests never read `data/`. |
| 4. Bus-only coupling | `marketdata/` imports only `events/`, `contracts/` and itself (S3 criterion 10, S13 criterion 12). It learns about markets only from bus events, and it rehydrates from a plain iterable of events (MD11). It never imports discovery or the store. Only tests wire components together (S14). |
| 5. Execution-only orders | Market data uses only the public market-data WebSocket. There is no `place_order` anywhere (the S18.4 guard). |
| 6. Pluggable smart money | Not touched. Subscription scope is versionable config (`ScopeConfig`), not smart-money logic. |
