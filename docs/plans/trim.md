# Plan: trim review (whole codebase, after Phase 2)

Status: **draft, waiting for operator picks (section 3).** Nothing here is decided. Updated 2026-12-19 with the production trace (section 2.1).
Author: main session, 2026-12-17, against `main` at `cf88c2e` (Phases 1 and 2 merged); the trace ran on `8b73630` (same `src/`).
Supersedes `docs/plans/phase1-trim.md`. Its TR6 and TR15 are merged (PR #70). Its other TR items are folded in here and cross-referenced by id.
Brief (operator, 2026-12-16): justify every feature against what Phases 2 to 4 actually use; aim for about 25% off `src/` and about 50% off `tests/`.

## 1. What it does (plain language)

- **Size today.**
  - `src/`: 13,870 lines (9,113 code, 2,479 docstring and comment, 2,278 blank).
  - `tests/`: 39,439 lines, 6,405 tests, 95 s.
  - `scripts/`: 3,687 lines.
  - Phase 1 tests are about 3.4× their source; Phase 2's are 1.3×.
- **Three kinds of `src/` cut:**
  1. **Features that answered a question the first recording run has now settled** (section 2): the mirror check, overflow scanning, the storage measurement counters, multi-connection sharding, the clock-only discovery pass, and the CF7 recorder policy. About 1,500 lines.
  2. **Smaller simplifications,** mostly carried over from the Phase 1 trim (TR items), plus merging the two WebSocket parse layers. About 600 lines.
  3. **A docstring diet.** About 1,100 lines of plan narrative restated in source.
- **Tests:** each Phase 1 suite is rebuilt as a lean, behaviour-level suite with a line budget, in the Phase 2 style. A coverage baseline taken before any cut guards it. 39.4k lines become about 19k.
- **Scripts:** delete five finished spike or measurement tools (−2,428 lines).
- **If everything is picked:**
  - `src/` goes from 13,870 to about 10,700 (−23%). Logic cuts are about 15% and prose about 8%.
  - `tests/` go from 39,439 to about 19,000 (−52%).
- **Honest limit.** Cutting logic alone gets to about 15%. Going further would mean cutting what Phase 3 needs (section 6), so the 25% target is only reached with the docstring diet.
- **Unchanged:**
  - The store file format (format 2) and every stored event's schema, so recorded data stays readable for the Phase 3 backtest. No golden files change. Enum values that are already stored stay.
  - All CLAUDE.md hard rules, and the bus as the only link between components.
  - The Phase 3 read path: `EventStore.replay`, `BookStore.read_book`, `BandBook`, `FeedStatus` breaks (CF21), `WalletScorer` and `SignalRule`.

## 2. Evidence: the first recording run

Run `e1b73b06`, 2026-12-16, 02:11Z to 13:10Z (11 h). These are figures from the final `measure.jsonl` row and the log:

| Signal | Value | Built for |
|---|---|---|
| `tokens_subscribed` / `connections_open` | **34 / 1** | up to 20 × 250 (MD4) |
| `inbound_overflows`, `overflow_frames_dropped` | **0, 0** | per-token overflow resync (BS9) |
| `resyncs_per_hour` | **{}** (none) | |
| `book_mismatch_at_seq` | 0 | |
| `mirror` | **binary 1,006,073 ok / 0 violations**; no `neg_risk` or `unknown` class seen | deciding `both_books` (OQ20) |
| `recorder_failed` / `recorder_abandoned` / `bus_stalls` | 0 / 0 / 0 | CF7 |
| `book_bytes_per_day` / `growth_bytes_per_day` | 29 MB / 200 MB | storage measurement (settled: `docs/book-storage-results.md`) |
| disconnects | 4 `server_close`, all recovered | |

Also, nothing reads *when* a market moves through `watching`, `entry_window` and `in_play`:
- Market data treats the three states alike (`marketdata/universe.py:40`).
- Wallets reads kickoff from `game_start_at` (`wallets/closes.py:67-89`).
- Phase 4 watchers can key on `game_start_at` too.

### 2.1 Production trace (2026-12-19)

Two traced recording sessions (`docs/runbook-coverage.md`) were combined with a traced `polymake-wallets fetch` and `score` and a traced test-suite run:
- `97089eee`: 2026-12-18 04:54Z to 13:27Z, the US overnight.
- `93f22ca8`: 2026-12-18 23:09Z to 2026-12-19 17:47Z, covering the evening NBA games and the next day's soccer.

**Overall, by statement (6,916 statements):**
- Production ran **82%**.
- Only tests ran **16%** (1,126 statements).
- Nothing ran **2%** (145 statements).

So most of the code is used. What production skips is mostly error handling, and that path stays.

**What the two sessions saw:**

| Signal | `97089eee` | `93f22ca8` |
|---|---|---|
| Peak tokens / connections | 132 / 1 | **234** / 1 (the per-connection cap is 250) |
| Resyncs | none | **38 `seq_gap` (epoch)**, all recovered |
| Overflows | 0 | 0 |
| Mirror check, binary | 195,757 ok / 0 violations | 4,824,860 ok / 0 violations |
| Mirror check, `neg_risk` | 166,688 ok / 0 violations | 7,018,367 ok / 0 violations |
| Recorder failed / abandoned, bus stalls | 0 / 0, 0 | 0 / 0, 0 |
| Disconnects | 3, all recovered | 3, all recovered |

**What the trace says about each candidate:**

| Candidate | Trace | Verdict |
|---|---|---|
| C2 overflow | `frame_book_assets`, `_scan_price_changes`, `_Dropped.add`, `_drop` and `on_overflow` never ran in production | **Confirmed** |
| C6 in-memory store | All of `memory.py` is tests-only | **Confirmed** |
| C7 recorder | `_write_singly`, `_record_failed`, `_abandon_unwritable`, `_collect_abandoned`, `_take_held`, `_trip` and reader death never ran in production. The simplified recorder keeps a trip. | **Confirmed** |
| C3 mirror check | It ran millions of times with 0 violations. Its `mirror_ok` and `mirror_violation` properties are tests-only. | A **design** cut. Evidence for P1 is now complete on the live side (below). |
| C1 sharding | `plan_shards` runs on every reconcile but only ever uses one shard. The peak of 234 tokens is close to the 250 cap. | A **design** cut, and riskier than first thought. P2 lean changes to **b**. |
| C10 clock-only pass | It ran: lifecycle events land exactly on boundaries (for example 00:30:00 and 14:30:00), between hourly polls. Nothing reads that precision. | A **design** cut. It is used, but not needed. |
| C8, C9 storage counters and report | Run on every write and every hour. Nothing outside the report reads them. | A **design** cut. |

**Production never ran these, but they stay:**
- **The Phase 3 read path:** `read_book`, `band_event_from_rows`, `fetch_book_page`, `BandBook`. Only the wallets closes step calls it, and no close was due during the traced fetch. 38 closes resolved in earlier fetches, so the path works.
- **Error paths:** snapshot-timeout retries, parse-error resyncs, the stale-book checks (OQ15/OQ16), the bus stall warning, the lock and disk refusals, store-format refusal, and shutdown overruns.
- **Retention deletes and the in-play resolution timeout (`_stale_resolve`):** nothing old enough or stale yet.

**Tracer caveat.** One statement shows as "never run" although the store proves it ran: the line in the discovery loop that selects the clock-only pass. Treat function-level results as solid. Cross-check a single unrun line before cutting anything because of it.

## 3. Operator picks (one table)

**Operator decisions, 2026-12-19:**
- **P1 to P8 are skipped.** The feature cuts were reviewed against the production trace (section 2.1) and are kept. None changes what gets recorded, and the removable code is modest (about 1,800 lines in all). Don't reopen them unless one gets in the way; C6, the in-memory store, is the most likely to.
- **P11: keep all scripts.** They may be useful later.
- **P12: all small carry-overs, done now.** TR19 and TR20 are in PR #92; TR8, TR9, TR11, TR14, TR16 and TR18 are in progress.
- **P9 c: no docstring diet for existing code.** The short-docstring rule is in CLAUDE.md's Code style section and applies to new code from Phase 3 on.
- **P10 c: scaffolding only (T1, about −1,000 test lines).** Delete the tests that check removed names, runbook wording, docstring text or field shapes. There is no suite rebuild (T2), and the lean-test rule is in CLAUDE.md. T1 runs after the discovery and market-data trim batches merge, because it touches the same test files.
- P13 applies only to T1, which runs alone.
- **P14 (disk): the operator will get a bigger drive later.** No retention change now.
- **T1 done (2026-12-19):**
  - Removed: 4 whole files (`test_removed_names.py`, `test_runbook.py`, `marketdata/test_imports.py`, which duplicated `test_architecture.py`, and `marketdata/test_stats.py`) and about 75 tests across 30 files.
  - About 1,000 test lines gone; the suite went from 6,400 to 6,171 tests.
  - Coverage of `src/` is unchanged at 97%, and no module is below its T0 baseline. One test was added back, for the timezone check in `MarketDataStats`.
  - **The trim is complete.**


| # | Pick | Options | Lean |
|---|---|---|---|
| P1 | Mirror check and `both_books` (C3) | **a:** cut the mirror check and keep `both_books = "neg_risk"` for good. **b:** run the OQ20 offline capture check first, which is the only part of the rule left (live: 7.0M `neg_risk` ok, 0 violations); if it is clean, set `"never"`, then cut. | a (b saves one book per negRisk market) |
| P2 | Sharding (C1) | **a:** one connection with a token cap (default 500); tokens past the cap are skipped with one ERROR. **b:** keep several connections, but chunk plainly (no game grouping, no stable placement). **c:** keep as is. | **b** (changed 2026-12-19: the peak was 234 tokens against the 250 cap) |
| P3 | Overflow (C2) | **a:** an overflow drops and reconnects that connection, so every token resyncs. **b:** keep the frame scan and per-token resync. | a |
| P4 | Recorder (C7) | **a:** one task; retry a batch, then trip; one `dropped` counter. **b:** keep CF7 and do only TR5 (one task). | a |
| P5 | Health report (C9) | **a:** a slim row of current counters; rates are computed offline from consecutive rows. **b:** keep every key. | a |
| P6 | Clock-only discovery pass (C10) | **a:** cut it, and change the `poll_interval` default from 1 h to 10 min. **b:** keep it. | a |
| P7 | In-memory store (C6, TR4) | cut / keep | cut |
| P8 | Merge the two parse layers (C4) | do it in wave B / skip | wave B, only once wave A is clean |
| P9 | Docstring diet (D1) | do / skip | do |
| P10 | Test rebuild (T1, T2) | do / skip; confirm the budgets in section 5 | do |
| P11 | Scripts (S1) | confirm the list | delete five |
| P12 | Carry-overs | TR8, TR9 (incl. surfacing `reconnects`), TR11, TR14, TR16, TR18, TR19, TR20 | **Operator decision 2026-12-19: all, now** (TR16: delete the orphan count) |
| P13 | Batching | confirm the waves in section 7 | |

## 4. Source candidates

Every candidate is one component. Call-site-only edits in `runner.py` are allowed to keep the suite green, as in earlier plans. Line counts are estimates; a minus sign means lines removed.

### 4.1 Market data (3,642 lines)

#### C1. Sharding becomes one connection (P2)
- **Now:**
  - `shards.py` (183 lines) plans up to 20 connections × 250 tokens, filled game by game, with stable placement.
  - The service opens, fills and closes shards on every reconcile (`service.py:242-325`).
  - Supporting pieces: `stats.unassigned_tokens`, and the config knobs `max_connections` and `max_tokens_per_connection`.
- **Why it is fat:**
  - The live run used 34 tokens on one connection.
  - Phase 3 replays the store and opens no connections.
  - Phase 4's direction is to subscribe only to traded tokens (your 2026-12-02 direction), which shrinks scope further.
  - Polymarket documents no per-connection limit (`docs/polymarket/clob-market-websocket.md:41`).
- **Cut:**
  - One `SessionCore` and one `ShardConnection`. Reconcile becomes a token-set diff that sends subscribe and unsubscribe frames.
  - `max_tokens_per_connection` stays as a cap (default 500). Tokens past it, in sorted order, are not subscribed. They are counted, with one ERROR per reconcile that changes the count.
  - Delete `shards.py`, `ShardToken` (TR12) and `max_connections`.
- **Lines:** src −230; tests −500 (`test_shards.py`, 346 lines, plus multi-shard service cases).
- **Trace update (2026-12-19):** session `93f22ca8` peaked at 234 tokens with moneylines only, close to the 250 cap. A busy weekend could need a second connection, and Polymarket documents no per-connection limit, so a single connection at 500 tokens is untested. The lean moves to **P2 b**:
  - Keep the per-shard connections in the service.
  - Replace the game-by-game, stable-placement planner with plain chunking: new tokens fill the lowest shard with room, and an empty shard closes.
  - Lines: src −120; tests −300.
- **Risk:** low today. If scope ever passes the cap, tokens go missing (loudly) until the cap is raised. The sharding code is in git history.
- **Acceptance:**
  1. Up to the cap, every token is on one connection.
  2. Cap + 1 gives one ERROR, and the extra token is not subscribed.
  3. A token added or removed mid-run sends the same frames and feed status as today.
  4. Every reconnect and resync session test passes.

#### C2. An overflow becomes a reconnect (P3)
- **Now:**
  - When a connection's inbound queue (10,000 frames) is full, frames are dropped.
  - Each dropped frame is scanned for the tokens it touched and the trades it carried (`frames.py:262-358`, `FrameScan`).
  - The processor then resyncs exactly those tokens (`connection.py:85-97, 306-365`; `SessionCore.on_overflow`).
  - Three counters track it.
- **Why it is fat:** the live run had 0 overflows. A precise per-token resync is an optimisation for a rare event. Trades in dropped frames are lost either way: today they are only counted.
- **Cut:**
  - On the first dropped frame, end the session.
  - The existing reconnect path resyncs every token. It publishes `DISCONNECTED` (reason `client_close`, detail `"overflow"`) and `CONNECTED`, which CF21 readers already treat as a break.
  - Keep only `inbound_overflows`.
  - `FeedReason.BACKPRESSURE` stays in the enum, because older stored data may hold it.
- **Lines:** src −150; tests −250 (`test_frame_scan.py`, plus overflow cases in `test_connection.py` and `test_session.py`).
- **Risk:** low. A reconnect re-requests every book of the connection, which costs about 30 s of gap for every token. That is acceptable for an event not yet seen.
- **Acceptance:**
  1. A full queue gives one `DISCONNECTED` status with detail `"overflow"`, then a reconnect and a fresh book for every token.
  2. `inbound_overflows` goes up by 1.
  3. No change received before the reconnect is applied after it.

#### C3. Delete the mirror check (P1)
- **Now:**
  - The core of the check is in `session.py:284-320, 631-663`.
  - It also needs:
    - the `neg_risk_of` callable, with `TokenFlags.neg_risk` (only used for the mirror class)
    - `stats.mirror` and its two properties
    - the rate-line field and the `mirror` report key
    - `scripts/check_mirror.py` (342 lines) and its test (393 lines)
    - runbook section 8
  - Its purpose was to decide `both_books` (OQ20).
- **Evidence:** binary markets had 1.0M checks and 0 violations, so `"always"` is not needed. The `neg_risk` class has not been seen yet.
- **Cut (P1a):**
  - Delete all of the above.
  - `both_books` keeps its default `"neg_risk"`: negRisk and unknown markets record both books, so no stored book ever depends on mirroring.
  - `TokenFlags` shrinks to `records_book`. The service passes the set of book-recorded tokens, which also covers TR10.
- **Cost of P1a:** negRisk markets keep their second book. That is at most one more book per market, against 29 MB/day of book data today.
- **Lines:** src −130; tests −300; scripts −342 and its test −393 (both counted under S1).
- **Acceptance:**
  1. A binary market records one book; a negRisk market records both (BS15, unchanged).
  2. A `records_book` flip still resyncs with `RECORDS_BOOK_CHANGED` (OQ14).

#### C4. One parse layer for WebSocket messages (P8, wave B)
- **Now:** a message is validated twice, as two representations.
  - `frames.py` (597 lines) parses JSON into pydantic message models through about 20 field helpers.
  - `mapping.py` (385 lines) then maps those into pydantic `BookInput`/`ChangeInput`: micro levels, the subscribed filter and drop reasons.
- **Cut:**
  - `frames.py` parses straight into the session's inputs. A message model is kept only where something reads it.
  - Folds in TR7: the three dropped custom-feature types become one `IgnoredMsg`, and the unused `raw` fields, `fee_rate_bps` and the duplicate `PING` go.
  - Also folds in TR13 (`SeqCounter.peek`).
- **Lines:** src −150 to −250 (the exact figure is confirmed in the step plan); tests −800 (`test_parse_frame`, `test_map_inputs` and `test_mapping` become one suite).
- **Risk:** medium. This path feeds every stored book event.
- **Guard:** `dump_event` output is byte-identical before and after on `session_nba_ml.jsonl` and `nex_session.jsonl`, and every `test_clob_ws_fixtures.py` assertion passes.
- **If P8 is skipped:** do TR7 alone (src −90).

#### C5. Market-data carry-overs (P12)
- **TR8:** `Universe` becomes a plain mutable fold, and `RehydrateReport` goes (−35).
- **TR9:** delete the unread counters:
  - `snapshot_diff_levels`
  - `frames_by_type`
  - `unassigned_tokens` (made moot by C1)
  - the mirror properties (made moot by C3)

  `reconnects` and `snapshot_retries_exhausted` go into the hourly rate line (−30).
- **TR11:** the `NoBase` sentinel becomes `None` (−10).

### 4.2 Store (2,247 lines)

#### C6. Delete `MemoryEventStore` (TR4, P7)
- No production user.
- Every store change had to be built twice to keep "memory parity".
- Phase 3 replays SQLite.
- **Lines:** src −300; tests −150.
- Store tests run on `tmp_path` SQLite. Recorder tests use a list-backed fake where they only count appends.

#### C7. Recorder: one task, retry, then trip (P4)
- **Now:** 545 lines, made of a reader task with a private second queue, plus the CF7 policy:
  - batch retry
  - then one event at a time
  - a 3-single "unwritable" probe
  - failed versus abandoned accounting
  - two trip limits
  - handling for reader death and writer death
- **Why it is fat:**
  - Events reaching the recorder are already validated models, so a "bad event" has no known cause. The one-by-one fallback and the failed/abandoned split exist only for that case.
  - Real failures are file-level (disk full, database locked), and the runner's disk guard catches those first.
  - The live run counted 0 and 0.
- **Cut:**
  - Add `Subscription.drain(max_items)` (TR5's contract, section 4.6).
  - One task loops: `get`, then `drain` up to `batch_max`, then `append_many` with backoff retry up to `max_attempts`.
  - On final failure it trips:
    - one CRITICAL line with the count of events dropped
    - the subscription is closed, so a `BLOCK` subscriber cannot freeze the bus
    - `stop()` raises `RecorderFailedError`
  - The runner stops with `recorder_failed` (unchanged).
  - A single `dropped` counter replaces `failed` and `abandoned`.
- **Lines:** src −340; tests −450 (`test_recorder_failure_policy.py` drops from 370 to about 80 lines; `test_recorder_wait.py` and the reader-death cases are deleted).
- **Risk:** medium-low. A single bad event would now stop the run instead of being skipped. None has been seen, and a stop is loud.
- **Acceptance:**
  1. `bus.close(drain=True)` then `stop()` stores every queued event.
  2. A transient failure (fails twice, then works) stores the batch once (O7 idempotency).
  3. A persistent failure trips within `max_attempts`, closes the subscription, makes `stop()` raise, and counts every event the recorder held in `dropped`.
  4. `drain` contract:
     - with 3 queued, `drain(2)` gives the first 2, then `drain(5)` gives 1, then `[]`
     - `drain(0)` raises
     - it works after the bus seals

#### C8. Delete the storage-measurement counters (with C9)
- **Now:**
  - The store works out each row's SQLite record size (`_book.py:241-296`, varint and serial-type maths).
  - It keeps `WrittenStats` (`events`, `body_chars`, `record_bytes`, `level_rows`) per type (`contracts/store.py:51-66`; `sqlite.py:384, 581, 613, 752, 805-840`).
  - All of this exists only for `book_share`, `book_bytes_per_day` and `book_rows_per_hour`.
- **Why it is fat:** the storage question is settled (`docs/book-storage-results.md`, option (a)). Retention and the disk guard keep the size in check, and the file size is what matters.
- **Cut:**
  - Delete `record_size`, `WrittenStats` and `written_by_type`.
  - Keep `duplicate_conflicts` and `book_duplicates`, which guard idempotency.
- **Lines:** src −130; tests −400 (`test_record_size.py` 207, `test_sqlite_written.py` 133, and parts of `test_measure.py`).

### 4.3 Runner (1,133 lines)

#### C9. Slim the health report (P5)
- **Now:** `runner.py:266-603` holds:
  - a 25-field `Sample`
  - per-type per-hour rates, book share and bytes per day
  - a 28-key report row and its summary line
  - `FeedView`/`fold_feed`, which follow feed status events on their own subscription only to count tokens and connections
- **Cut.** One row of current values:
  - `at`, `final`, `stop_reason`
  - `store_bytes`, `free_disk_bytes`, `growth_bytes_per_day`
  - `tokens_subscribed`, `connections_open`, `marketdata_state` (and its detail)
  - `published_by_type`, `resyncs_by_reason`, `dropped_by_reason`, `inbound_overflows`, `book_mismatch_at_seq`
  - `recorder_dropped`, `bus_stalls`, `book_rows_deleted`

  Every counter in the row is cumulative. Rates come offline from consecutive rows, with one snippet in the runbook.
- **Tokens and connections** are read from `MarketDataStats`. The runner is the composition root and already reads `stats.events_by_type`. So `FeedView`, `fold_feed`, the runner's feed subscription and `feed_dropped` go. TR17 (`WrittenCounts`, the duplicate names) folds in here.
- **Lines:** src −300; tests −500 (`test_measure.py` drops from 459 to about 120 lines; `test_sample_wiring.py` goes).
- **Acceptance:**
  1. The startup, hourly and final rows hold exactly the keys above.
  2. The summary line still shows store size, growth, free disk, tokens, market-data state and recorder drops.
  3. Runbook section 6's key table matches.

### 4.4 Discovery (2,332 lines)

#### C10. Delete the clock-only pass (P6)
- **Now:**
  - Between hourly polls, the run loop wakes at each market's next time boundary (`schedule.py`, 61 lines): watching at kickoff − 48 h, entry window at − 12 h, in play at kickoff, and the resolution timeouts.
  - It runs `evaluate()` to apply them.
  - It needs a spin guard and "unbuildable market" bookkeeping (`service.py:248-316, 344-355, 556-567`).
- **Why it is fat:** nothing reads when those transitions happen (section 2). `poll()` already steps every unresolved tracked market, listed or not (`service.py:540-554`).
- **Cut:**
  - The loop is: poll, then sleep `poll_interval`.
  - The `poll_interval` default changes from 1 h to 10 min, so a transition lands within 10 minutes. That is 8 leagues × 1 or 2 pages per 10 min of Gamma calls.
  - Delete `schedule.py`, `evaluate`, `_clock_only_work`, `_unbuildable` and the boundary logic.
- **Lines:** src −160; tests −400 (`test_schedule.py`, plus the evaluate cases in `test_service_run.py` and `test_service_tick.py`).
- **Risk:** low.
  - A transition's `ts` falls on a poll.
  - Market data subscribes up to 10 minutes later, 48 h before kickoff.
  - A `/sports` failure now means no transitions until the next good poll. Today the clock-only pass covers that gap. With polls every 10 min, the cost is small.
- **Acceptance:**
  1. A market whose kickoff passes between two polls moves to `in_play` at the next poll, with that poll's `ts`.
  2. A closed market past `resolution_timeout` resolves `UNKNOWN` at the next poll.
  3. Rehydrate plus the first poll after a restart gives no duplicate events (S10 criteria 2 to 4).

#### C11. Discovery carry-overs (P12)
- **TR14:** the parts C10 does not already remove: the dead lifecycle warning and its filter, the double walk of listings, the tally copy and the frozen clock (−45).
- **TR16:** `rehydrate` returns the state only (−10).

### 4.5 Config

**C12. Knobs never set anywhere become constants (TR18, P12).**
- Market data:
  - `ws_url`
  - `backoff_multiplier`
  - `backoff_jitter`
  - `backoff_reset_after`
- Discovery: `listing_end_slack`.
- **Lines:** src −15; tests −40.
- A TOML that still names a removed knob raises `ConfigError` naming it.

### 4.6 Events and contracts (wave 0; merges first)

- Add `Subscription.drain` (C7).
- Remove `WrittenStats` (C8).
- Remove `RESERVED_EVENT_TYPES` (TR19).
- Remove `_UnsignedZero` from the micro types only (TR20).
- No event type, field or golden file changes.

### 4.7 Whole source

#### D1. Docstring diet (P9)
- **Now:** 2,479 lines of docstring and comment, 18% of `src/`. Many restate plan criteria and decision ids. Examples:
  - `session.py:1-80`
  - `report_row`'s 40-line key list
  - `sqlite.py:1-45`
  - `recorder.py:1-45`
- **Rule:**
  - A module docstring is at most about 8 lines: its purpose, the invariants the code cannot show, and one plan link.
  - A function gets a docstring only when its name and types do not say what it does.
  - A decision id stays only where a reader would need to look it up.
- **Lines:** about −1,100 (half).
- **Risk:** no runtime change.
- **Timing:** one prose-only diff per component, after that component's cuts, so the two don't conflict.

## 5. Tests

### T0. Coverage baseline and production trace (done, before any cut)
- `coverage` is in the `dev` group, with config under `[tool.coverage.*]` in `pyproject.toml`. It is not in the default `addopts`.
- The per-module test coverage on `main` at `cf88c2e` is in `docs/plans/trim-coverage-baseline.txt`: 97% overall, and every module is at 90% or more.
- `docs/runbook-coverage.md` covers the production trace: it runs the recorder and the wallets job under coverage, and `scripts/coverage_split.py` separates production, tests-only and never-run lines.
- Collect at least a day of traced recording before wave A. Then check each C item against the tests-only lines.

### T1. Delete scaffolding
- `test_removed_names.py` (157): the names are gone, and pyright catches stale imports.
- `test_runbook.py` (105).
- The per-step absence tests (TR1, about 300).
- The shape and docstring-text tests (TR2, about 250).
- `marketdata/test_imports.py` (50) and `marketdata/test_stats.py` (72).
- About −950 in all.

### T2. Rebuild each suite to a budget (Phase 2 style)
- Tests are behaviour-level: a few tests per behaviour, parametrised tables in place of near-duplicate cases, and one helpers module per component.
- No per-criterion micro tests.
- One tester per component, in parallel.

| Suite | Now | After feature cuts (est.) | Budget |
|---|---|---|---|
| marketdata | 12,245 | ~10,300 | 5,000 |
| discovery | 8,243 | ~7,800 | 3,500 |
| store | 4,336 | ~3,300 | 2,000 |
| events | 3,408 | ~3,200 | 1,500 |
| integration | 2,781 | ~2,700 | 1,500 |
| runner | 2,509 | ~1,900 | 1,200 |
| top level | 2,026 | ~1,600 | 900 |
| bus + contracts | 1,324 | ~1,300 | 800 |
| wallets (Phase 2) | 2,567 | 2,567 | 2,567 (untouched) |
| **Total** | **39,439** | **~34,700** | **~19,000** |

**Top level:**
- `test_architecture.py` (754 lines) becomes about 350. It keeps the four rule checks over the real tree (imports, `place_order`, the live flag, network use), with one negative test each. The catalogue of bypass variants goes.
- `test_network_block.py` (259 lines) becomes about 80.

**Guard for every rebuilt suite:**
1. Branch coverage of each kept module stays at or above its T0 baseline minus 3 points. A bigger drop needs a line in the batch summary saying why.
2. **Keep-list.** Before deleting, the tester lists every test that pins a bug found in review or in a live run (from `fix` commits and plan review notes). Each stays, possibly merged into a table.
3. These stay as the end-to-end guards:
   - the recorded-fixture tests: `test_clob_ws_fixtures.py` byte identity, the Gamma fixture tests and the Data API fixture tests
   - the record → replay integration tests
4. The whole suite runs in 60 s or less.

## 6. Kept on purpose (so it is not re-litigated)

- **Sequence gate, band storage, gap resync, OQ15/OQ16 stale-book handling.** They decide which books are stored, and Phase 3 backtests on them.
- **The discovery lifecycle states and their events.** They are stored, cheap, and Phase 4 uses them. Collapsing them would mean a schema change.
- **`FeedStatus` and its shape rules.** Wallet closes (CF21 breaks) and the Phase 3 replay read them.
- **The bus** (`BLOCK`/`DROP_OLDEST`, stall warning). It is mandated by rule 4 and small.
- **`EventStore.replay`, `BookStore.read_book`, `BandBook`.** These are the Phase 3 read path.
- **The store format check and the read-only open.** They protect recorded data: format-1 archives exist, and wallets reads the live store.
- **Retention, the disk guard and the lock file.** Unattended daily recording needs them.
- **Wallets (Phase 2).** Already lean (tests are 1.3× the code). Gamma and the Data API repeat about 60 lines of HTTP retry code. Sharing it would need a cross-component module, which is not worth it.
- **Protocol seams** (TR21).
- **`spike_capture.py` and `spike_join_lag.py`.** The raw-capture tool, and the wallet-join reference until Phase 3 ports the join into `signals/`. Delete the join script and its tests then.

## 7. Sequencing

Every step leaves `uv run ruff check . && uv run pyright && uv run pytest` green. Each step is one staged batch in one component.

- **Wave 0 (alone):**
  - T0 is done. Collect a traced recording day first.
  - contracts and events (section 4.6), with call-site edits only
- **Wave A (parallel worktrees):**
  - market data: C3, then C2, then C1, then C5
  - store: C6, then C8, then C7
  - discovery: C10, then C11, then C12 (discovery)
  - scripts: S1
- **Wave A2:** runner C9 (it needs the market-data and store counters settled), then C12 (market data).
- **Wave B:** C4 (market data), if P8 is picked.
- **Wave C (parallel, one tester per component):** D1 for the component, then T1 and T2 for its suite.
- **Docs (one PR):**
  - `docs/runbook-phase1.md`: section 1 (the benchmark goes), section 6 (report keys), section 8 (mirror becomes one line)
  - mark `phase1-trim.md` as superseded

## 8. Scripts

**S1.** Delete:
- `spike_analyze.py` (375)
- `spike_run2.py` (857)
- `spike_game.py` (523)
- `check_mirror.py` (342, with C3)
- `bench_book_store.py` (331, with C8)

Also delete their tests (`test_check_mirror_script.py` 393, `test_bench_script.py` 46). The research notes that cite them stay valid through git history.

That is −2,428 lines of scripts and −439 of tests.

## 9. Totals (everything picked)

| | Now | Cut | After |
|---|---|---|---|
| `src/`, logic (C1 to C12, 4.6) | 13,870 | about −2,100 | |
| `src/`, docstrings (D1) | | about −1,100 | **about 10,700 (−23%)** |
| `tests/` | 39,439 | about −20,400 | **about 19,000 (−52%)** |
| `scripts/` | 3,687 | −2,428 | 1,259 |
| Test run time | 95 s | | 60 s or less |

## 10. Hard-rule check

| Rule | Effect |
|---|---|
| 1. Paper default | No execution code is touched. No file or command sets the live flag. |
| 2. No secrets | No credential handling is touched. The evidence came from a run log and a report file. |
| 3. Offline tests | Unchanged. The `_netblock` guard stays (trimmed tests only). The fixture tests stay. |
| 4. Bus-only coupling | Kept. Cross-component edits are runner call sites only. C9 reads `MarketDataStats` from the composition root, as it already does. |
| 5. Execution-only orders | Untouched. The `place_order` check in `test_architecture.py` stays. |
| 6. Pluggable smart money | `WalletScorer`, `SignalRule` and `PluginRef` are untouched. |
