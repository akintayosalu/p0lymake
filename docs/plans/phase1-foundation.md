# Plan: Phase 1 foundation (events, contracts, bus, store)

Status: **APPROVED (operator, 2026-11-27)**
Author: planner, 2026-11-27 (revised the same day after the operator's decisions and the Q2/Q9 research)
Architecture refs: `docs/architecture.md` (components 9 and 10, Concurrency, Build phase 1), `CLAUDE.md` hard rules 1 to 6.
Research refs: `docs/polymarket/lifecycle-and-ws-sequencing.md` (Q2, Q9).

---

## 0. Decisions (operator, 2026-11-27)

| # | Decision | Where it lands |
|---|---|---|
| O1 | The event store is **SQLite**. The ADR in Appendix A stands. | S14, S15, ADR |
| O2 | Use stdlib `sqlite3` on **one dedicated thread** (a single-worker executor owning one connection). No `aiosqlite`. | S14, S15 |
| O3 | The bus **blocks by default**. `DROP_OLDEST` is a per-subscriber opt-in, and drops are counted per subscription. | S7, S11 |
| O4 | Replay is ordered by **event time (`ts`), with ties broken by insertion order (`seq`)**. The store keeps both the event time and the time it recorded the event (`recorded_at`, set by the store's clock), plus `seq`, so a "replay as recorded" mode can be added later without a migration. That mode is not in this plan. | S8, S13, S14, S15 |
| O5 | Add an optional **`causation_id`** to the envelope now. | S2 |
| O6 | Keep the **verbatim raw source message (`raw: str \| None`) on all events from external sources**, book events included. Whether raw is kept for book events is a config flag, `RecorderConfig.retain_raw_book_events`, which defaults to ON, so it can be turned off later without a code change. **Store growth will be handled by a Parquet archive (future work, not in this plan).** | S3, S4, S5, S17, ADR, R2 |
| O7 | A duplicate `event_id` is a **no-op that returns the existing `seq`**. If the duplicate's contents differ from the stored event, the store logs a WARNING and increments a `duplicate_conflicts` counter. | S8, S13, S14 |
| O8 | Aware non-UTC datetimes are **converted to UTC**. Naive datetimes are **rejected**. | S1 |
| O9 | Prices and sizes **reject floats** and accept only **`Decimal` and `str`**. Ints are rejected too. | S1, S6 |
| O10 | The name `feed.status` is **reserved now**. The type is defined in the market-data plan. See the carry-forward note below. | Carry-forward |
| O11 | There is a **single terminal `RESOLVED` state** with a `resolution_kind` field (`normal \| fifty_fifty \| unknown`), and **no `VOIDED` state**. Lifecycle payloads also carry the previous and new game start time (for kickoff-change events) and an `accepting_orders` flag. A winner is set **only** when `resolution_kind = normal`. | S1, S4 |
| O12 | Book events get these **optional** fields: `hash`, `exchange_timestamp_ms`, `best_bid`, `best_ask` and `is_snapshot`, plus a locally assigned **per-token `local_seq`**. There is **no exchange sequence field**. | S5 |

### Carry-forward notes (binding on later plans)
- **CF1, `feed.status` (O10).** The market-data plan **must** define a `feed.status` event (connected, disconnected, resubscribed/resynced, with per-token scope). The recorder stores it like any other event, so **every feed gap is recorded in the event store**. Replay and backtest must be able to identify data gaps from the store alone. No other event type may use the name `feed.status`.
- **CF2, `local_seq` (O12).** The market-data plan owns assigning `local_seq`: one counter per `token_id`, strictly increasing by 1, shared by `book.snapshot` and `book.delta` for that token, starting at 1 for each process run. A `book.snapshot` sent after a resync continues the counter. It does not reset it.
- **CF3, `raw` (O6).** Producers in `discovery/` and `marketdata/` populate `raw` with the verbatim message text they parsed. For a multi-asset WS frame, every event split from that frame carries the whole frame. `raw` is a string, never a parsed dict. **Amended 2026-11-30 by market-data MD10 (operator decision):** when a WS frame is a top-level JSON array (for example the subscribe-reply dump of 60 to 120 books), each element counts as its own message, and its events carry the exact verbatim substring of that element. Single-object multi-asset frames still carry the whole frame.
- **CF4, Parquet archive.** A future plan will add a Parquet archive or export to deal with store growth. This plan only makes sure nothing blocks that: the JSON body and indexed columns stay intact.
- **CF5, postponed games with unknown kickoff (from review, 2026-11-27).** L4 forbids `previous_game_start_at` set with `new_game_start_at=None`, so "kickoff moved and is now unknown" cannot be expressed. The discovery plan must decide how to represent it (e.g. relax L4, or a `reason="postponed"` with `accepting_orders=False`), so that watchers never open an entry window on a stale kickoff. Also decide there whether `RESOLVED` with `accepting_orders=True` should be rejected.
- **CF6, shutdown order (operator decision, 2026-11-28, store review H1).** Graceful shutdown must be: stop the feeds, then `bus.close(drain=True)`, then `recorder.stop()`, then `store.close()`. `Recorder.stop()` does not close its subscription itself; it waits until the bus has closed and every queued event has been written. If it is called while the bus is still open it waits (callers may bound it with a timeout) instead of discarding queued events. Whoever builds the main program or supervisor (market-data/discovery plans) must follow this order.
- **CF7, recorder write failures (operator decision, 2026-11-28, store review H3).** A failed write is retried a few times with backoff (default 3 tries: 0.05s, 0.1s, 0.2s). If it still fails, the recorder retries the batch event by event so good events are saved, logs each event that still fails (ERROR with event_id and type), counts it in `Recorder.failed`, and keeps going. If failures become too many, it raises: after `max_consecutive_failures` failed batches in a row (default 5) or `max_failed_events` in total (default 100), the recorder logs CRITICAL, closes its subscription so the bus is not frozen, and `stop()` raises `RecorderFailedError`. Both limits live in `RecorderConfig`. **Amendment (operator decision, 2026-11-28, store review H-b/H-c): unwritable file vs bad event.** In the per-event fallback, if the first 3 single-event writes all fail, the recorder treats it as the file being unwritable (disk full, database locked, I/O error), not bad data: it stops retrying that batch, logs one ERROR naming the count, counts those events in `Recorder.abandoned` (not `failed`), and counts the batch as one failed batch toward `max_consecutive_failures`. `failed` and `max_failed_events` count only events that fail while others in the same batch are written. Events still buffered or unattempted when the recorder trips or stops on an error are also counted in `abandoned` and named (by count) in the CRITICAL log. A batch counts as failed only if no write in it succeeded; batches with at least one success reset the consecutive counter and their failures count toward max_failed_events (clarified from review, 2026-11-28).

---

## 1. Goal

Build the shared foundation that every later component depends on, with no network code. The plan touches four packages:

- **`src/polymake/events/`**: a typed, frozen pydantic v2 event envelope and the Phase 1 record-only event types (market discovered, market lifecycle changed, order book snapshot, order book delta, trade observed).
- **`src/polymake/contracts/`**: Protocols for `Clock`, `EventBus`, `Subscription` and `EventStore`, plus provisional stubs of `Venue`, `WalletScorer` and `SignalRule`.
- **`src/polymake/bus/`**: an in-process asyncio bus with per-subscriber bounded queues, subscription by event type, a configurable backpressure policy and clean shutdown.
- **`src/polymake/store/`**: an append-only SQLite event store, an in-memory store for tests, a replay iterator filtered by time range and event type, and a recorder (with raw-retention config) that writes everything on the bus into the store.

It also adds one ADR (`docs/adr/0001-event-store-format.md`) and architecture guard tests. Once this lands, the Phase 1 discovery and market-data plans can be built in parallel against the merged `events/` and `contracts/`.

---

## 2. Contracts (define and merge these first)

Steps S1 to S9 define everything in this section. **Merge gate:** S1 to S9 must be merged to `main` before any bus or store step starts in a parallel worktree.

### 2.1 Primitives (`src/polymake/events/primitives.py`)

- `UtcDatetime`: an annotated `datetime`. Naive values are rejected. Aware non-UTC values are converted to UTC (O8). It serialises as ISO 8601 UTC with microsecond precision.
- `utc_now() -> datetime`: the one place that reads the system clock. It returns an aware UTC datetime. Components should take a `Clock` instead of calling this directly.
- `Price`: an annotated `Decimal`, finite, with `0 <= p <= 1`. It accepts `Decimal` and numeric `str` only, and rejects `float`, `int`, NaN and infinity (O9). In JSON it serialises as a string.
- `Size`: an annotated `Decimal`, finite, `>= 0`. Same input rules as `Price`.
- `Side`: `StrEnum` with `BUY` and `SELL`.
- `Sport`: `StrEnum` with `SOCCER`, `NBA`, `NFL` and `OTHER`.
- `Component`: `StrEnum` with one value per package: `discovery`, `wallets`, `marketdata`, `signals`, `strategy`, `risk`, `execution`, `watchers`, `store`, `backtest` and `api`. There is no `bus` value, because the bus never originates events.
- `LifecycleState`: `StrEnum` with `DISCOVERED`, `WATCHING`, `ENTRY_WINDOW`, `IN_PLAY` and `RESOLVED`, using lower snake case values. `RESOLVED` is the single terminal state (O11).
- `ResolutionKind`: `StrEnum` with `NORMAL = "normal"`, `FIFTY_FIFTY = "fifty_fifty"` and `UNKNOWN = "unknown"` (O11).

### 2.2 Envelope (`src/polymake/events/base.py`)

`EventBase(BaseModel)` uses `model_config = ConfigDict(frozen=True, extra="forbid")`.

| Field | Type | Rule |
|---|---|---|
| `event_id` | `UUID` | default factory `uuid4` |
| `type` | `str` | each subclass narrows it to `Literal[...]` with a default |
| `ts` | `UtcDatetime` | when the source component created the event, from its injected `Clock`; required, no default |
| `source` | `Component` | required |
| `schema_version` | `int` | each subclass narrows it to `Literal[1] = 1` |
| `correlation_id` | `UUID \| None` | default `None` |
| `causation_id` | `UUID \| None` | default `None` (O5): the `event_id` of the event that caused this one |
| `payload` | `BaseModel` | each subclass narrows it to its own frozen payload model |

Exchange or venue timestamps go in the payload, never in `ts`. The time the store recorded an event is not part of the event. It lives on `StoredEvent.recorded_at` (O4).

### 2.3 Phase 1 event types

All payloads are frozen with `extra="forbid"`. Collections are tuples. Ids are `str`. Every event from an external source carries `raw: str | None = None`, the verbatim source message (O6, CF3).

**`src/polymake/events/market.py`**

- `OutcomeToken`: `token_id: str`, `outcome: str`.
- `MarketInfo`: `market_id: str`, `condition_id: str`, `slug: str | None`, `question: str`, `sport: Sport`, `outcomes: tuple[OutcomeToken, ...]` (at least 1), `game_start_at: UtcDatetime | None` (Gamma `gameStartTime`; see `docs/polymarket/gamma-sports-markets.md`), `liquidity: Decimal | None` (`>= 0`), `event_slug: str | None`, `accepting_orders: bool | None`.
- `MarketDiscovered` (`type = "market.discovered"`) has payload `MarketDiscoveredPayload(market: MarketInfo, raw: str | None = None)`.
- `MarketLifecycleChanged` (`type = "market.lifecycle_changed"`) has payload `LifecyclePayload` with these fields:
  - `market_id: str` and `condition_id: str`
  - `from_state: LifecycleState | None` and `to_state: LifecycleState`
  - `reason: str | None = None`
  - `accepting_orders: bool | None = None` (O11; `False` while not `RESOLVED` means suspended or not tradable)
  - `previous_game_start_at: UtcDatetime | None = None` and `new_game_start_at: UtcDatetime | None = None` (O11; used by kickoff-change events)
  - `resolution_kind: ResolutionKind | None = None`
  - `winning_token_id: str | None = None` and `winning_outcome: str | None = None`
  - `raw: str | None = None`

  The model enforces these rules (shape only; which transitions are allowed is the discovery plan's job):
  - L1. `from_state is None` only when `to_state == DISCOVERED`.
  - L2. `from_state == RESOLVED` is rejected, because `RESOLVED` is terminal.
  - L3. A same-state event (`from_state == to_state`) is valid only as an attribute update. It needs either a game start change (`new_game_start_at is not None` and `new_game_start_at != previous_game_start_at`) or `accepting_orders is not None`.
  - L4. If `previous_game_start_at` is set, `new_game_start_at` must also be set.
  - L5. `resolution_kind` is required when `to_state == RESOLVED` and must be `None` otherwise.
  - L6. `winning_token_id` is required when `resolution_kind == NORMAL`. `winning_token_id` and `winning_outcome` must both be `None` for any other kind, and when there is no resolution.

**`src/polymake/events/marketdata.py`**

- `PriceLevel`: `price: Price`, `size: Size`.
- Common book fields, defined in a shared mixin or base payload `BookMeta` (O12):
  - `token_id: str` and `condition_id: str`
  - `local_seq: int` (`>= 1`), assigned locally per token (CF2). This field is required, because the producer can always assign it.
  - `hash: str | None = None`, the exchange book hash, used only to detect that the book changed, since the algorithm is undocumented (Q9)
  - `exchange_timestamp_ms: int | None = None` (`>= 0`; the exchange's epoch milliseconds, parsed from the string the exchange sends)
  - `best_bid: Price | None = None` and `best_ask: Price | None = None`
  - `raw: str | None = None`
- `BookSnapshot` (`type = "book.snapshot"`) has payload `BookSnapshotPayload(BookMeta)` with `bids: tuple[PriceLevel, ...]`, `asks: tuple[PriceLevel, ...]` and `is_snapshot: Literal[True] = True`. Levels keep the order the producer gave. The exchange sends bids ascending and asks descending, so the best level is the last element (Q9 research). The model does not sort or validate crossing.
- `LevelChange`: `side: Side`, `price: Price`, `size: Size`. `size` is the new absolute size at that level, and `0` means remove (A5).
- `BookDelta` (`type = "book.delta"`) has payload `BookDeltaPayload(BookMeta)` with `changes: tuple[LevelChange, ...]` (at least 1) and `is_snapshot: Literal[False] = False`. One `BookDelta` covers exactly one token. `hash`, `best_bid` and `best_ask` describe the state after the last change in the delta.
- `is_snapshot` is a fixed literal on each book type, so consumers that handle both types through `BookMeta` can branch without an `isinstance` check.
- There is **no exchange sequence field** (O12). The exchange documents none (Q9).
- `TradeObserved` (`type = "trade.observed"`) has payload `TradePayload` with `token_id: str`, `condition_id: str`, `price: Price`, `size: Size` (`> 0`), `side: Side | None`, `source_ts: UtcDatetime | None`, `trade_id: str | None`, `maker_address: str | None`, `taker_address: str | None`, `tx_hash: str | None`, `origin: Literal["clob_ws", "data_api"]` and `raw: str | None = None`.

### 2.4 Registry and codec (`src/polymake/events/registry.py`)

- `AnyEvent`: a discriminated union on `type` over all Phase 1 event classes.
- `EVENT_TYPES: Mapping[str, type[EventBase]]`: read-only. The name `feed.status` is listed in `RESERVED_EVENT_TYPES: frozenset[str]` and is not yet in `EVENT_TYPES` (O10).
- `event_type_of(cls) -> str`.
- `parse_event(data: str | bytes) -> EventBase`. It raises `UnknownEventTypeError` (a subclass of `ValueError`) for an unknown type, and `ValidationError` for a bad body or a wrong `schema_version`.
- `dump_event(event) -> str`: compact, canonical JSON (Decimals as strings, datetimes as ISO UTC, a stable key order). `parse_event(dump_event(e)) == e`. The store uses `dump_event` output to decide whether a duplicate's contents differ (O7).

### 2.5 Contracts (`src/polymake/contracts/`)

**`clock.py` (stable)**
- `Clock(Protocol)`: `def now(self) -> datetime`.

**`bus.py` (stable)**
- `BackpressurePolicy(StrEnum)`: `BLOCK` and `DROP_OLDEST`.
- `BusClosedError(RuntimeError)`.
- `Subscription(Protocol[E_co])`:
  - `name: str` (property)
  - `policy: BackpressurePolicy` (property)
  - `dropped: int` (property, O3)
  - `__aiter__`
  - `async get() -> E_co`
  - `async close() -> None` (idempotent)
- `EventBus(Protocol)`:
  - `async publish(event) -> None`
  - `subscribe(*event_types: type[E], name: str, maxsize: int = 1024, policy: BackpressurePolicy = BLOCK) -> Subscription[E]`
  - `subscribe_all(*, name, maxsize=1024, policy=BLOCK) -> Subscription[EventBase]`
  - `async close(*, drain: bool = True) -> None`
- Delivery is pull-based: the bus never runs subscriber code.

**`store.py` (stable)**
- `StoredEvent(BaseModel, frozen)`: `seq: int` (`>= 1`), `recorded_at: UtcDatetime` (the store's clock at append, O4), `event: AnyEvent`.
- `StoreFormatError(RuntimeError)`.
- `EventStore(Protocol)`:
  - `async append(event) -> int`. A duplicate `event_id` is a no-op that returns the existing `seq`. If the duplicate differs, the store logs a WARNING and increments `duplicate_conflicts` (O7).
  - `async append_many(events: Sequence[EventBase]) -> list[int]`. Atomic. Each element follows the same duplicate rules.
  - `replay(*, start=None, end=None, types=None, after_seq=0, batch_size=1000) -> AsyncIterator[StoredEvent]`. `start` is inclusive and `end` exclusive, both on `event.ts`. Results are ordered by (`ts`, `seq`). Replay sees a snapshot: only events whose `seq` is at or below the high-water mark when replay is called.
  - `async last_seq() -> int`
  - `duplicate_conflicts: int` (property)
  - `async close() -> None`
- There is no update or delete method.
- Logging uses the stdlib logger named `polymake.store`.

**`venue.py` (PROVISIONAL, to be finalised in Phases 4/5)**
- `VenueMode(StrEnum)`: `PAPER` and `LIVE`.
- `OrderRequest`: `client_order_id`, `venue_market_ref`, `side`, `price: Price`, `size: Size` (`> 0`).
- `OrderAck`: `client_order_id`, `venue_order_id`, `status: str`.
- `Venue(Protocol)`: `name`, `mode`, `async place_order(request) -> OrderAck`, `async cancel_order(venue_order_id) -> None`, `async open_orders() -> Sequence[OrderAck]`.
- There is no implementation outside `execution/` (hard rule 5).

**`plugins.py` (PROVISIONAL, to be finalised in Phases 2 and 3)**
- `PluginRef`: `kind: Literal["wallet_scorer", "signal_rule"]`, `definition_id: str`, `version: str`.
- `WalletScorer(Protocol)`: `definition_id`, `version`, `score(trades_by_wallet: Mapping[str, Sequence[TradeObserved]], *, as_of: datetime) -> Mapping[str, Decimal]`. It is pure, synchronous and has no lookahead.
- `SignalProposal`: `token_id`, `side`, `strength: Decimal`, `reason: str`.
- `SignalRule(Protocol)`: `definition_id`, `version`, `evaluate(trade, wallet_scores, *, now) -> Sequence[SignalProposal]`, `reset() -> None`.

---

## 3. Steps

Conventions:
- Tests mirror `src/` under `tests/`.
- Time is injected with a `FixedClock` (and a `StepClock` that advances 1 µs per `now()` call) in `tests/conftest.py`. Tests never sleep or use the real clock.
- Waits use `asyncio.wait_for(..., timeout=1)` only as a hang guard.
- Test times are `T0 = 2026-11-27T12:00:00+00:00`, `Tn = T0 + n s`.
- Done means `uv run ruff check . && uv run pyright && uv run pytest` passes.

### S1. events: primitives
Files: `src/polymake/events/primitives.py`, `tests/events/test_primitives.py`
Behaviour: as specified in 2.1.
Acceptance criteria:
1. A `UtcDatetime` field given `datetime(2026,11,27,12,0,tzinfo=UTC)` stores the value unchanged, with utcoffset 0.
2. Given `2026-11-27T14:00:00+02:00` (as a string or an aware datetime), the field stores `2026-11-27T12:00:00+00:00` (O8).
3. Naive `datetime(2026,11,27,12,0)` or `"2026-11-27T12:00:00"` raises `ValidationError` (O8).
4. A value with microseconds `123456` round-trips exactly through JSON.
5. A `Price` field accepts `Decimal("0")`, `Decimal("1")` and `"0.535"`. `"0.535"` stays exactly `Decimal("0.535")`.
6. A `Price` field rejects `Decimal("-0.01")`, `Decimal("1.0001")`, `"NaN"`, `"Infinity"`, the float `0.5` and the int `1`, each with `ValidationError` (O9).
7. A `Size` field accepts `"0"` and `"12345.678901"`. It rejects `"-1"`, `"NaN"`, the float `1.0` and the int `5`.
8. JSON dump of `Decimal("0.50")` produces the JSON string `"0.50"`.
9. `utc_now()` is aware with utcoffset 0. This is the only test allowed to read the real clock, and it checks only the tz.
10. `Side("BUY")`, `Sport("nba")`, `LifecycleState("entry_window")` and `ResolutionKind("fifty_fifty")` resolve. Unknown strings raise `ValueError`.
11. `LifecycleState` members, in order, are `[discovered, watching, entry_window, in_play, resolved]`, and there is no `voided` or `cancelled` member (O11).
12. `ResolutionKind` members are exactly `{normal, fifty_fifty, unknown}`.
13. `Component` has exactly the 11 values in 2.1.

### S2. events: envelope
Files: `src/polymake/events/base.py`, `tests/events/test_base.py`
Behaviour: as specified in 2.2. Tests use a test-only subclass `_Ping` with `type: Literal["test.ping"]`.
Acceptance criteria:
1. `_Ping(ts=T0, source=Component.STORE, payload=...)` gets a UUID `event_id`, `schema_version == 1`, `correlation_id is None` and `causation_id is None`.
2. Two instances built with identical arguments have different `event_id` values.
3. `e.ts = T1` raises `ValidationError` (frozen).
4. A missing `ts` raises. A naive `ts` raises.
5. An extra field `foo=1` raises.
6. `type="other"` or `schema_version=2` raises.
7. Passing `correlation_id=u1` and `causation_id=u2` keeps both values. A non-UUID `causation_id="abc"` raises (O5).

### S3. events: market discovered
Files: `src/polymake/events/market.py`, `tests/events/test_market_discovered.py`
Behaviour: `OutcomeToken`, `MarketInfo` and `MarketDiscovered`, as in 2.3.
Acceptance criteria:
1. A valid event (two outcomes, `sport=SOCCER`, `game_start_at=T0`, `liquidity=Decimal("1500.25")`, `accepting_orders=False`) builds, and `payload.market.outcomes[1].token_id` is readable.
2. `outcomes=()` raises.
3. `game_start_at=None`, `liquidity=None` and `accepting_orders=None` are accepted. `liquidity=Decimal("-1")` raises.
4. `raw='{"id":"123","gameStartTime":"2026-11-27 20:00:00+00"}'` is kept byte-for-byte. Omitting `raw` gives `None` (O6).
5. `type` defaults to `"market.discovered"`.

### S4. events: market lifecycle changed
Files: `src/polymake/events/market.py`, `tests/events/test_market_lifecycle.py`
Behaviour: `LifecyclePayload` and `MarketLifecycleChanged` with rules L1 to L6 (2.3, O11).
Acceptance criteria:
1. `from_state=None, to_state=DISCOVERED` builds (L1).
2. `from_state=None, to_state=WATCHING` raises (L1).
3. `from_state=ENTRY_WINDOW, to_state=IN_PLAY, reason="kickoff"` builds. A non-adjacent jump such as `from_state=WATCHING, to_state=IN_PLAY` also builds, because the transition graph is not enforced here.
4. `from_state=RESOLVED, to_state=RESOLVED` with `accepting_orders=False` raises (L2).
5. A kickoff change: `from_state=WATCHING, to_state=WATCHING, previous_game_start_at=T0, new_game_start_at=T0+2h` builds (L3).
6. A same-state event with `previous_game_start_at=T0, new_game_start_at=T0` and `accepting_orders=None` raises (L3: nothing changed).
7. A same-state event with no game start fields and `accepting_orders=None` raises (L3).
8. A suspension: `from_state=ENTRY_WINDOW, to_state=ENTRY_WINDOW, accepting_orders=False` builds (L3).
9. A first known game start: `from_state=WATCHING, to_state=WATCHING, previous_game_start_at=None, new_game_start_at=T0` builds. `previous_game_start_at=T0, new_game_start_at=None` raises (L4).
10. A game start given as `"2026-11-27T21:00:00+01:00"` is stored as `2026-11-27T20:00:00+00:00`.
11. `to_state=RESOLVED` without `resolution_kind` raises (L5). `to_state=IN_PLAY` with `resolution_kind=UNKNOWN` raises (L5).
12. `to_state=RESOLVED, resolution_kind=NORMAL, winning_token_id="tokA", winning_outcome="Home"` builds.
13. `resolution_kind=NORMAL` without `winning_token_id` raises (L6).
14. `resolution_kind=FIFTY_FIFTY` with `winning_token_id="tokA"` raises. `resolution_kind=FIFTY_FIFTY` with no winner builds. `resolution_kind=UNKNOWN` with `winning_outcome="Home"` raises (L6).
15. `to_state=IN_PLAY` with `winning_token_id="tokA"` raises (L6).
16. `raw` is optional and kept byte-for-byte when given.
17. `type` defaults to `"market.lifecycle_changed"`.

### S5. events: market data events
Files: `src/polymake/events/marketdata.py`, `tests/events/test_marketdata.py`
Behaviour: `PriceLevel`, `BookMeta`, `BookSnapshot`, `LevelChange`, `BookDelta` and `TradeObserved`, as in 2.3 (O6, O12).
Acceptance criteria:
1. A `BookSnapshot` with `local_seq=1`, bids `[("0.08","100"),("0.09","250")]` and asks `[("0.99","80"),("0.98","40")]` builds, and the levels keep their given order exactly (no sorting).
2. Empty books (`bids=()`, `asks=()`) build, and so do one-sided books.
3. A level with `price="1.5"` or `size="-1"` raises.
4. A crossed book builds (no crossing validation).
5. Book optional fields: `hash`, `exchange_timestamp_ms`, `best_bid`, `best_ask` and `raw` all default to `None`. With `hash="0xabc"`, `exchange_timestamp_ms=1795780800123`, `best_bid="0.09"`, `best_ask="0.98"` and `raw='{"event_type":"book"}'`, all are kept. `best_bid` is a `Decimal`.
6. `exchange_timestamp_ms=-1` raises. `best_ask="1.2"` raises. `best_bid` given as the float `0.5` raises (O9).
7. `local_seq` is required: omitting it raises, and so does `local_seq=0`. `local_seq=7` builds.
8. `BookSnapshot.payload.is_snapshot is True` by default, and constructing it with `is_snapshot=False` raises. `BookDelta.payload.is_snapshot is False`, and `is_snapshot=True` raises.
9. A `BookDelta` with `changes=()` raises. A delta with a single change `(SELL, "0.52", "0")` builds, and its `size == Decimal("0")`.
10. A `BookDelta` with `best_bid="0.60"` and `best_ask="0.55"` builds (no cross-check in the model).
11. Neither book payload has a `sequence` or `seq` field (O12): `"sequence" not in BookDeltaPayload.model_fields` and `"seq" not in BookDeltaPayload.model_fields`.
12. A `TradeObserved` with `price="0.535"`, `size="10"`, `side=BUY`, `origin="clob_ws"` and the optional fields omitted builds. Its optional fields, including `raw`, are `None`.
13. A trade with `size="0"` raises. `origin="other"` raises. `side=None` is accepted.
14. A trade `source_ts` of `"2026-11-27T11:59:59.250+00:00"` is stored as aware UTC with 250000 µs.
15. Collections are tuples even when the input was a list.

### S6. events: registry and codec
Files: `src/polymake/events/registry.py`, `src/polymake/events/__init__.py`, `tests/events/test_registry.py`, `tests/fixtures/events/golden/*.json`
Behaviour: as specified in 2.4.
Acceptance criteria:
1. `set(EVENT_TYPES) == {"market.discovered", "market.lifecycle_changed", "book.snapshot", "book.delta", "trade.observed"}`.
2. `"feed.status" in RESERVED_EVENT_TYPES` and `"feed.status" not in EVENT_TYPES` (O10).
3. For every golden fixture and every factory-built event, `parse_event(dump_event(e)) == e` and the result has the same class. Include `causation_id` set, Decimals with trailing zeros, book events with all O12 fields set, and lifecycle events for kickoff change, `fifty_fifty` and `normal` with a winner.
4. Each golden file parses to the expected class, and re-dumping it is byte-identical. This detects schema drift.
5. `dump_event` is canonical: two events with identical field representations dump to identical strings (Decimal exponent is significant, so `0.5` and `0.50` dump differently; signed zero is normalised). The trade dump contains `"price":"0.535"`.
6. An unknown `type` raises `UnknownEventTypeError`, which is a `ValueError`. JSON with `"type":"feed.status"` also raises `UnknownEventTypeError`, because the name is reserved, not defined.
7. `schema_version: 2` raises `ValidationError`.
8. A JSON number price (`0.5`) raises `ValidationError` (O9).
9. `event_type_of(TradeObserved) == "trade.observed"`.
10. All public names in 2.1 to 2.4 are importable from `polymake.events`.

### S7. contracts: Clock and EventBus
Files: `src/polymake/contracts/clock.py`, `src/polymake/contracts/bus.py`, `src/polymake/contracts/__init__.py`, `tests/contracts/test_bus_contract_shape.py`
Behaviour: Protocols only, as in 2.5.
Acceptance criteria:
1. Pyright strict accepts `bus: EventBus = FakeBus()` and `clock: Clock = FixedClock(T0)`.
2. `BackpressurePolicy` has exactly `BLOCK` and `DROP_OLDEST`.
3. `BusClosedError` is a subclass of `RuntimeError`.
4. `assert_type(bus.subscribe(TradeObserved, name="x"), Subscription[TradeObserved])` type-checks.
5. `Subscription` exposes `policy` and `dropped`, which the fake implements (pyright-checked).
6. `polymake.contracts` imports no component package (S18 covers this).

### S8. contracts: EventStore
Files: `src/polymake/contracts/store.py`, `tests/contracts/test_store_contract_shape.py`
Behaviour: as in 2.5 (O4, O7).
Acceptance criteria:
1. `StoredEvent(seq=1, recorded_at=T5, event=<trade>)` builds and is frozen. `seq=0` raises. A naive `recorded_at` raises.
2. `StoredEvent.model_validate_json` on a `book.delta` body yields a `BookDelta`.
3. A fake store with every member, including the `duplicate_conflicts` property, is pyright-assignable to `EventStore`.
4. `StoreFormatError` is a subclass of `RuntimeError`.

### S9. contracts: provisional Venue, WalletScorer, SignalRule
Files: `src/polymake/contracts/venue.py`, `src/polymake/contracts/plugins.py`, `tests/contracts/test_provisional_shapes.py`
Behaviour: as in 2.5. Each module docstring starts with `PROVISIONAL:` and names the phase that will finalise it.
Acceptance criteria:
1. `OrderRequest` with `size="0"` or `price="1.2"` raises. A valid request is frozen.
2. `VenueMode` has exactly `PAPER` and `LIVE`.
3. A fake `Venue` (with mode `PAPER`, recording calls in memory) is pyright-assignable.
4. A fake `WalletScorer` that counts trades returns 1 for trades at `T0-1s` and `T0+1s` with `as_of=T0`. This documents the no-lookahead contract.
5. A fake `SignalRule` is pyright-assignable, and `reset()` exists.
6. `PluginRef(kind="signal_rule", definition_id="d", version="1")` builds. `kind="other"` raises.
7. Both module docstrings start with `"PROVISIONAL:"`.

**MERGE GATE: merge S1 to S9 before starting S10 or later in parallel worktrees.**

### S10. bus: publish, subscribe, fan-out
Files: `src/polymake/bus/inprocess.py`, `src/polymake/bus/__init__.py`, `tests/bus/test_fanout.py`
Behaviour: `InProcessBus` implements `EventBus`. Each subscription has a bounded buffer of `maxsize`, implemented as a `deque` plus a wake-up signal instead of `asyncio.Queue`, because on Python 3.11 a blocked `Queue.put`/`get` cannot be released on close without cancelling the task (operator decision, 2026-11-28). One publish lock gives every subscriber the same relative order. Fan-out is all-or-nothing: a publish waits until every matching BLOCK subscription has room, then appends to all of them with no await in between, so a cancelled or closed publish reaches no subscriber (from review, 2026-11-28). Subscriptions match on the exact `type` string, and `subscribe_all` matches every type. The bus imports only `events` and `contracts`.
Acceptance criteria:
1. A trade subscriber and a book-delta subscriber, with trade A, delta B and trade C published. The trade subscriber gets `[A, C]` and the delta subscriber gets `[B]`.
2. `subscribe(TradeObserved, BookDelta)` gets both types in publish order.
3. `subscribe_all` gets `[A, B, C]`.
4. Two `subscribe_all` subscribers, with two tasks publishing 50 events each through `gather`. Both subscribers get identical sequences of 100 events.
5. Each subscriber receives the published instance itself (`is`).
6. Publishing with no subscribers returns without error.
7. A late subscriber does not get earlier events.
8. `subscribe()` with zero types raises `ValueError`. `maxsize < 1` raises `ValueError`.
9. A duplicate subscription name raises `ValueError`.
10. A new subscription defaults to `policy == BLOCK` and `dropped == 0` (O3).

### S11. bus: backpressure
Files: `src/polymake/bus/inprocess.py`, `tests/bus/test_backpressure.py`
Behaviour: under `BLOCK`, `publish` awaits room in every matching BLOCK queue while holding the publish lock. Under `DROP_OLDEST`, when the queue is full the oldest event is discarded, the new one is enqueued and `dropped` is incremented. `DROP_OLDEST` never awaits (O3).
Acceptance criteria:
1. BLOCK with `maxsize=2` and no consumer: two publishes complete. The third publish is still pending after 10 `await asyncio.sleep(0)` calls. After one `get()`, it completes, and the consumed order is `[e1, e2, e3]`.
2. DROP_OLDEST with `maxsize=2`: publishing e1 to e5 completes immediately, `dropped == 3`, and consuming yields `[e4, e5]`.
3. One DROP_OLDEST subscriber that never consumes and one BLOCK subscriber that consumes promptly, with 100 events. The BLOCK subscriber gets all 100 in order. The DROP_OLDEST subscriber has `dropped == 100 - maxsize`.
4. A full trade-only BLOCK queue does not stall publishing a `BookDelta`.
5. `dropped` stays `0` for BLOCK subscriptions.
6. Drop counts are per subscription. Two DROP_OLDEST subscribers with different `maxsize` report independent `dropped` values.

**S11 addition (operator decision, 2026-11-28): stall warning.** `InProcessBus(stall_warning_after: float = 5.0)`. When a publish has been waiting for room longer than that, the bus logs one WARNING on the `polymake.bus` logger naming the full subscription(s), repeats it at most once per further interval while still blocked, and counts it in a `stalls` property. Nothing is dropped; BLOCK stays the default (O3).

### S12. bus: unsubscribe and shutdown
Files: `src/polymake/bus/inprocess.py`, `tests/bus/test_shutdown.py`
Behaviour: unchanged from the draft. `Subscription.close()` removes the subscription and releases any blocked publishers. `bus.close(drain=True)` lets subscribers read the events already queued and then ends their iterators. `drain=False` discards queued events. Publishing or subscribing after close raises `BusClosedError`. Both close methods are idempotent.
Acceptance criteria:
1. After `sub.close()`, `sub` gets no further deliveries and its iterator ends.
2. A publisher blocked on a subscriber completes normally once that subscriber calls `close()`.
3. With 3 events queued, `close(drain=True)`: the subscriber's iterator yields 3 events and then ends. A later `get()` raises `BusClosedError`.
4. With 3 events queued, `close(drain=False)`: the iterator yields nothing and ends.
5. `publish` after close raises `BusClosedError`.
6. A publisher blocked on a full queue when `close()` is called gets `BusClosedError`.
7. A consumer waiting on an empty `get()` when `close()` is called is released and does not hang.
8. Calling close twice, on the bus or on a subscription, raises nothing.
9. `subscribe` after close raises `BusClosedError`.

### S13. store: in-memory store and shared contract suite
Files: `src/polymake/store/memory.py`, `src/polymake/store/__init__.py`, `tests/store/conftest.py` (a parametrised `store` fixture; each implementation is built with an injected `StepClock`), `tests/store/test_store_contract.py`
Behaviour: `MemoryEventStore(clock: Clock)` implements `EventStore`. It sets `recorded_at = clock.now()` at append. Replay sorts by (`ts`, `seq`). Duplicate detection compares `dump_event` output (O7). Every criterion below is written against the Protocol so it also runs against SQLite.
Acceptance criteria (store contract suite):
1. On an empty store, `last_seq() == 0`, `duplicate_conflicts == 0` and replay yields nothing.
2. `append(e1)` returns 1 and `append(e2)` returns 2. Then `last_seq() == 2`.
3. Identical duplicate (O7): appending the same `e1` object again returns `1`. `last_seq()` stays `2`, `duplicate_conflicts` stays `0`, and no WARNING is logged on `polymake.store` (checked with `caplog`).
4. Conflicting duplicate (O7): appending an event with `e1.event_id` but a different payload (e.g. a different `size`) returns `1`. `last_seq()` stays `2`, `duplicate_conflicts == 1`, and exactly one WARNING on `polymake.store` mentions `str(e1.event_id)`. Replay still yields the **original** `e1` contents.
5. A second conflicting duplicate of the same id raises `duplicate_conflicts` to `2`.
6. `append_many([e3, e4])` returns `[3, 4]`. `append_many([])` returns `[]`.
7. `append_many([e5, e5_same])` (an identical duplicate within the batch) returns `[5, 5]` and stores one event, with no conflict. `append_many([e6, e6_changed])` returns `[6, 6]`, stores `e6`, and sets `duplicate_conflicts` up by 1.
8. Replayed `StoredEvent.event` equals the appended event and has the same class. `recorded_at` comes from the injected clock: with a `StepClock` starting at `T100`, the first stored event has `recorded_at == T100` and the next `T100 + 1µs` (O4).
9. `recorded_at` is independent of `ts`. An event with `ts=T0` appended when the clock is at `T100` replays with `event.ts == T0` and `recorded_at == T100`.
10. Range: with events at T0 to T3, `replay(start=T1, end=T3)` yields T1 and T2. `None` bounds are open.
11. A naive `start` or `end` raises `ValueError`.
12. Type filter: `[TradeObserved]` yields only trades, `[TradeObserved, BookDelta]` yields both, and `[]` yields nothing.
13. Ordering (O4): events appended with `ts` T2, T0, T1 replay in ts order `[T0, T1, T2]`, which is seqs `[2, 3, 1]`. Events with equal `ts` come out in seq order.
14. `after_seq=2` yields only seqs above 2, still in (`ts`, `seq`) order.
15. Snapshot: an event appended mid-iteration is not yielded.
16. `batch_size=2` over 5 events yields all 5 in the correct order. `batch_size < 1` raises `ValueError`.
17. `append` after `close()` raises a `RuntimeError` (or subclass).
18. The store has no `update`, `delete` or `truncate` attribute.

### S14. store: SQLite append path and ADR
Files: `docs/adr/0001-event-store-format.md` (copied from Appendix A), `src/polymake/store/sqlite.py`, `tests/store/conftest.py` (add SQLite), `tests/store/test_sqlite_specific.py`
Behaviour: `SqliteEventStore.open(path, *, clock: Clock)` is an async classmethod. All database work happens on one dedicated thread, through a single-worker executor that owns one connection (O2). The database runs in WAL mode.

Schema:
- `events(seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, type TEXT NOT NULL, ts_us INTEGER NOT NULL, recorded_at_us INTEGER NOT NULL, source TEXT NOT NULL, schema_version INTEGER NOT NULL, correlation_id TEXT NULL, causation_id TEXT NULL, body TEXT NOT NULL)`
- Indexes on `(ts_us, seq)` and `(type, ts_us, seq)`.
- A `meta` table with `store_format_version = "1"`.
- Triggers that abort any UPDATE or DELETE on `events`.

`body` is `dump_event(event)`. The duplicate path looks up the existing row and compares bodies (O7).

Acceptance criteria:
1. The S13 append and duplicate criteria (1 to 9, 17 and 18) pass for SQLite. Replay criteria may be `xfail` until S15.
2. Persistence: append 3 events, close, and reopen. `last_seq() == 3`, and the next append returns 4. Duplicate detection still works across the reopen (re-appending `e1` returns 1).
3. Running raw `UPDATE events ...` or `DELETE FROM events` raises `sqlite3.DatabaseError`, and the rows are unchanged.
4. Atomicity: if the codec is made to fail on the second event of `append_many`, `last_seq()` is unchanged.
5. `meta.store_format_version = "99"` makes `open` raise `StoreFormatError`.
6. `PRAGMA journal_mode` returns `wal`.
7. `ts_us` for `2026-11-27T12:00:00.000001+00:00` equals `1795780800000001`, and `recorded_at_us` equals the store clock's value in microseconds.
8. `body` stores price as a JSON string. A book event appended with `raw` set keeps `raw` in `body`.
9. All `sqlite3` calls run on one thread. A test can check this by wrapping the connection factory and recording `threading.get_ident()`, which must have exactly one distinct value across 20 appends and a replay.

### S15. store: SQLite replay iterator
Files: `src/polymake/store/sqlite.py`, `tests/store/test_sqlite_specific.py`
Behaviour: keyset pagination on (`ts_us`, `seq`), limited to the high-water mark at call time, with an optional `type IN (...)` filter and `LIMIT batch_size`. Rows are decoded with `parse_event`, and `recorded_at` is rebuilt from `recorded_at_us`.
Acceptance criteria:
1. All S13 replay criteria (10 to 16) pass for SQLite, and the S14 `xfail`s are removed.
2. 5,000 synthetic events with `batch_size=1000` replay as 5,000 events in the correct order.
3. A raw-inserted row with an unknown `type` raises `UnknownEventTypeError` when replay reaches it. Earlier rows are yielded first.
4. `EXPLAIN QUERY PLAN` for a type-filtered replay names the `(type, ts_us, seq)` index. This criterion may be marked `xfail(strict=False)`.
5. `recorded_at` round-trips to the microsecond.

### S16. store: recorder (bus to store)
Files: `src/polymake/store/recorder.py`, `tests/store/test_recorder.py`, `tests/integration/test_record_replay.py`
Behaviour: `Recorder(bus: EventBus, store: EventStore, config: RecorderConfig | None = None, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep)` with `async start()` and `async stop()`. It subscribes with `subscribe_all(name="store.recorder", policy=BLOCK)` and writes in opportunistic batches of up to `config.batch_max` (default 500). A failed batch is retried, waiting through the injected `sleep`. The recorder depends only on `contracts` Protocols. `RecorderConfig` is a frozen pydantic model in `store/recorder.py` with `batch_max: int = 500` (`>= 1`); S17 adds the raw flag.
Acceptance criteria (unit tests with a fake bus and `MemoryEventStore`):
1. Publishing 3 events and then calling stop leaves those 3 events in replay, in order.
2. With `batch_max=2` and 5 queued events, the store sees `append_many` calls of sizes `[2, 2, 1]`.
3. When the first `append_many` call raises, the recorder retries the same batch, and each event is stored once with `duplicate_conflicts == 0`. The fake `sleep` is called with a value greater than 0 and does not really sleep.
4. `stop()` without `start()` is a no-op. Calling `start()` twice raises `RuntimeError`.
5. A `feed.status`-like event is not available yet, so the test checks generically that the recorder stores every event type it receives, which is what CF1 relies on. A `subscribe_all` recorder stores all five Phase 1 types.

Acceptance criteria (integration, real `InProcessBus` and `SqliteEventStore`; the only test that wires two components):

6. Publish every event in `tests/fixtures/events/phase1_sample_stream.jsonl`, then `bus.close(drain=True)` and `recorder.stop()`, then replay. The result equals the fixture sorted by (`ts`, original order). Replaying with `types=[TradeObserved]` returns exactly the fixture's trades. Book events keep `raw`.

### S17. store: raw retention flag for book events
Files: `src/polymake/store/recorder.py`, `tests/store/test_recorder_raw_retention.py`
Behaviour: `RecorderConfig` gains `retain_raw_book_events: bool = True` (O6). When the flag is `False`, the recorder stores `book.snapshot` and `book.delta` events with `payload.raw` set to `None` (using `model_copy`; `event_id` and every other field are unchanged). Other event types always keep `raw`. The flag only exists so the operator can turn raw retention off from config; config loading itself is out of scope.
Acceptance criteria:
1. `RecorderConfig()` gives `retain_raw_book_events is True`.
2. With the default config, a `BookDelta` published with `raw="X"` replays with `raw == "X"`.
3. With `retain_raw_book_events=False`:
   - a `BookSnapshot` and a `BookDelta` published with `raw="X"` replay with `raw is None`
   - their `event_id`, `ts`, `local_seq`, `hash` and levels/changes are unchanged
   - a `TradeObserved` and a `MarketDiscovered` with `raw="Y"` still replay with `raw == "Y"`
4. With the flag off, publishing the same book event twice (for example after a recorder retry) stores it once, and `duplicate_conflicts == 0`, because stripping is deterministic.
5. `RecorderConfig.model_validate({"retain_raw_book_events": False})` works. This is the path a future config loader will use.

### S18. architecture guard tests (tests only)
Files: `tests/test_architecture.py`
Behaviour: a static AST and text scan of `src/polymake/**.py`.
Acceptance criteria:
1. `events/` imports only from `polymake.events`.
2. `contracts/` imports only from `polymake.events` and `polymake.contracts`.
3. Component packages import only from `polymake.events`, `polymake.contracts` and their own package (hard rule 4).
4. `place_order` is defined only in `contracts/venue.py` and under `execution/` (hard rule 5). Extended (operator decision 5A, 2026-11-28): any other use of `place_order` outside `execution/` and `contracts/venue.py` also fails, i.e. attribute access or calls (`venue.place_order(...)`), assignment targets (`x.place_order = ...`, `place_order = ...`) and `setattr(..., "place_order", ...)`. The simulated backtest venue lives in `execution/`, so `backtest/` gets no exemption.
5. `POLYMAKE_LIVE` appears in no file outside `execution/` (zero hits today). The test reads source text only, never the environment.
6. `httpx`, `websockets`, `socket` and `urllib.request` are imported only under `discovery/`, `wallets/`, `marketdata/` and `execution/` (zero hits today). Extended (operator decision 6A, 2026-11-28): the list also covers `aiohttp`, `requests`, `urllib3`, `http.client`, `ssl`, `websocket`, `grpc` and `py_clob_client`, and raw asyncio connections (`asyncio.open_connection`, `asyncio.start_server`, `asyncio.open_unix_connection`, `asyncio.start_unix_server`, and `.create_connection`, `.create_server`, `.create_unix_connection`, `.create_unix_server`, `.create_datagram_endpoint`, `.sock_connect` on any object) are flagged outside those packages. Hard rule 3 is enforced at runtime too: for the whole test session (fixtures of every scope and collection included), any outbound internet connection or DNS lookup made through Python's `socket` module fails with a clear error, unless the test is marked `@pytest.mark.live`. Libraries with their own C networking (e.g. grpc's core) bypass this and are covered only by the static import check.
7. The string `"feed.status"` appears under `src/` only in `events/registry.py` (the reservation) until the market-data plan defines the type.

---

## 4. Fixtures needed

No recorded Polymarket API responses are needed for this plan. All fixtures are synthetic, and the tester documents them as synthetic in `tests/fixtures/README.md`. Where the research notes give a shape (for example epoch-ms string timestamps, bids ascending and asks descending), the synthetic data follows it, and the README cites `docs/polymarket/lifecycle-and-ws-sequencing.md` and `docs/polymarket/clob-market-websocket.md`.

- **`tests/fixtures/events/golden/`**: one canonical event per file, each with a fixed `event_id` and `ts`. The files are:
  - `market.discovered.json` (with `raw`)
  - `market.lifecycle_changed.discovered.json`
  - `market.lifecycle_changed.kickoff_moved.json` (same state, previous and new game start)
  - `market.lifecycle_changed.suspended.json` (`accepting_orders=false`)
  - `market.lifecycle_changed.resolved_normal.json` (with a winner)
  - `market.lifecycle_changed.resolved_fifty_fifty.json`
  - `book.snapshot.json` (all O12 fields, with `raw`)
  - `book.delta.json` (all O12 fields, with `raw`)
  - `trade.observed.json` (with `causation_id`, a trailing-zero Decimal and `raw`)
- **`tests/fixtures/events/phase1_sample_stream.jsonl`**: about 35 events for one synthetic soccer market. The sequence is:
  - discovered, then watching
  - a kickoff-moved update (WATCHING to WATCHING)
  - entry_window, with 1 snapshot (`local_seq=1`), about 15 deltas (`local_seq` 2 onward) and 8 trades interleaved, including an empty-book snapshot, a one-sided snapshot, a resync snapshot that continues `local_seq`, and two events with equal `ts`
  - in_play
  - resolved, with `resolution_kind=normal` and a winner

  One line has a deliberately out-of-order `ts` (for O4). Every externally sourced event carries `raw`.
- **`tests/conftest.py`**: `FixedClock`, `StepClock`, and factories `make_trade`, `make_snapshot`, `make_delta`, `make_lifecycle` with deterministic `event_id = UUID(int=n)`.

The discovery and market-data plans will add real recorded Gamma and CLOB WS fixtures.

---

## 5. Risks and open questions

### Questions for `polymarket-researcher`
- **Q1 / A1, Gamma identifiers.** Which field is the stable market key, how `clobTokenIds` map to `outcomes`, what the parent event key is, and whether ids are strings. (These may be covered in `docs/polymarket/gamma-sports-markets.md`; the discovery plan will confirm. Not blocking here.)
- **Q2, Lifecycle signals: ANSWERED** (2026-11-27, `docs/polymarket/lifecycle-and-ws-sequencing.md`).
  - Gamma exposes `active`, `closed`, `acceptingOrders` and `archived`.
  - There is no documented voided or cancelled flag. A 50-50 outcome exists in UMA resolution.
  - Postponement handling, and whether `gameStartTime` is edited in place, are undocumented.
  - **Applied as O11:** a single terminal `RESOLVED` state with `resolution_kind`, an `accepting_orders` flag, and previous/new game start on lifecycle payloads.
  - **Residual unknowns, for the discovery plan, not blocking:** the value set of `umaResolutionStatus`; how a 50-50 appears in `outcomePrices`; whether postponement creates a new market; whether `market_resolved` fires for 50-50. Discovery should re-poll `gameStartTime` every cycle and emit a kickoff-change event when it moves. It should declare a `normal` winner only when exactly one outcome resolves at 1, and use `unknown` otherwise.
- **Q3 / A2, Kickoff time.** Partly answered: the field is `gameStartTime`. Its format and timezone, and whether it is present for every sport, are for the discovery plan.
- **Q4 / A3, Sport and liquidity fields.** For the discovery plan.
- **Q5 / A4, CLOB WS `book` shape.** Partly answered: bids ascending, asks descending (best is last), and `timestamp` is an epoch-ms string. Whether a snapshot is always sent on subscribe and reconnect is answered too: yes, unless `initial_dump:false`. Remaining details are for the market-data plan.
- **Q6 / A5, `price_change` semantics.** Whether `size` is absolute or incremental, and how multi-asset frames work. This must be confirmed before the market-data plan's mapper is written. If `size` is incremental, `LevelChange.size` documentation changes and the schema version is bumped before any recording.
- **Q7 / A7, trade messages and wallet attribution.** This is critical for Phase 3.
- **Q8 / A6, price domain, tick sizes, `tick_size_change`.**
- **Q9, Sequencing and gaps: ANSWERED** (2026-11-27, `docs/polymarket/lifecycle-and-ws-sequencing.md`).
  - No sequence number is documented on any market-channel message.
  - `hash` exists, but its algorithm is undocumented, so it is only useful as a change detector.
  - `timestamp` is epoch ms.
  - Re-subscribing forces fresh snapshots.
  - **Applied as O12:** optional `hash`, `exchange_timestamp_ms`, `best_bid`, `best_ask` and `is_snapshot`, plus a local per-token `local_seq`, and no exchange sequence field.
  - Gap detection must come from snapshots, top-of-book cross-checks and reconnect handling, recorded through `feed.status` (CF1). Whether `price_change` can arrive out of order or be dropped is still unknown; that question belongs to the market-data plan.
- **Q10, Timestamps.** Partly answered for the CLOB (epoch-ms strings). Gamma formats are for the discovery plan.

Nothing in this list blocks the plan.

### Engineering risks
- **R1, BLOCK stalls the publisher.** A slow subscriber can stall the WS reader. Mitigations: the recorder writes in batches, and non-critical consumers opt into DROP_OLDEST. The market-data plan should separate socket reading from publishing.
- **R2, store growth and write throughput.** With O6, keeping raw on book events can roughly double the size of the highest-volume events. Mitigations: `retain_raw_book_events` can be switched off without a code change (S17), and the **planned Parquet archive** (CF4, future work) will handle long-term growth. Writes are batched in WAL transactions. The ADR's revisit trigger applies.
- **R3, schema evolution.** There are no upcasters yet. Payload changes after real data exists need a version bump and a separate ADR. Q6 is the most likely trigger.
- **R4, clock skew across processes.** Ordering by `ts` can be slightly non-causal once components run in separate processes. `seq` makes ties deterministic. `causation_id` and `recorded_at` let you reconstruct causal and recorded order.
- **R5, pyright variance on `Subscription`.** If pyright rejects the generic signature, the implementer may use overloads with the same runtime behaviour.
- **R6, provisional contracts.** `Venue`, `WalletScorer` and `SignalRule` are marked `PROVISIONAL`.
- **R7, `local_seq` semantics depend on CF2.** If market data assigns `local_seq` inconsistently, gap reasoning in replay is wrong. The market-data plan must carry acceptance tests for CF2.

---

## 6. Out of scope

- All network code: Gamma, CLOB WS, Data API, sports WS, Polymarket US.
- Mapping real payloads to these events, and assigning `local_seq` (discovery and market-data plans).
- Lifecycle transition graph rules and the kickoff scheduler (discovery plan).
- Defining `feed.status` (market-data plan, CF1), and tick-size events.
- A "replay as recorded" mode (O4; the data is stored, but there is no API for it yet).
- A Parquet archive or export, retention and compaction (CF4).
- Upcasters, and a config loader (only `RecorderConfig` and `PluginRef` models exist).
- Any `Venue` implementation, including `PaperVenue`.
- A Redis or NATS bus.
- The control API and UI.
- Wallet, signal, strategy, risk, order and position event types.

---

## 7. Hard-rule check

| Rule | Compliance |
|---|---|
| 1. Paper default | No live code. `POLYMAKE_LIVE` is never read or written, and S18.5 asserts this. |
| 2. No secrets | No credentials or environment reads. The store path and config are passed explicitly. |
| 3. Offline tests | All fixtures are synthetic. SQLite uses `tmp_path`. There are no `live` tests. S18.6 guards against network imports. |
| 4. Bus-only coupling | Components import only `events` and `contracts`. The recorder depends on Protocols. S18.1 to S18.3 enforce this. Only the S16 integration test wires two components together. |
| 5. Execution-only orders | `place_order` exists only as a Protocol signature. S18.4 enforces this. |
| 6. Pluggable smart money | `WalletScorer` and `SignalRule` are Protocols selected by a versioned `PluginRef`. |

---

## Appendix A. ADR text for `docs/adr/0001-event-store-format.md` (committed in S14)

> **ADR 0001: Event store format is SQLite (append-only, WAL)**
> Status: Accepted (operator, 2026-11-27). Date: 2026-11-27.
>
> **Context.** The event store is the source of truth for replay, research and test fixtures (architecture component 9). Phase 1 records discovery and market-data events, including high-volume book deltas. By operator decision, these keep the verbatim raw source message by default. Backtests (Phase 3) need replay by time range and type in deterministic order. Code style requires offline tests and minimal dependencies.
>
> **Options.**
> (a) JSONL files, one per day. Easy to append and grep, but range and type queries need scans or an external index. Atomic batches, crash safety and duplicate detection would all be manual.
> (b) SQLite through stdlib `sqlite3`. A single file, ACID batched transactions, indexes on (`ts`, `seq`) and (`type`, `ts`, `seq`), a unique `event_id` for idempotent appends, triggers that enforce append-only, and concurrent readers (notebooks) in WAL mode.
> (c) DuckDB or Parquet. Excellent for analytics, but poor for many small appends, and it adds a dependency.
> (d) Postgres or Timescale. Needs a server, which is overkill for Phase 1.
>
> **Decision.** SQLite (b). One `events` table holds the full event as canonical JSON in `body`, plus indexed columns: `seq`, `event_id`, `type`, `ts_us`, `recorded_at_us`, `source`, `schema_version`, `correlation_id` and `causation_id`.
> - The database runs in WAL mode, and triggers block UPDATE and DELETE.
> - `meta.store_format_version` guards format changes.
> - One connection is used, on one dedicated thread, through the stdlib `sqlite3`.
> - A duplicate `event_id` is a no-op. A duplicate whose contents differ is logged and counted.
> - Replay order is (`ts`, `seq`). `recorded_at_us` is stored so a recorded-order replay can be added later.
>
> **Consequences.**
> - There are no new dependencies, and tests use a temporary file.
> - Replay by time and type is efficient.
> - The JSON body keeps the schema flexible but costs space. Keeping raw messages on book events makes this worse. Raw retention for book events is behind the recorder config flag `retain_raw_book_events` (default on).
> - The planned way to handle long-term growth is a **Parquet archive or export**, which is future work. It needs no change to the `EventStore` contract.
> - The backend sits behind the `EventStore` Protocol, so replacing it does not affect other components.
>
> **Revisit when** any of these happens:
> - the sustained write rate exceeds what batched WAL transactions handle on the recording host
> - the single file becomes uncomfortably large (tens of GB) before the Parquet archive exists
> - components split across hosts and need a shared store
