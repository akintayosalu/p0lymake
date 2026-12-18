# Plan: Phase 1 trim review (candidate list for the operator)

Status: **Superseded by `docs/plans/trim.md` (2026-12-17).** Previously: deferred until after Phase 2 (operator, 2026-12-16). Nothing here is decided except TR6 and TR15, which the operator chose to fix now as a small PR. When the trim resumes, redo it with a stricter brief: justify every feature against what Phases 2 to 4 actually use, aiming for about 25% of `src/` and about 50% of `tests/`; these 22 candidates fold into it.
Author: planner, 2026-12-16, against `main` at `fb2ca21` (all of Phase 1 merged).
Refs: `CLAUDE.md` hard rules 1 to 6, `docs/architecture.md`, `docs/plans/phase1-{foundation,discovery,marketdata,runner,book-storage}.md`.

## What it does (plain language)

A trim pass over Phase 1 before Phase 2 starts. It removes code and tests that no longer earn their keep, and it does not change what gets recorded.
- **Size today** (line counts on `fb2ca21`): `src/` 11,376 lines, `tests/` 35,448 lines (97 files), `scripts/` 2,963 lines.
- **If every candidate is picked**, roughly:
  - about 760 lines out of `src/`
  - about 1,200 out of `tests/`
  - 1,232 out of `scripts/` (two finished spike tools), or 1,755 if a third is dropped too
- **The biggest items:**
  - test scaffolding left behind by earlier steps: absence checks now covered by `tests/test_removed_names.py`, plus shape and docstring tests
  - the in-memory store, which nothing in production uses
  - the recorder's second task
  - full parsing of three WebSocket message types that are dropped on arrival
- **One real bug fix:** discovery's "truncated page" warning in the live run was noise (TR15).
- **One efficiency fix:** retention walks every token ever seen (TR6).
- **Unchanged:** the event bus as the only interface between components, all CLAUDE.md hard rules, every key of the recording run's health report (`measure.jsonl`) and the hourly market-data rate line.

---

## 1. Goal

Find fat in all of Phase 1 and propose cuts. Phase 1 here means `events/`, `contracts/`, `bus/`, `discovery/`, `marketdata/`, `store/`, `runner.py`, `scripts/`, `config/` and their tests.

Each candidate below is one implementer step in one component. Call-site-only edits elsewhere are allowed to keep the suite green, as in earlier plans. Each candidate records:
- its evidence (file:line)
- why it is fat
- the proposed cut
- the estimated lines removed
- the risk, and the test that proves correctness is kept
- a recommendation: **cut**, **simplify** or **keep**

Groups are ordered by value (lines saved × low risk), and so are the candidates inside each group.

## 2. Contracts

Only two candidates touch shared types, and each must merge before anything that depends on it.
- **TR5 (only if picked).** Add to `Subscription` in `src/polymake/contracts/bus.py`:
  `def drain(self, max_items: int) -> list[E_co]`
  - It is non-blocking: it returns up to `max_items` already-queued events in order, or `[]`.
  - It never raises on a sealed subscription, so a drained-then-closed queue still empties.
  - `max_items < 1` raises `ValueError`.
  - `InProcessSubscription` implements it, and the bus contract test (`tests/contracts/test_bus_contract_shape.py`) gains the member.
- **TR19.** Remove `RESERVED_EVENT_TYPES` from `polymake.events` (registry and `__all__`). No event type, field or golden changes.

No other candidate changes `events/` or `contracts/`.

---

## 3. Candidates

### 3.1 Tests (tests only; low risk; highest volume)

#### TR1. Delete step-scaffolding absence tests superseded by `tests/test_removed_names.py` — **cut**
- **Now.** Each Phase 1 step added its own "X is gone" test. E2's guard (`tests/test_removed_names.py:32-65`, `:104-110`) now scans `src/`, `tests/` and `config/` for every removed name.
- **Duplicates found:**
  - marketdata:
    - `tests/marketdata/test_config.py:163-167, 227-235, 248-257`
    - `tests/marketdata/test_mapping.py:288-326`
    - `tests/marketdata/test_book.py:385-395`
    - `tests/marketdata/test_scope.py:279-295`
    - `tests/marketdata/test_service.py:436-440, 677-681, 959-963`
    - `tests/marketdata/test_stats.py:55-56`
    - `tests/marketdata/test_connection.py:1077-1081`
    - `tests/marketdata/test_nex_frames.py:123-130`
    - `tests/marketdata/test_session.py:1160-1174`
    - `tests/marketdata/test_clob_ws_fixtures.py:1007`
  - events: `tests/events/test_feed_status.py:257` (the absence half)
  - integration: `tests/integration/test_marketdata_record.py:508`
  - runner:
    - `tests/runner/test_config.py:131-145, 211`
    - `tests/runner/test_measure.py:355, 410, 441`
  - store:
    - `tests/store/test_recorder.py:168-195`
    - `tests/store/test_sqlite_book.py:348`
    - `tests/store/test_book_contract.py:451`
  - other:
    - `tests/test_runbook.py:84-100`
    - `tests/discovery/test_config.py:219`
- **Why fat.** These are deletion receipts for merged steps. Many grep source text (`inspect.getsource`, AST walks) for private names, which breaks on harmless refactors.
- **Cut.**
  - Delete them.
  - Add the few public names the guard lacks to `IDENTIFIERS` (`map_message`, `MapResult`).
  - Keep exactly one generic "unknown key raises" test per config model. `extra="forbid"` already covers every removed key.
- **Lines.** tests about −300.
- **Correctness.** No behaviour is tested by these. The guard plus pyright plus the unknown-key tests cover reintroduction.
- **Acceptance:**
  1. `tests/test_removed_names.py` still passes and lists `map_message` and `MapResult`.
  2. For `MarketDataConfig`, `DiscoveryConfig`, `RecorderConfig` and `RunnerConfig`, `model_validate({"no_such_key": 1})` raises.
  3. No test under `tests/` calls `inspect.getsource` or `ast.parse` on a `src/` module, except `tests/test_architecture.py`.
- **Parallel.** It touches about 20 test files in every component, so it runs **alone, last**.

#### TR2. Trim type-shape and docstring-text tests — **simplify** (operator pick: these were plan criteria)
- **Now:**
  - `tests/marketdata/test_frames.py:104-330` checks pydantic itself: frozen, `extra=forbid`, field tables, "raw is required on every type".
  - `tests/contracts/test_store_contract_shape.py:205-259` asserts docstring wording.
  - `tests/marketdata/test_stats.py` (72 lines) restates the dataclass defaults.
- **Why fat.** Strict pyright and the behaviour tests already pin shapes. Docstring-substring tests were acceptance receipts (C1 criterion 2, E1 criterion 10).
- **Cut.**
  - Keep: float and int rejection, finiteness, `Malformed` context, and the out-of-range-entry test.
  - Delete: field-table, frozen and docstring-substring tests, and `test_stats.py`.
- **Lines.** tests about −250.
- **Risk.** Low. A docstring could drift from its plan text. That is acceptable: the plans are the record.
- **Acceptance:**
  1. `uv run pyright` is strict-clean.
  2. The float, int and non-finite rejection tests for `FrameDecimal` and `MicroPrice` still pass.
  3. No test reads a `src/` `__doc__` except `tests/runner/test_measure.py:418` (the report key set is a real schema).
- **Parallel.** Tests only. It conflicts with TR1 and TR7 on `test_frames.py`, so run it after TR7.

#### TR3. Deduplicate the integration rig helpers — **cut**
- **Evidence:**
  - `tests/integration/test_band_record.py:80-99` (`is_opening`, `sentinel`, `script`) and `:236-243` (`lifecycle`) re-implement `tests/integration/test_marketdata_record.py:79-117` (`is_opening`, `sentinel`, `attempt`, `life`).
  - They were copied because `life()` hardcodes the Heat market (`MARKET_ID`/`CONDITION`, `:69-70`).
  - `test_band_record.py:56` imports `rig` from another *test module*.
  - `collapse()` (`:171-176`) is re-inlined in `ref_band_states` and `fold_states` (`:158-195`).
- **Cut.**
  - Move `rig`, `TickVTime`, `is_opening`, `sentinel(frames)`, `script(frames)` and `life(market_id, condition_id, from_state, to_state, vt, **extra)` into `tests/integration/record_rig.py`.
  - Use `collapse()` in both folds.
- **Lines.** tests about −50.
- **Risk.** None; it is a pure move.
- **Acceptance:**
  1. Both integration files pass unchanged in assertions.
  2. No test module imports another `test_*.py`.
- **Parallel.** Integration only. Run it after TR9, which edits `test_band_record.py:229-230, 270-271`.

### 3.2 Store

#### TR4. Delete `MemoryEventStore` — **cut** (operator pick: reverses foundation S13)
- **Evidence:**
  - `src/polymake/store/memory.py` (289 lines) has no production user. The runner opens only `SqliteEventStore` (`runner.py:722`).
  - Its users are the store test parametrization (`tests/store/conftest.py:26-37`) and the recorder tests (`test_recorder*.py`, 46 references).
  - Every store change had to be built twice ("memory parity": T2, T3 criterion 5).
  - Phase 3's backtest replays the SQLite store (architecture component 10).
- **Cut.**
  - Delete `memory.py` and its export (`store/__init__.py:6,11`).
  - The `store` fixture becomes SQLite-only (`tmp_path`).
  - Recorder tests use `SqliteEventStore` at `tmp_path`, or a list-backed fake in `tests/store/fakes.py` where they only count appends.
- **Lines.** src about −300 (memory.py, plus what `_common.py` used only for memory). tests about −150 (memory-only cases and parity duplicates).
- **Risk.** Low to medium: the test suite is slower by the SQLite opens. No production path changes.
- **Acceptance:**
  1. The contract suites (`test_store_contract.py`, `test_book_contract.py`, `test_book_retention.py`) pass against SQLite.
  2. Every recorder CF7 test in `test_recorder_failure_policy.py` passes with the fake or SQLite.
  3. `polymake.store` has no `MemoryEventStore`.
- **Parallel.** Store track. Rebase TR6 onto it, or do TR6 first.

#### TR5. Recorder: one writer task over the subscription — **simplify, second wave** (touches contracts)
- **Evidence:** `src/polymake/store/recorder.py` (545 lines) runs a reader task that copies the bus subscription into a *second* bounded `asyncio.Queue`.
  - Plumbing: `:97-105` (`_EndOfStream`), `:121-138`, `:168-176`.
  - Reader handling: `:239-259` (reader-death), `:292-297` (`_held`), `:315-334` (read loop).
  - The bus subscription is already a bounded queue.
- **Cut.**
  - With section 2's `Subscription.drain`, one task does: `first = await sub.get()`, then `batch = [first, *sub.drain(batch_max - 1)]`, then write under CF7.
  - This deletes the reader, the private queue, the end marker, the held event and the reader-death branch.
  - The subscription's `maxsize` becomes `batch_max`, so the bound is unchanged.
  - **The CF7 policy (failed vs abandoned, the 3-single probe, trip limits) is kept as is.** It is an operator decision.
- **Lines.** src about −150; tests about −150 (`test_recorder_wait.py` and the reader-death and held-event cases).
- **Risk.** Medium: the shutdown and abandon accounting is subtle. **`recorder_failed`/`recorder_abandoned` feed the health report** (`runner.py:954-955`). Both counters and their meaning are kept.
- **Acceptance:**
  1. Every CF7 test in `test_recorder_failure_policy.py` passes unchanged.
  2. "Every pulled event ends stored, failed or abandoned" holds under a trip, a writer exception and a cancelled `stop()`.
  3. `bus.close(drain=True)` then `stop()` stores every queued event.
  4. `drain` contract:
     - 3 queued gives `drain(2)` = first 2, then `drain(5)` = 1, then `[]`
     - `drain(0)` raises
     - it works after the bus seals
- **Parallel.** The contract part merges first (`contracts/bus.py`, `bus/inprocess.py`), then the store. It conflicts with TR4 on `test_recorder*.py`.

#### TR6. Retention walks every token ever seen (operator's "T3" note) — **simplify (fix)**
- **Evidence:**
  - `src/polymake/store/sqlite.py:339`: `_NEXT_BOOK_TOKEN` reads `book_token`, whose rows are never deleted (`contracts/store.py:152-153`).
  - When nothing is old, one step's loop (`:578-588`) visits *every* token ever recorded, two queries each, inside one `BEGIN IMMEDIATE`, while the recorder waits.
  - At about 100 to 200 new moneyline tokens a day, that is tens of thousands of queries per hourly run within a year, growing without bound.
- **Cut.** One statement: `SELECT token_no FROM book_event WHERE token_no >= ? ORDER BY token_no LIMIT 1`. This seeks the primary key, so fully purged tokens are skipped. If TR4 is not picked, `memory.py:270-279` also drops empty `_TokenBook`s.
- **Lines.** src about 0; tests about +20.
- **Risk.** Low. The deletion statements are unchanged.
- **Acceptance:**
  1. 500 tokens with old rows are deleted, then 1 token gets a new row. A second `delete_book_before` runs at most 6 SQL statements, counted with `set_trace_callback` as in T1 criterion 6.
  2. Every existing T3 criterion (`tests/store/test_book_retention.py`) still passes.
  3. `book_rows_deleted` (in the health report) is unchanged for the same data.
- **Parallel.** Store track.

### 3.3 Market data (one worktree; TR7 to TR13 share `session.py`, `mapping.py` and `frames.py`, so they run in sequence)

#### TR7. Stop fully parsing the three custom-feature messages that are dropped — **simplify**
- **Evidence:**
  - `frames.py:144-176` defines `BestBidAskMsg`, `NewMarketMsg` and `MarketResolvedMsg`.
  - `:562-586, 594-596` hold their builders, with full field validation.
  - All three are then dropped by `mapping.py:248-253, 266-269`.
  - Their event types are also mapped at `session.py:174-176`.
  - MD5 only needs custom features on, for `tick_size_change` (`protocol.py:41`), plus a per-kind counter and a DEBUG line.
  - Also unused:
    - `raw` on `BookMsg`, `PriceChangeMsg`, `UnknownMsg` and `Malformed` (nothing reads it since BS13; only trades and tick sizes store `raw`, `mapping.py:145, 381`)
    - `LastTradeMsg.fee_rate_bps` (`frames.py:126`)
    - the duplicate `PING` constant (`connection.py:72` vs `protocol.py:19`)
- **Cut:**
  - Parse the three types into one `IgnoredMsg(event_type)`. It counts `dropped_by_reason[event_type]` under the same keys (`best_bid_ask`, `new_market`, `market_resolved`) and logs DEBUG.
  - Drop the unused `raw` fields and `fee_rate_bps`.
  - `connection.py` imports `PING` from `protocol`.
- **Lines.** src about −90; tests about −110.
- **Risk.** Low. A malformed `best_bid_ask` is counted under its type, not `malformed`. It never resynced anything (`session.py:166`). CF18 would bring `market_resolved` parsing back when a later plan wants it.
- **Acceptance:**
  1. Over every curated fixture, `dropped_by_reason` counts for `best_bid_ask`, `new_market` and `market_resolved` equal today's.
  2. Book, price-change, trade and tick outputs are byte-identical (`dump_event`) on `session_nba_ml.jsonl` and `nex_session.jsonl`.
  3. `TradePayload.raw` still equals the element substring for array frames (MD10).
  4. The DEBUG line appears once per ignored message.

#### TR8. `Universe`: plain mutable fold, no discarded report — **simplify**
- **Evidence:**
  - `universe.py:53-60, 82-90` is a frozen `Universe` plus an `_owned` hack (`object.__new__`) that avoids a second copy.
  - `apply` copies every market on each change (`:149-151`).
  - `RehydrateReport` (`:63-70, 161-172`) is discarded by its only production caller (`runner.py:799`).
- **Cut:**
  - `Universe` holds a `dict`.
  - `apply(universe, event) -> warnings` mutates it.
  - `rehydrate_universe` folds with the same `_step` and returns the `Universe` only.
  - `service.py:220` is adjusted, plus the runner call site.
- **Lines.** src about −35; tests about −40 (identity and report assertions in `test_universe.py`).
- **Risk.** Low: one owner (the service). Scope functions only read.
- **Acceptance:**
  1. The S7 fold criteria (orphan, identity conflict, RESOLVED terminal, `accepting_orders` override) pass.
  2. Folding the sample stream with `apply` equals `rehydrate_universe`.
  3. `runner.py` no longer unpacks a report.

#### TR9. Counters nobody reads — **cut / simplify** (none is in the health report)
- **Evidence.** These `MarketDataStats` fields are read by no `src/` code: not by `report_row` (`runner.py:943-966`) and not by the rate line (`service.py:370-385`).
  - `snapshot_diff_levels` (`stats.py:51`, bumped `session.py:532-533`): a drift-era leftover that OQ17's `book_mismatch_at_seq` replaced.
  - `mirror_ok`/`mirror_violation` properties (`stats.py:64-72`): views used by tests only.
  - `frames_by_type` (`stats.py:37`, `session.py:169-179, 242-246, 449-450`): a test probe (`test_connection.py:441, 955`).
  - `unassigned_tokens` (`stats.py:55`), already logged at ERROR (`service.py:281`).
  - `reconnects` (`stats.py:44`) and `snapshot_retries_exhausted` (`stats.py:56`, also logged at ERROR).
- **Cut.**
  - Delete `snapshot_diff_levels`, the two properties, `frames_by_type` (with `_MSG_TYPES`/`_msg_type`) and `unassigned_tokens`.
  - **Operator pick:** either delete `reconnects` and `snapshot_retries_exhausted`, or surface both in the hourly rate line (two `k=v` fields). My lean: surface them; they are real health signals.
  - Tests read `stats.mirror` directly.
- **Lines.** src about −30; tests about −45 (`test_session.py:639-670`, `:1121-1127`).
- **Risk.** Low. Nothing in `measure.jsonl` changes.
- **Acceptance:**
  1. `report_row` keys are unchanged (`tests/runner/test_measure.py:418`).
  2. The connection tests that used `frames_by_type` assert the same progress through `events_by_type` or `dropped_by_reason`.
  3. If surfaced, the rate line contains `reconnects=` and `snapshot_retries_exhausted=` at zero.

#### TR10. Flag callables vs `TokenFlags` (operator's "M7" note) — **simplify**
- **Evidence.** `SessionCore` takes two callables, `records_book` and `neg_risk_of` (`session.py:334-348`, defaults `:234-240`). It reads them only when a token joins (`:356, 405, 761-762`). Then it keeps `TokenFlags` (`:197-202`) and replaces them via `set_token_flags` (`:430-443`). The service builds the callables as lambdas over its own `_flags` dict (`service.py:297-298`). That is two mechanisms for one fact.
- **Cut.** `SessionCore(..., tokens: Mapping[str, TokenFlags])` and `add_tokens(flags: Mapping[str, TokenFlags])`. Delete the callables, their defaults and `_initial_flags`. The service passes `{t: self._flags[t] for t in tokens}`.
- **Lines.** src about −15; tests about −5 (the `make_rig` helper in `test_session_band.py`, plus `test_gaps_replay.py:80,115`, `test_connection.py:163,199`, `test_session.py:212`).
- **Risk.** Low.
- **Acceptance:**
  1. M7 criteria 1, 2 and 2a and OQ14 (flip resyncs with `RECORDS_BOOK_CHANGED`; a `neg_risk`-only change is silent) pass.
  2. One binary and one negRisk market under the defaults subscribe 4 tokens and record 3.

#### TR11. `NoBase` sentinel model — **simplify**
- **Evidence.**
  - `book.py:46-50` is a pydantic model used as a "no base" marker.
  - `apply_side_levels` returns it (`:83-96`), and every caller ignores the return value.
  - `diff_levels` returns `int | NoBase` (`:264-275`), and the session branches on `isinstance(diff, int)` (`session.py:518-519, 532`).
  - The `PriceSize` alias and `side_sizes` copy exist only for `diff_levels`.
- **Cut.** `apply_side_levels -> None`; `diff_levels -> int | None`.
- **Lines.** src about −10; tests about −10.
- **Risk.** Low.
- **Acceptance:**
  1. S6 book tests pass.
  2. `diff_levels` on a book without a base is `None`.
  3. OQ15, OQ16 and OQ17 session tests pass.

#### TR12. Single-implementation `ShardToken` Protocol and defensive `ShardPlan` freezing — **simplify**
- **Evidence.**
  - `shards.py:36-44`: the Protocol's only implementation is `scope.TokenRef` (same component).
  - `shards.py:47-48, 69-71`: `MappingProxyType` wrapping of a frozen dataclass's fields that nobody mutates.
- **Cut.** Type `plan_shards` on `TokenRef`, and use plain dicts.
- **Lines.** src about −15.
- **Risk.** Low.
- **Acceptance.** `test_shards.py` passes with `TokenRef` values.

#### TR13. `SeqCounter.peek` — **cut**
- **Evidence.** `mapping.py:106-108`; its only caller is `next` (`:111`). `SeqCounter` itself is used only by the session and the service.
- **Cut.** Inline `peek`, and move `SeqCounter` next to `SessionCore`.
- **Lines.** src about −5.
- **Risk.** None.
- **Acceptance.** CF2 (`local_seq` 1, 2, 3 per token per run; never reset by a resync or reconnect) passes.

### 3.4 Discovery (one worktree; TR14 to TR16 in sequence)

#### TR14. Service tidy: a dead warning, a double walk, a tally copy and a frozen clock — **simplify**
- **Evidence:**
  - Lifecycle emits `WARN_UNPARSEABLE_KICKOFF` (`lifecycle.py:70, 228-230`), and the service **always filters it out** (`service.py:598`). It never reaches the `TickReport`, which already counts the mapper's own warning (`mapping.py:264`, `service.py:533`).
  - `_listed_ids` (`service.py:620-632`) re-walks every listing that `extract_observations` already walked (`mapping.py:242-265`).
  - `_Tally` plus `freeze()` (`service.py:96-118`) copy field for field into `TickReport`.
  - `_FrozenClock` (`service.py:121-128`) exists only so `build_events` (`emit.py:35-76`) gets one instant.
- **Cut:**
  - Delete the lifecycle warning and the filter.
  - `ExtractResult` gains `seen_ids`.
  - `TickReport` is built once at the end from local counters, or becomes the mutable accumulator.
  - `build_events(..., now=...)` replaces the clock.
- **Lines.** src about −45; tests about −20 (`test_lifecycle_step.py:309-321, 849`).
- **Risk.** Low. `TickReport` fields and values are unchanged.
- **Acceptance:**
  1. Every `test_service_tick.py` and `test_service_run.py` assertion on `TickReport` passes.
  2. An unparseable kickoff on a tracked market keeps the known kickoff (S8 criterion 11) and is counted exactly once in `TickReport.warnings`.
  3. Each tick's events share one `ts`.

#### TR15. "Truncated page" warning on a by-id re-fetch is noise — **fix**
- **Evidence.**
  - Live run `e1b73b06`, `/Volumes/poly/polymake-run1/logs/polymake.log` line 22 (2026-12-16T04:11:59Z): `re-fetch of 1 tracked markets returned a truncated page (1 markets and a next_cursor)`.
  - `get_markets` sends `limit=len(ids)` (`gamma_client.py:150`).
  - The fixture `tests/fixtures/gamma/markets_by_id_paged.json` (limit 2, 2 markets, plus a cursor) shows the same pattern: Gamma's keyset endpoint appears to send `next_cursor` whenever the page is **full**, not only when more rows match.
  - So a complete answer is logged as a WARNING and added to `TickReport.errors` (`service.py:500-507`).
  - The `MarketsPage.next_cursor` docstring (`gamma_parse.py:143`, "set only when the asked ids exceed limit") is wrong.
  - `parse_markets_page` (`gamma_parse.py:174-176`) is an unused shim: no `src/` caller.
- **Cut.**
  - A re-fetch page is truncated only if it has a cursor **and** some asked id is missing from the returned ids. This holds whatever Gamma's cursor rule is.
  - Fix the docstring.
  - Delete `parse_markets_page` and its tests (`test_gamma_parse.py:580-624`, `test_service_tick.py:32, 356`).
- **Lines.** src about −5; tests about −30 / +15.
- **Risk.** Low. If a full page *were* really truncated, every asked id would still be present, so nothing is lost.
- **Acceptance:**
  1. 1 id asked; body has that market plus `next_cursor`. Result: observed, no error, no WARNING, not `unobservable`.
  2. 2 ids asked; body has 1 market plus `next_cursor`. Result: one error "truncated", and the missing id is not marked `unobservable` (as today).
  3. 2 ids asked; body has 1 market and no cursor. Result: the missing id is `unobservable` (OD18, as today).
- **Research (non-blocking):** RQ-T1 in section 5.

#### TR16. Discovery `RehydrateReport` is discarded — **cut** (or log it)
- **Evidence.** `rehydrate.py:24-31, 50`; its only production caller discards it (`runner.py:798`). The service uses `rehydrate(...)[0]` (`service.py:650`).
- **Cut.** `rehydrate(events) -> DiscoveryState`. **Operator pick:** delete the orphan count, or log it once at startup.
- **Lines.** src about −10; tests about −15.
- **Risk.** None.
- **Acceptance.** S10 fold criteria pass, and the orphan lifecycle event is still ignored.

### 3.5 Runner and config

#### TR17. `WrittenCounts` re-declares `WrittenStats` — **cut**
- **Evidence:**
  - `runner.py:313-327` is a runtime Protocol with the same four fields as `contracts/store.py:51-66`.
  - It forces `arbitrary_types_allowed` (`:337`).
  - It needs three accessor functions (`:415-427`).
  - `MirrorOutcome` is re-declared (`:331` vs `marketdata/stats.py:27`).
  - `_BAND_TYPES` (`:375-377`) duplicates `store/_book.py:71-73`.
- **Cut.** Type `Sample.written_by_type: Mapping[str, WrittenStats]`, use `attrgetter`, and import the shared names. The runner is the composition root, so these imports are allowed.
- **Lines.** src about −25; tests about −10.
- **Risk.** Low. **Health report:** keys and values are unchanged.
- **Acceptance:**
  1. `tests/runner/test_measure.py` passes unchanged in values.
  2. R3 criterion 6 (copies, not aliases) passes.
  3. `Sample` has no `arbitrary_types_allowed`.

#### TR18. Config knobs never set anywhere become constants — **simplify** (operator pick of the list)
- **Evidence.**
  - The committed `config/phase1.toml` and the operator's `config/run-recording.toml` set only `data_dir`, `min_free_disk_gb` and `book_retention`.
  - These knobs are set by no TOML and by no behavioural test, only by their own validation tests:
    - `MarketDataConfig.ws_url`, `backoff_multiplier`, `backoff_jitter` and `backoff_reset_after` (`marketdata/config.py:40-54`)
    - `DiscoveryConfig.listing_end_slack` (`discovery/config.py:70`)
- **Cut.** Make them module constants with the same values, and delete their validators and validation tests.
- **Keep** everything a behavioural test varies or the operator is expected to tune:
  - `both_books`
  - `market_types`
  - `band_width`
  - queue and shard sizes
  - the timeouts
  - retention
  - the disk guard
  - the leagues
  - the leads
- **Lines.** src about −15; tests about −40.
- **Risk.** Low. Tuning needs a code change. Rule 6 is not affected (no smart-money config is involved).
- **Acceptance:**
  1. Reconnect backoff sleeps in `test_connection.py` are unchanged.
  2. `end_date_max == now + horizon + 1 day` (`test_service_tick.py:1189, 1207` with the constant).
  3. A TOML naming a removed knob raises `ConfigError` naming it.
- **Parallel.** One step per component: marketdata config, discovery config.

### 3.6 Events and contracts (shared; merge first if picked)

#### TR19. `RESERVED_EVENT_TYPES` is an always-empty export — **cut**
- **Evidence.** `events/registry.py:72-74` (`frozenset()`), exported at `events/__init__.py:51, 61`. It is used only by `tests/events/test_registry.py:119-123, 319`.
- **Cut.** Delete it (section 2).
- **Lines.** src about −6; tests about −6.
- **Risk.** None.
- **Acceptance.** `polymake.events` has no `RESERVED_EVENT_TYPES`, and an unknown type still raises `UnknownEventTypeError`.

#### TR20. `_UnsignedZero` — **keep on `Price`/`Size`/`ExactDecimal`; drop from the micro types**
- **Evidence.**
  - On `MicroPrice`/`MicroSize` (`primitives.py:201-213`) it is redundant: `_SixDp` round-trips through integer micros, and `to_micros(-0) == 0` (`:158-159`).
  - On `Price`/`Size` it is **not** dead. Gamma `liquidity` `"-0"` passes `_liquidity`'s `>= 0` check (`discovery/mapping.py:106`). Without normalisation, a re-discovery could dump `"-0"` vs `"0"` and break O7 duplicate detection.
- **Cut.** Remove it from the two micro types only.
- **Lines.** src −2.
- **Risk.** None.
- **Acceptance.**
  1. `MicroPrice("-0")` and `MicroSize("-0.00")` hold `0`.
  2. `Size("-0.00")` still dumps `"0.00"` (`tests/events/test_primitives.py:184-202`).

#### TR21. Protocol audit — **keep** (result recorded so it is not re-litigated)
- **Keep:**
  - `EventBus`/`Subscription` (the bus, mandated)
  - `Venue`, `WalletScorer`, `SignalRule` and `PluginRef` (mandated)
  - `Clock` (4 implementations)
  - `GammaSource`, `WsTransport`/`WsConnection` (the offline-test seams; hard rule 3)
  - `EventStore`/`BookStore`. `BookStore` has no `src/` consumer yet, but it is the Phase 3 backtest's read seam.
- **Single-implementation Protocols that are cut instead:** `ShardToken` (TR12) and `WrittenCounts` (TR17).

### 3.7 Scripts

#### TR22. Finished spike tools — **cut two, keep two** (operator pick)
- **Evidence:**
  - `scripts/spike_analyze.py` (375 lines; Q6 absolute vs incremental, settled as W-ABS)
  - `scripts/spike_run2.py` (857 lines; F-ID, W-LIMIT and the others, all settled in `docs/polymarket/` and `tests/fixtures/*/README.md`)
  - `scripts/spike_game.py` (523 lines; an ad-hoc single-game viewer)
  - Nothing imports or tests any of them. They are cited only as provenance in `docs/polymarket/clob-market-websocket.md` and `polymarket-us-api.md`; those citations stay valid through git history.
- **Cut.** Delete `spike_analyze.py` and `spike_run2.py`.
  - Keep `spike_capture.py`: operator-owned, and the raw-capture tool for the runbook and `check_mirror.py`.
  - Keep `spike_game.py`: useful for Phase 2 checks.
  - Keep `bench_book_store.py` and `check_mirror.py`: runbook and OQ20.
- **Lines.** scripts −1,232 (or −1,755 with `spike_game.py`).
- **Risk.** None at runtime.
- **Acceptance.** `uv run ruff check .` and `pytest` pass, and `tests/test_removed_names.py:72` still finds both kept book scripts.

---

## 4. Fixtures needed

- None new. TR15 builds its by-id bodies in test code from `markets_by_id.json` (adding or removing `next_cursor`).
- TR6 builds stores in `tmp_path`.
- TR7 re-uses `session_nba_ml.jsonl` and `nex_session.jsonl` for its byte-identity check.

## 5. Risks and open questions

- **RQ-T1 (for `polymarket-researcher`, non-blocking):** does Gamma `GET /markets/keyset` (and `/events/keyset`) return `next_cursor` whenever a page holds exactly `limit` items, even when no further rows match? TR15's rule is correct either way. The answer only decides whether `limit=len(ids)+1` would also avoid the cursor, and whether the listing loop (`service.py:435-446`) makes one extra empty request per league when a page is exactly full.
- **Merge conflicts.** TR7 to TR13 all touch `marketdata/session.py` or `mapping.py`, so they run in one worktree in sequence. TR8 and TR16 both edit `runner.py:798-799` call sites, which TR17 also touches, so they need a rebase.
- **TR5** is the only medium-risk item. It is the CF7 accounting, which feeds `recorder_failed`/`recorder_abandoned` in the health report. Keep it for a second wave, after the rest has merged and a recording run has been checked.
- **TR4** removes the in-memory store, which the foundation plan built for tests and backtests. If Phase 3 wants an in-memory replay, it can load from SQLite.
- **Health report.** No candidate removes or renames a `measure.jsonl` key or a rate-line field.
  - TR9 deletes only counters that neither reads.
  - TR5, TR6 and TR17 keep `recorder_failed`, `recorder_abandoned`, `book_rows_deleted` and `written_by_type` unchanged.

## 6. Out of scope

- Any behaviour change to recording: band rules, sequence gate, mirror check, CF21 and storage format.
- Phase 2 work, including the NEX empty `transaction_hash` wallet join.
- Subscribing only to traded tokens (a later-phase decision).
- Docs other than this plan. Runbook and research notes are untouched, except where a deleted test pinned runbook text (TR1 removes those tests, not the runbook text).
- Any worktree.

## 7. Sequencing (if picked)

Every step must leave `uv run ruff check . && uv run pyright && uv run pytest` green on its own.

- **Wave A (parallel worktrees):**
  - events: TR19, TR20
  - store: TR6 → TR4
  - marketdata: TR7 → TR8 → TR9 → TR10 → TR11 → TR12 → TR13
  - discovery: TR14 → TR15 → TR16
  - runner: TR17, plus TR18 (one step per config component)
  - scripts: TR22
- **Wave B:** TR3 (after TR9). Then TR5: the contract change first, then the recorder.
- **Wave C (alone, last):** TR2, then TR1.

## 8. Hard-rule check

| Rule | Effect |
|---|---|
| 1. Paper default | No execution code is touched; no file or command sets the live flag. |
| 2. No secrets | No credential handling is touched. The evidence read was a run log, not a secret. |
| 3. Offline tests | Unchanged. TR4 moves tests to `tmp_path` SQLite. The `GammaSource`/`WsTransport` seams and `_netblock` are kept (TR21). |
| 4. Bus-only coupling | Kept. Cross-component edits are call sites only (`runner.py`). TR5 adds one bus contract method. |
| 5. Execution-only orders | Untouched. |
| 6. Pluggable smart money | `WalletScorer`, `SignalRule` and `PluginRef` are kept (TR21). TR18 touches only transport knobs. |

## 9. Summary

Line figures are approximate; a minus sign means lines removed.

| Id | Cut | src | tests | Risk | Recommendation |
|---|---|---|---|---|---|
| TR1 | Step absence tests (guard covers them) | 0 | −300 | low | cut (alone, last) |
| TR2 | Type-shape and docstring tests | 0 | −250 | low | simplify (pick) |
| TR3 | Integration rig helper duplication (`life()`) | 0 | −50 | none | cut |
| TR4 | `MemoryEventStore` | −300 | −150 | low/med | cut (pick) |
| TR5 | Recorder reader task (+ `Subscription.drain`) | −150 | −150 | medium | simplify, wave B |
| TR6 | Retention walks purged tokens | 0 | +20 | low | fix |
| TR7 | Custom-feature messages fully parsed, unused `raw`, `PING` dup | −90 | −110 | low | simplify |
| TR8 | Immutable `Universe` + discarded report | −35 | −40 | low | simplify |
| TR9 | Unread counters | −30 | −45 | low | cut (pick 2 to surface) |
| TR10 | Flag callables vs `TokenFlags` | −15 | −5 | low | simplify |
| TR11 | `NoBase` sentinel | −10 | −10 | low | simplify |
| TR12 | `ShardToken` Protocol, `ShardPlan` freezing | −15 | 0 | low | simplify |
| TR13 | `SeqCounter.peek` | −5 | 0 | none | cut |
| TR14 | Discovery service tidy (dead warning, double walk, tally, clock) | −45 | −20 | low | simplify |
| TR15 | False "truncated page" warning, `parse_markets_page` shim | −5 | −15 | low | fix |
| TR16 | Discovery `RehydrateReport` | −10 | −15 | none | cut (pick: log?) |
| TR17 | `WrittenCounts` and other runner duplicates | −25 | −10 | low | cut |
| TR18 | Never-set knobs to constants | −15 | −40 | low | simplify (pick list) |
| TR19 | `RESERVED_EVENT_TYPES` | −6 | −6 | none | cut |
| TR20 | `_UnsignedZero` on micro types only | −2 | 0 | none | simplify; keep the rest |
| TR21 | Protocol audit | 0 | 0 | — | keep |
| TR22 | Spike scripts (analyze, run2) | scripts −1,232 | 0 | none | cut (pick) |
| **Total (all picked)** | | **about −760** | **about −1,200** | | scripts −1,232 |

## 10. Operator picks

The operator decides each of these explicitly:

1. **Per candidate:** take or skip TR1 to TR22. The defaults if not picked: TR21 is keep; everything else is not done.
2. **TR4:** delete the in-memory store (this reverses foundation S13)?
3. **TR5:** do it in wave B, or defer it past Phase 2's start?
4. **TR9:** delete `reconnects` and `snapshot_retries_exhausted`, or surface them in the rate line (my lean: surface)?
5. **TR16:** delete the discovery orphan count, or log it at startup?
6. **TR18:** confirm the exact knob list.
7. **TR2:** accept deleting the docstring-text and field-table tests that were plan acceptance criteria?
8. **TR22:** delete `spike_analyze.py` and `spike_run2.py` only, or also `spike_game.py`?
9. **Batching:** confirm the wave order in section 7, so each wave arrives as one reviewable batch.
