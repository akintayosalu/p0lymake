# Plan: Phase 1 runner (composition root)

Status: **APPROVED-PENDING-OPERATOR-REVIEW.** The operator decided RN1 to RN11 and approved the CF14 change on 2026-12-03. The steps below are written against those decisions.
Author: planner, 2026-12-03 (written against `main` at `2c63f8c`; revised the same day with the operator's decisions and the S13 implementer's answers)
Architecture refs: `docs/architecture.md` (Concurrency, Build phase 1), `CLAUDE.md` hard rules 1 to 6.
Plan refs: `phase1-foundation.md` (CF6, CF7), `phase1-discovery.md` (OD10, OD13, CF11, CF19), `phase1-marketdata.md` (MD9, MD9b, MD11, MD12, CF13, CF14, CF20, S13, R8).

---

## 0. Decisions

### 0.1 Operator decisions (2026-12-03)

| # | Decision | Where it lands |
|---|---|---|
| RN1 | **The data directory is `~/polymake-data/` by default.** It is a single config value, `data_dir`, because the operator will move it to an external disk later. It holds the store (one file for every run), logs, run reports and the lock file. **Note:** the disk had about 2.8 GB free on 2026-12-03, so the RN8 guard refuses the first run until at least 20 GB is free. The runbook says this. | RN1, RN5 runbook |
| RN2 | **A.** One rotating file, `<data_dir>/logs/polymake.log`, 50 MB x 10 backups, plus stderr. INFO level, UTC timestamps, run id on every line. `httpx`, `httpcore` and `websockets` are capped at WARNING. | RN2 |
| RN3 | **A.** No automatic restarts. The services already heal themselves (WS reconnect, discovery's loop surviving failed ticks). Any other fault stops the process cleanly in CF6 order with exit code 1. | RN4b |
| RN4 | **A.** On an MD12 fatal, the process stays up with discovery only. The runner logs one CRITICAL line, every report row shows `marketdata_state=stopped_fatal`, and the exit code is 1 when the process eventually stops. | RN4b |
| RN5 | **Hourly report.** One row per hour (plus a startup row and a final row) goes to `<data_dir>/runs/<run>/measure.jsonl`, and each row is also logged as one readable INFO line. | RN3, RN4a |
| RN6 | **Counted as written.** Rows and body characters per type are counted as they are written (ST2), with no full `GROUP BY` scans. The full-store `sqlite3` one-liner is documented in the runbook. | ST2, RN5 runbook |
| RN7 | **B. Stop by hand.** There is no auto-stop, and the runner never flips raw retention itself. After about 24 h the operator stops the run, sets `retain_raw_book_events = false` and restarts (MD9). The RN8 disk guard is the safety net. | RN1, RN5 runbook |
| RN8 | **A.** The runner refuses to start, and stops cleanly (CF6 order, exit 1), when free space on the data directory's volume is below `min_free_disk_gb` (default 20). It checks every minute, and the threshold is config. | RN4a, RN4b |
| RN9 | **A.** A single process, with one asyncio loop and the in-process bus. | all |
| RN10 | **A.** TOML config read with stdlib `tomllib`, checked in at `config/phase1.toml` with `config_version = 1`. | RN1 |
| RN11 | **A.** A second SIGINT or SIGTERM during shutdown cancels the remaining waits, still closes the store, and exits 130. | RN5 |

### 0.2 CF14 amendment (approved by the operator, 2026-12-03)

**The recorder starts before anything publishes.** CF14's wording ("`marketdata.start()` …, then the recorder") would lose market data's `STARTED`, which S13 publishes the moment it starts. CF13 needs that event as the run boundary. Everything else in CF14 stands.

### 0.3 S13 behaviour this plan relies on (confirmed by the S13 implementer, 2026-12-03)

- **S13a.** After an MD12 fatal, the service closes its `marketdata.universe` subscription itself, so discovery's publishes cannot stall the bus.
- **S13b.** `stop()` after a fatal is a no-op that publishes nothing (no second `STOPPED`).
- **S13c.** `stats` stays readable after `stop()`.

### 0.4 Preconditions (checked 2026-12-03)

- **CF19 is lifted.** S12 criterion 7 has no xfail on `main`, so discovery may poll live Gamma.
- **Market-data S13 must be merged before RN4a.** The runner uses only `MarketDataService(bus, clock, cfg, transport, *, universe=None, sleep=asyncio.sleep, rng=random.random, run_id=None)`, `async start()`, `async stop()` and `stats: MarketDataStats`.

---

## 1. Goal

Add the Phase 1 composition root. It is one top-level module, **`src/polymake/runner.py`**, plus a console entry point, `uv run polymake`. It wires the existing components into one record-only process: the event store (`SqliteEventStore`, `Recorder`), the bus (`InProcessBus`), discovery (`DiscoveryService` over `HttpGammaClient`) and market data (`MarketDataService` over `WebsocketsTransport`).

The runner:
- loads a versioned pydantic config
- starts the components in the order CF6, CF11 and CF14 (as amended) require
- rehydrates discovery and market data from the store (OD10, MD11)
- tags the run with a `run_id`
- shuts down cleanly on SIGINT or SIGTERM
- handles MD12 and recorder trips (CF7, R8)
- writes logs and the first-run measurement (CF14, CF20, MD9b)

The architecture guard already exempts top-level `polymake/*.py` modules from the import rules as the composition root.

Two small additions in **`store/`** support it:
- a way to notice a recorder trip while the bus is open
- per-type write counters

There is no control API, no UI and no new component.

---

## 2. Contracts

**No changes to `events/` or `contracts/`, so there is no merge gate.** The runner config and its helpers live in `runner.py`. The runner learns market data's state (tokens, connections, MD12) from `feed.status` events on the bus.

**Normative startup order:**
1. Create the data dir and take the lock.
2. Run the free-disk check.
3. Write `run.json`.
4. Open the store.
5. Start the bus and the **recorder** (0.2).
6. Replay once (`MarketDiscovered`, `MarketLifecycleChanged`, `start = now - discovery.rehydrate_lookback`) into a list. Fold it into both `discovery.rehydrate.rehydrate` and `marketdata.universe.rehydrate_universe`.
7. Create the runner's `feed.status` subscription.
8. Call `marketdata.start()`.
9. Start discovery's `run()` task.
10. Start the monitor task.

**Normative shutdown order (CF6, CF11, CF14):**
1. Stop the monitor.
2. `discovery.stop(timeout)`, then `marketdata.stop()`.
3. `bus.close(drain=True)`, then await the feed consumer.
4. `recorder.stop()`.
5. Write the final report row.
6. `store.close()`.
7. `gamma.aclose()`, then release the lock.

Every wait is bounded by `shutdown_timeout`.

**Data directory layout** (`data_dir`, default `~/polymake-data`):
```
events.sqlite (+ -wal, -shm)        one store for every run
polymake.lock                       flock; contents = pid
logs/polymake.log (.1 … .10)        RN2
runs/<YYYYMMDDTHHMMSSZ>_<run_id>/   run.json, measure.jsonl
```

**Exit codes:** 0 means stopped by a signal with no fault. 1 means a fault occurred: a recorder trip, a discovery fatal error, the disk guard, MD12, or a shutdown stage that timed out. 2 means startup was refused: bad config, the lock is held, a store format error, or too little free disk. 130 means a forced exit (RN11).

---

## 3. Steps

Conventions are as in the earlier plans:
- `FixedClock` and `StepClock` come from `tests/conftest.py`.
- Sleeps are injected and controlled by the test, as in discovery S13 and market-data S11.
- `asyncio.wait_for(..., 1)` is used only as a hang guard.
- Data dirs are created under `tmp_path`. Tests never touch `~/polymake-data`.
- Done means `uv run ruff check . && uv run pyright && uv run pytest` passes.

Order and batches:
- **Batch 1:** ST1 and ST2 (one store worktree) run in parallel with RN1, then RN2, then RN3 (one runner worktree, run in sequence because they share one module).
- **Batch 2:** RN4a, then RN4b. These need batch 1 and S13 merged.
- **Batch 3:** RN5.

### ST1. store: notice a recorder trip while the bus is open
Files: `src/polymake/store/recorder.py`, `tests/store/test_recorder_wait.py`

Behaviour: add `async Recorder.wait_finished() -> None`. It returns once the reader and writer tasks have both ended, for any reason: a trip, a task error, or the normal end after `bus.close`. It never raises; the outcome is still reported by `stop()`. Called before `start()`, it raises `RuntimeError`.

Acceptance criteria:
1. With a working store and an open bus, `wait_finished()` is still pending after 10 `sleep(0)` turns.
2. After `bus.close(drain=True)`, it returns, and `stop()` then returns normally.
3. With a store whose `append_many` always raises, it returns **while the bus is still open** once `max_consecutive_failures` batches have failed. `stop()` then raises `RecorderFailedError`.
4. When the writer dies on an unexpected exception, it returns, and `stop()` re-raises that exception.
5. Two concurrent calls both return. Cancelling one leaves the recorder running.
6. Calling it before `start()` raises `RuntimeError`.

### ST2. store: per-type write counters on `SqliteEventStore` (RN6)
Files: `src/polymake/store/sqlite.py`, `tests/store/test_sqlite_written.py`

Behaviour: add a read-only property `written_by_type -> Mapping[str, WrittenStats]`, where `WrittenStats` is frozen and has `events: int` and `body_chars: int`. It covers rows **inserted by this instance since `open`**. `body_chars = len(body)`, which equals SQLite `length(body)` for TEXT.

The counters are updated on the event-loop thread from the write result. Duplicates and rolled-back batches do not count. The `EventStore` Protocol does not change.

Acceptance criteria:
1. A freshly opened store gives `{}`.
2. Append 3 `trade.observed` and 2 `book.delta` events (with `raw`). The counts are 3 and 2, and each type's `body_chars` equals `sum(length(body))` from `SELECT type, count(*), sum(length(body)) FROM events GROUP BY type`, run on a separate read-only connection.
3. Re-appending an identical duplicate, or a conflicting one, changes nothing.
4. An `append_many` that fails atomically (as in S14 criterion 4) changes nothing.
5. After close and reopen, the new instance starts at `{}`.
6. Mutating the returned mapping does not affect the store.

### RN1. runner: config and loader
Files: `src/polymake/runner.py` (new), `config/phase1.toml` (new), `tests/runner/test_config.py`

Behaviour: `RunnerConfig` is frozen with `extra="forbid"` and has these fields:

| Field | Default |
|---|---|
| `config_version` | `Literal[1]`, **required in files** |
| `data_dir: Path` | `~/polymake-data` (RN1). `~` is expanded, and a relative path is resolved against the current directory, at load. The directory is not created at load. |
| `discovery: DiscoveryConfig` | `DiscoveryConfig()` |
| `marketdata: MarketDataConfig` | `MarketDataConfig()` |
| `recorder: RecorderConfig` | `RecorderConfig()` (raw on for the first run, MD9) |
| `log_level` | `"INFO"` (`DEBUG`, `INFO` or `WARNING`) |
| `log_max_bytes`, `log_backups` | 50 MB, 10 (RN2) |
| `report_interval: timedelta` | 1 h (must be between 1 min and 1 h; RN5) |
| `disk_check_interval: timedelta` | 60 s (RN8) |
| `min_free_disk_gb: Decimal` | 20 (`>= 0`; 0 turns the guard off) (RN8) |
| `shutdown_timeout: timedelta` | 60 s, applied per stage |

There is no `stop_after` field (RN7 B).

`load_config(path: Path | None) -> RunnerConfig` parses TOML with `tomllib`. Any failure raises `ConfigError(ValueError)` whose message names the file and the field.

There are no credential fields, and the runner reads no environment variables.

`config/phase1.toml` holds `config_version = 1`, `data_dir = "~/polymake-data"`, `min_free_disk_gb = "20"` and `[recorder] retain_raw_book_events = true`.

Acceptance criteria:
1. `RunnerConfig()` matches the table, its `data_dir` equals `Path.home() / "polymake-data"`, and its nested configs equal their own defaults.
2. `load_config(None) == RunnerConfig()`, and no directory is created.
3. A TOML file with `config_version = 1`, `data_dir = "/Volumes/Ext/pm"`, `[discovery] poll_interval = "PT2H"`, `[marketdata.scope] top_n_per_game = 2` and `[recorder] retain_raw_book_events = false` loads with exactly those values. A second file with `data_dir = "~/x"` gives the absolute path under home.
4. A file that is missing `config_version`, or has `config_version = 2`, raises `ConfigError` naming `config_version`.
5. An unknown key at any level (top-level `api_key = "x"`, top-level `stop_after = "PT24H"`, or `[discovery] foo = 1`) raises `ConfigError` naming the key.
6. An invalid nested value (`[discovery]` with `entry_lead` greater than `watch_lead`) raises `ConfigError` carrying discovery's message.
7. A missing file, or a file that is not TOML, raises `ConfigError` naming the path.
8. Each of these raises: `report_interval = "PT2H"`, `report_interval = "PT30S"`, `min_free_disk_gb = "-1"`.
9. `config/phase1.toml` loads, with `data_dir == Path.home() / "polymake-data"`, `min_free_disk_gb == 20` and `recorder.retain_raw_book_events is True`.
10. The source text of `runner.py` contains no `environ` or `getenv`.

### RN2. runner: logging (RN2)
Files: `src/polymake/runner.py`, `tests/runner/test_logging.py`

Behaviour: `configure_logging(cfg, *, log_dir, run_id) -> Callable[[], None]` returns a teardown function. It sets up:
- a `RotatingFileHandler` on `log_dir/polymake.log` and a stderr handler, both on the root logger
- the format `<ISO-8601 UTC with ms>Z LEVEL logger run=<first 8 hex chars of run_id> message`, with the formatter's `converter = time.gmtime`
- `httpx`, `httpcore` and `websockets` at WARNING

It is idempotent.

Acceptance criteria:
1. An INFO record on `polymake.discovery` appears once in the file and once on stderr, matching `^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z INFO polymake\.discovery run=[0-9a-f]{8} `.
2. DEBUG is dropped at `INFO` and written at `DEBUG`.
3. INFO records on `httpx` and `websockets` are dropped. Their WARNING records are written.
4. With `log_max_bytes = 1024` and `log_backups = 2`, writing 10 KB leaves `polymake.log`, `.1` and `.2`, and no `.3`.
5. Calling configure twice, or teardown followed by configure, leaves exactly one file handler and one stream handler.
6. After teardown, the log file is closed and can be deleted.

### RN3. runner: measurement (pure functions; RN5, RN6)
Files: `src/polymake/runner.py`, `tests/runner/test_measure.py`

Behaviour:
- `FeedView` is frozen, with `connections: Mapping[str, frozenset[str]]`, `stopped: bool` and `last_error: str | None`. It has the properties `tokens_subscribed` (the size of the union) and `connections_open`.
- `fold_feed(view, event: FeedStatus) -> FeedView` applies these rules:
  - `STARTED` resets the view.
  - `CONNECTED(cid, toks)` sets that connection's tokens.
  - `SUBSCRIBED` adds tokens and `UNSUBSCRIBED` removes them.
  - `RESYNC_REQUESTED` changes nothing.
  - `DISCONNECTED(cid)` drops the connection. With reason `ERROR`, it also sets `last_error = detail`.
  - `STOPPED` clears all connections and sets `stopped`.
- `Sample` is frozen and holds:
  - `at` and the store sizes: `db_bytes`, `wal_bytes`, `free_disk_bytes`
  - the counters: `published_by_type` (market-data `stats.events_by_type`) and `written_by_type` (ST2)
  - the feed view: `tokens_subscribed`, `connections_open`, `marketdata_state` (`running` or `stopped_fatal`), `marketdata_fatal_detail`
  - the health counters: `recorder_failed`, `recorder_abandoned`, `bus_stalls`, `feed_dropped`
  - the run settings: `raw_book_events`
- `report_row(history: Sequence[Sample], *, run_id, final: bool, stop_reason: str | None) -> dict` returns JSON-safe output. Byte counts are ints, ratios are 4-place decimal strings, and times are ISO strings ending in `Z`.
- `format_line(row) -> str` gives the one-line INFO summary.

Acceptance criteria:
1. The fold sequence `STARTED`, `CONNECTED(s0.c1,[a,b])`, `SUBSCRIBED(s0.c1,[c])`, `CONNECTED(s1.c1,[d])`, `UNSUBSCRIBED(s0.c1,[a])`, `RESYNC_REQUESTED(s0.c1,[b])`, `DISCONNECTED(s1.c1, SERVER_CLOSE)`, `DISCONNECTED(s0.c1, ERROR, "parse_error …")`, `STOPPED` gives these `(tokens, connections)` pairs after each step: (0,0), (2,1), (3,1), (4,2), (3,2), (3,2), (2,1), (0,0), (0,0). At the end `last_error == "parse_error …"` and `stopped is True`. A later `STARTED` resets `stopped` to `False`. The input view is never mutated.
2. A single sample gives `stored_per_hour`, `published_per_hour` and `growth_bytes_per_day` as `None`, and `store_bytes == db_bytes + wal_bytes`.
3. Two samples 1 h apart, with `written_by_type["book.delta"].events` going from 0 to 36,000, give `stored_per_hour["book.delta"] == 36000`. Two samples 30 min apart with 18,000 give the same rate.
4. Growth: samples at T0 (1 GB) and T0+6 h (2.5 GB) give `growth_bytes_per_day == 6 GB`. Over 30 h of samples, the reference is the oldest sample at or after `now - 24h`.
5. Body chars of book.delta 900, book.snapshot 50 and trade.observed 50 give `book_body_share == "0.9500"`. With no writes, the share is `None`.
6. A cumulative count that goes down gives `None` for that type, never a negative rate.
7. `json.dumps(row)` succeeds, and the keys are exactly the set documented in the `report_row` docstring, including `run_id`, `final`, `stop_reason` and `raw_book_events`.
8. `format_line` contains the store size, growth per day, the three highest `stored_per_hour` types, tokens and connections, book share, free disk and `marketdata_state`.

### RN4a. runner: session startup, monitor and clean shutdown
Files: `src/polymake/runner.py`, `tests/runner/test_session.py`

Behaviour: `async run_session(cfg, deps: SessionDeps) -> int`. `SessionDeps` holds:
- `run_id: UUID`
- `clock: Clock`
- `gamma: GammaSource`
- `ws: WsTransport`
- `sleep`
- `stop: asyncio.Event`
- `disk_free: Callable[[Path], int]`, which defaults to `shutil.disk_usage(...).free`

The function follows the normative order in section 2. Each stage logs `startup: <stage>` or `shutdown: <stage>` at INFO.

`run_id` is passed to `MarketDataService(run_id=...)`. The runner also defines a thread-safe `SystemClock`, used by `main`.

The feed subscription is `bus.subscribe(FeedStatus, name="runner.feed", policy=DROP_OLDEST)`. Runner observability must never stall recording, and `STOPPED` is always the newest event, so it is never the one dropped.

The monitor wakes every `disk_check_interval`:
- It runs the disk check (RN4b).
- Every `report_interval`, it appends a `report_row` to `measure.jsonl` and logs `format_line`.
- A row is also written at startup, after the services start, and a final row at shutdown.

The lock is `fcntl.flock(LOCK_EX | LOCK_NB)` on `polymake.lock`, and the file contains the pid.

Tests use `ScriptedGammaSource` (`tests/discovery/service_helpers.py`) over the S2 Gamma fixtures and `ScriptedWsTransport` (`tests/marketdata/fakes.py`) over `session_nba_ml.jsonl`, with a real `InProcessBus` and `SqliteEventStore` under `tmp_path`, and `disk_free` stubbed above the threshold.

Acceptance criteria:
1. **Fresh run.** On an empty data dir, `stop` is set after discovery's first poll, and the function returns 0. In the store, by seq:
   - the first event is `feed.status STARTED` whose `run_id` equals the one in `run.json` (0.2)
   - the `market.discovered` count equals the in-scope count, computed as in discovery S15 criterion 1
   - the last market-data events are `DISCONNECTED(SHUTDOWN)` (one per connection) and then `STOPPED`
   - `duplicate_conflicts == 0`
2. **Order.** The `startup:` and `shutdown:` log lines (via caplog) appear exactly in the normative order in section 2.
3. **Restart (OD10, MD11).** A second session on the same data dir, with the same scripts and the same clock:
   - publishes no `market.discovered`
   - writes a second `STARTED` with a new `run_id`
   - logs non-zero rehydrate counts for both folds
4. **Rehydrated universe first.** The store is pre-seeded, using conftest factories and the WS fixture's real token and condition ids, with `market.discovered` and `→WATCHING`. Market data's `CONNECTED` for those tokens has a lower seq than discovery's first event of this session.
5. **Run files.** `run.json` has `run_id`, `pid`, `started_at` (ending in `Z`) and `config == cfg.model_dump(mode="json")`. `measure.jsonl` has a startup row first and a row with `final: true, stop_reason: "signal"` last.
6. **Hourly row.** Advancing the fake clock and sleep by `report_interval` writes exactly one more row and one INFO line starting `measure:`. The row's `published_per_hour` equals the change in `stats.events_by_type`, and its `tokens_subscribed` equals the token count of the scripted `CONNECTED`.
7. **Runs until stopped (RN7).** With no `stop` set, the session is still running after the fake clock has advanced 48 h, and has written 48 hourly rows.
8. **Single instance.** While a session holds the lock, a second `run_session` on the same `data_dir` returns 2 without opening the store, and logs an ERROR that includes the holder's pid. After the first returns, a third session acquires the lock.
9. **Startup failures.**
   - With `meta.store_format_version = "99"`, the function returns 2, publishes nothing and releases the lock.
   - With a `ws` that makes `marketdata.start()` raise, the recorder is stopped, the store is closed, and it returns 1.
10. **No leaks.** After every return, `asyncio.all_tasks()` holds only the test's task, and the lock is released.

### RN4b. runner: faults (MD12, recorder trip, discovery fatal, disk guard, timeouts)
Files: `src/polymake/runner.py`, `tests/runner/test_session_faults.py`

Behaviour:
- **MD12 (RN4 A).** The fault is detected when the feed view goes `stopped` while the runner is not shutting down. The runner then:
  - logs one CRITICAL line containing `MD12` and `last_error`
  - keeps discovery running
  - sets the session's exit code to 1

  The service has already closed its universe subscription (S13a). The normal shutdown still calls `marketdata.stop()`, which is a no-op (S13b). The final row still reads `stats` (S13c).
- **Recorder trip (RN3 A).** `recorder.wait_finished()` (ST1) returning while the bus is open is fatal. The runner logs CRITICAL and runs the full shutdown. `RecorderFailedError` from `stop()` is logged, not raised.
- **Discovery fatal (RN3 A).** The discovery task ending while not shutting down (`DiscoveryConfigError` or any escaped exception) is logged and triggers shutdown.
- **Disk guard (RN8 A).**
  - At startup, `disk_free(data_dir) < min_free_disk_gb` makes the runner return 2 before opening the store. The ERROR line gives the free space and the threshold.
  - At a monitor check, it makes the runner log CRITICAL and shut down.
- **Stage timeouts.** A stage that overruns `shutdown_timeout` is logged at WARNING with the stage name, and shutdown continues to the next stage.
- `stop_reason` takes one of these values: `signal`, `low_disk`, `recorder_failed`, `discovery_failed`.

Acceptance criteria:
1. **MD12.** The scripted WS delivers parse-error frames for a subscribed token (built in test code by corrupting a real `session_nba_ml.jsonl` frame, as in market-data S10 criteria 22 and 23) until `max_snapshot_retries` is exceeded. Then:
   - the store holds market data's `DISCONNECTED(ERROR)` and `STOPPED`
   - exactly one CRITICAL line containing `MD12` is logged
   - the session is still running
   - the next discovery poll's events are stored
   - after discovery publishes more than 1,100 events after the fault, `bus.stalls == 0` (S13a)
   - the next hourly row has `marketdata_state: "stopped_fatal"` and the detail
   - on `stop`, the function returns 1, this run has exactly one `STOPPED` in the store (S13b), and the final row's `published_by_type` is non-empty (S13c)
2. **Recorder trip.** A store wrapper fails every write after the first 10 events, and the recorder trips. The runner logs CRITICAL, logs the `shutdown:` stages in normative order, returns 1, and the final row has `stop_reason: "recorder_failed"`.
3. **Discovery fatal.** With `sports.json` scripted without a configured league, the function returns 1, the log has the `DiscoveryConfigError` message, the final row has `stop_reason: "discovery_failed"`, and market data published `STOPPED`.
4. **Disk guard.**
   - With `disk_free` returning 2.8 GB at startup and the default threshold, it returns 2, creates no store file, and logs an ERROR containing `20` (GB) and the free amount.
   - With `disk_free` dropping below the threshold at the second check, it logs CRITICAL, runs the normative shutdown, returns 1, and the final row has `stop_reason: "low_disk"`.
   - With `min_free_disk_gb = 0`, the guard never fires.
5. **Timeout.** A WS connection whose `close()` never returns makes `marketdata.stop()` overrun. The runner logs WARNING `shutdown: marketdata.stop timed out`, still closes the bus and the store, and returns 1 within the hang guard.
6. **No leaks.** No task leaks after any of criteria 1 to 4. (Operator decision 2026-12-03: relaxed for criterion 5, since a close that never returns can leave market-data tasks behind; the real transport bounds close at 5 s and the process exits after.)
7. **Review fixes (added 2026-12-03 after the RN4 review).**
    - The store is always closed: `store.close()` and the final row run in a `finally` in shutdown, even if the session task is cancelled (RN11's forced exit), and `store.close` is not time-bounded.
    - The lock file is emptied before unlock, so no stale pid is left after a clean exit. Any lock error closes the fd and returns 2. A `disk_free` error at startup returns 2.
    - The MD12 detail is the `DISCONNECTED(ERROR)` detail published just before the fatal `STOPPED`, or `None`; an older transient error is never reported. MD12 is detected as `STOPPED` with a reason other than `SHUTDOWN`.
    - If the feed watcher dies, it is logged and treated as a fault. Exceptions reaped during shutdown are logged.
    - Config: `disk_check_interval` must be `<= report_interval`.
    - RN4a criterion 4 is restated: market data's `marketdata.universe` subscription exists before discovery publishes (checked via the startup stage order), and market data subscribes the rehydrated universe's tokens. CONNECTED vs discovery seq order is not guaranteed (the WS handshake races the first Gamma poll).
    - `gamma` is owned and closed by the caller (RN5), after `run_session` returns and so after the lock is released.

### RN5. runner: CLI, signals, entry point, runbook, live smoke
Files: `src/polymake/runner.py`, `pyproject.toml` (`[project.scripts] polymake = "polymake.runner:main"`), `docs/runbook-phase1.md`, `tests/runner/test_main.py`, `tests/runner/test_live_runner.py`

Behaviour: `main(argv=None) -> int`, with argparse options `--config PATH` and `--check-config`. It:
1. loads the config, printing `ConfigError` to stderr and returning 2 on failure
2. configures logging
3. logs the pid and the absolute `data_dir`
4. builds `HttpGammaClient` (as an async context manager), `WebsocketsTransport` and `SystemClock`
5. installs SIGINT and SIGTERM handlers with `loop.add_signal_handler`. The first signal sets `stop`. A second signal cancels the remaining shutdown waits, still closes the store, and returns 130 (RN11).
6. runs `run_session`, then restores the previous handlers and tears logging down

`--check-config` prints the effective config as JSON and returns 0. It creates no files and makes no network calls.

The runbook (short) covers:
- **Before the first run: free disk space.** The disk had about 2.8 GB free on 2026-12-03. The guard refuses to start below `min_free_disk_gb` (20 GB) and logs the free amount. Free space, or point `data_dir` at a disk with room. Lowering the threshold is possible but not advised.
- **Moving the data:** stop the runner, move the whole `data_dir` (store, `-wal` and `-shm` together), update `data_dir` in `config/phase1.toml`, and restart.
- **Start:** `caffeinate -i uv run polymake --config config/phase1.toml`, run in a terminal or tmux.
- **Stop:** Ctrl-C, or `kill -TERM $(cat ~/polymake-data/polymake.lock)`. A second Ctrl-C forces the exit (130).
- **Status:** `tail -f ~/polymake-data/logs/polymake.log` and `tail -n1 ~/polymake-data/runs/*/measure.jsonl`.
- **The MD9 switch, by hand (RN7):** after about 24 h, stop the runner, set `[recorder] retain_raw_book_events = false`, commit the config change, and restart.
- **The full-store share query (RN6),** with the note that a long read holds back WAL checkpoints:
  ```
  sqlite3 -readonly ~/polymake-data/events.sqlite "SELECT type, count(*), sum(length(body)) FROM events GROUP BY type"
  ```
- **Mac notes (risk R1):** keep the Mac on power under `caffeinate -i`, and exclude the data dir from Time Machine and Spotlight.

Acceptance criteria:
1. `main(["--config", "nope.toml"])` returns 2, stderr names `nope.toml`, and no data dir is created.
2. `main(["--check-config", "--config", "config/phase1.toml"])` returns 0 and prints JSON with `"config_version": 1` and a `data_dir` ending in `polymake-data`. No directory is created and no socket is opened.
3. With `run_session` replaced by a fake that awaits `stop`, `signal.raise_signal(SIGTERM)` makes `main` return 0. The same holds for SIGINT. Afterwards `signal.getsignal` shows the previous handlers.
4. With a fake shutdown that blocks, a second SIGINT makes `main` return 130, and the fake store's `close()` was called.
5. `importlib.metadata.entry_points(group="console_scripts")` contains `polymake` pointing to `polymake.runner:main`.
6. `@pytest.mark.live` (excluded by default): `run_session` with real deps, a `tmp_path` data dir and `min_free_disk_gb = 0` (so the 2.8 GB disk does not block it), with `stop` set after 180 s, returns 0. The store has `STARTED`, at least one `market.discovered`, at least one `book.snapshot` and `STOPPED`. The last `measure.jsonl` row has `final: true` and `store_bytes > 0`.

---

## 4. Fixtures needed

No new recorded fixtures are needed.
- **Gamma:** the curated S2 files in `tests/fixtures/gamma/`. `events_sea_p1.json` is a real empty listing.
- **CLOB WS:** `tests/fixtures/clob_ws/session_nba_ml.jsonl`. Parse-error frames for RN4b criterion 1 are built in test code by corrupting a copy of a real frame.
- **Seeded stores** (RN4a criterion 4, RN4b criterion 1) use `tests/conftest.py` factories with the WS fixture market's real token and condition ids, as in market-data S14.
- **Config:** `config/phase1.toml` and small TOML files written to `tmp_path`.

---

## 5. Risks and open questions

### 5.1 Questions for `polymarket-researcher`
None.

### 5.2 Questions for the S13 implementer
All answered (0.3).

### 5.3 Engineering risks
- **R1, Mac sleep, Time Machine and Spotlight.** Sleep suspends the process. On wake, the WS connections reconnect and the gap is recorded (CF13), and discovery's clock-driven transitions may fire late. A multi-GB store may also be backed up every hour or indexed constantly. Mitigations are in the runbook (`caffeinate -i`, power, exclusions). `~/polymake-data` keeps the store out of a synced `~/Documents`.
- **R2, disk space and growth.**
  - The first run is blocked until about 17 GB more is free (RN1 note).
  - The growth rate is unknown: the market-data plan's section 5.3 gives a range from 5 to over 100 GB a day.
  - With no auto-stop (RN7), the disk guard plus the hourly `growth_bytes_per_day` figure are the safety net.
  - CF20's retention plan is the follow-up.
  - Moving to an external disk is a config change (RN1).
- **R3, rehydrate memory.** The replay is collected into a list for the two folds. That is small at first, but may reach hundreds of MB at startup after months of running. Revisit with the retention plan.
- **R4, an ad-hoc `sqlite3` read while recording.** A long read blocks WAL checkpoints, so the `-wal` file grows until the read ends. The report shows `wal_bytes` separately.

---

## 6. Out of scope

- The control or read API, and the UI (Phase 6).
- Rolling retention of book events and compact storage (CF20, MD9b follow-up), and the Parquet archive (CF4).
- Auto-stop, automatic raw switching, automatic restarts, a launchd agent and multi-process deployment (RN3, RN7, RN9).
- Hot reload of config.
- Alerting beyond logs and `measure.jsonl`.
- The sports WebSocket, wallets, signals, and anything that places or cancels orders.

---

## 7. Hard-rule check

| Rule | Compliance |
|---|---|
| 1. Paper default | Phase 1 has no execution component. The runner reads no environment variables (RN1 criterion 10), and nothing in this plan writes any. The S18.5 guard still scans `src/`, `scripts/` and `pyproject.toml`. |
| 2. No secrets | The config has no credential fields, and `extra="forbid"` rejects unknown keys (RN1 criterion 5). Gamma and the market WS are public. `run.json` dumps a config with no secrets. |
| 3. Offline tests | Every test uses scripted Gamma and WS fakes, `tmp_path` stores and injected clocks, sleeps and `disk_free`. The only network test is `@pytest.mark.live` (RN5 criterion 6). |
| 4. Bus-only coupling | `runner.py` is the top-level composition root the S18.3 exemption allows. Components never import each other. The runner reads market data's state from `feed.status` on the bus. The store additions use only `contracts/` and `events/`. |
| 5. Execution-only orders | No order code. The S18.4 guard is unchanged. |
| 6. Pluggable smart money | Not touched. |
