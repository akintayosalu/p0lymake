# ADR 0001: Event store format is SQLite (append-only, WAL)

Status: Accepted (operator, 2026-11-27). Date: 2026-11-27.

**Context.** The event store is the source of truth for replay, research and test fixtures (architecture component 9). Phase 1 records discovery and market-data events, including high-volume book deltas. By operator decision, these keep the verbatim raw source message by default. Backtests (Phase 3) need replay by time range and type in deterministic order. Code style requires offline tests and minimal dependencies.

**Options.**
(a) JSONL files, one per day. Easy to append and grep, but range and type queries need scans or an external index. Atomic batches, crash safety and duplicate detection would all be manual.
(b) SQLite through stdlib `sqlite3`. A single file, ACID batched transactions, indexes on (`ts`, `seq`) and (`type`, `ts`, `seq`), a unique `event_id` for idempotent appends, triggers that enforce append-only, and concurrent readers (notebooks) in WAL mode.
(c) DuckDB or Parquet. Excellent for analytics, but poor for many small appends, and it adds a dependency.
(d) Postgres or Timescale. Needs a server, which is overkill for Phase 1.

**Decision.** SQLite (b). One `events` table holds the full event as canonical JSON in `body`, plus indexed columns: `seq`, `event_id`, `type`, `ts_us`, `recorded_at_us`, `source`, `schema_version`, `correlation_id` and `causation_id`.
- The database runs in WAL mode, and triggers block UPDATE and DELETE.
- `meta.store_format_version` guards format changes.
- One connection is used, on one dedicated thread, through the stdlib `sqlite3`.
- A duplicate `event_id` is a no-op. A duplicate whose contents differ is logged and counted.
- Replay order is (`ts`, `seq`). `recorded_at_us` is stored so a recorded-order replay can be added later.

**Consequences.**
- There are no new dependencies, and tests use a temporary file.
- Replay by time and type is efficient.
- The JSON body keeps the schema flexible but costs space. Keeping raw messages on book events makes this worse. Raw retention for book events is behind the recorder config flag `retain_raw_book_events` (default on).
- The planned way to handle long-term growth is a **Parquet archive or export**, which is future work. It needs no change to the `EventStore` contract.
- The backend sits behind the `EventStore` Protocol, so replacing it does not affect other components.

**Revisit when** any of these happens:
- the sustained write rate exceeds what batched WAL transactions handle on the recording host
- the single file becomes uncomfortably large (tens of GB) before the Parquet archive exists
- components split across hosts and need a shared store
