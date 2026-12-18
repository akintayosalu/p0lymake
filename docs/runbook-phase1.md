# Runbook: Phase 1 runner

The record-only runner (`uv run polymake`) records Gamma discovery and CLOB market data into
one event store. Plans: `docs/plans/phase1-runner.md` and `docs/plans/phase1-book-storage.md`.
Paths below use `/Volumes/poly/polymake-run1`, the fresh `data_dir` of your local
`config/run-recording.toml` (section 3); replace it with yours. Commands run from the main
checkout.

The Phase 2 wallets job, which reads this store, has its own runbook: `docs/runbook-wallets.md`.

## 1. Disk space

The runner refuses to start (exit 2) when free space on the data directory's volume is below
`min_free_disk_gb`, and it logs the free amount. While running, it checks every minute and
stops cleanly (exit 1) if space drops below the threshold. The default, 20 GB, suits a shared
system disk. On the dedicated drive `config/run-recording.toml` sets `"5"`; keep at least that.

Expected size:
- `book_bytes_per_day` (section 6) scales each hour to a day. Peak hours read up to about
  **0.8 GB/day** and most hours far lower. Report readings that stay above about 1 GB/day.
- `growth_bytes_per_day` in the same report is the real daily figure (store growth over the
  last 24 h).
- After 30 days, retention (section 7) holds book data at about **7–12 GB**. Trades,
  discovery and `feed.status` are kept forever and keep growing slowly.
- `/Volumes/poly` is a 29 GB drive that also holds the two format-1 archives (about 11 GB,
  section 9). With the 5 GB guard, the high end of 30 days may not fit. Watch
  `free_disk_bytes` and move the archives to another disk before space runs short. An 8–12
  hour run needs well under 1 GB.

## 2. Moving the data

1. Stop the runner (section 5).
2. Move the whole `data_dir`. Keep `events.sqlite`, `events.sqlite-wal` and
   `events.sqlite-shm` together.
3. Update `data_dir` in your config file.
4. Restart (section 4).

### External drive (HDD or SSD)

An external drive is fine: the recorder appends at most a few hundred KB/s.

- Format it **APFS** or **Mac OS Extended**, not exFAT. SQLite and the runner's lock rely on
  file locking, which is unreliable on exFAT (Disk Utility shows and changes the format).
- Point `data_dir` at it (section 3). The disk guard then checks free space on that drive.
- Keep spinning drives awake: start with `caffeinate -ims` (section 4) and turn off "Put hard
  disks to sleep when possible" in System Settings > Energy.
- Don't unplug it during a run. If it disconnects, the recorder's writes fail and the runner
  shuts down cleanly with exit 1; data already written stays intact.
- Exclude it from Time Machine and Spotlight (section 10).

Benchmark the drive once before the first run (offline; it writes a synthetic Sunday hour of
book traffic to a temporary store on the drive and deletes it afterwards):

```
uv run python scripts/bench_book_store.py --dir /Volumes/poly
```

It prints one line; `deltas_per_s` should be at least 2,000.

## 3. A fresh `data_dir` for the new code

The new code writes store format 2 (compact book tables). It has no converter, so it needs a
fresh, empty `data_dir`. Your local, untracked `config/run-recording.toml` is the whole file
below; recreate it from this if it is lost:

```
config_version = 1
data_dir = "/Volumes/poly/polymake-run1"
min_free_disk_gb = "5"
book_retention = "P30D"
```

For later edits, this is the exact final form. Top-level keys come first and the
`[marketdata]` table last: a key written below a `[table]` line belongs to that table, so a
top-level key placed there is refused.

```
config_version = 1
data_dir = "/Volumes/poly/polymake-run1"
min_free_disk_gb = "5"
book_retention = "P30D"

[marketdata]
both_books = "neg_risk"
```

Before the first start, check the config (it prints the effective values, or the error and
exit 2):

```
uv run polymake --check-config --config config/run-recording.toml
```

Never point `data_dir` at `/Volumes/poly/polymake-3h` or `/Volumes/poly/polymake-nex`. Those
are the format-1 archives (section 9). The store refuses them (exit 2), but only after the
runner has already written `logs/`, `polymake.lock` and `runs/<id>/run.json` into that
folder; only `events.sqlite` stays untouched.

Old local configs are refused too (exit 2, with the key named): remove any
`[marketdata.scope]` table and the old raw book setting under `[recorder]`.

## 4. Start

The first run is an **8–12 hour recording run**, started just before an evening of live
games. Run in a terminal or a tmux session:

```
caffeinate -ims uv run polymake --config config/run-recording.toml
```

`-i` keeps the Mac from idle-sleeping, `-m` keeps the disk awake, and `-s` keeps the Mac awake
while on power. Stop it after the games (section 5).

## 5. Stop and force stop

- Stop: Ctrl-C, or `kill -TERM $(cat /Volumes/poly/polymake-run1/polymake.lock)`. The runner
  shuts down in order and writes a final report row.
- Force stop: a second Ctrl-C (or a second SIGTERM) cancels the remaining shutdown waits,
  still closes the store, and exits 130.

Exit codes: 0 stopped by a signal with no fault, 1 a fault occurred, 2 startup refused,
130 forced.

## 6. Status and the hourly report

```
tail -f /Volumes/poly/polymake-run1/logs/polymake.log
tail -n1 /Volumes/poly/polymake-run1/runs/*/measure.jsonl
```

A report row is written to `measure.jsonl` at startup, every hour and at shutdown. Rates are
for the last hour; the other values are totals since that run started. Keys to watch:

| Key | What to look for |
|---|---|
| `book_bytes_per_day` | Book data written in the last hour, scaled to a day. Peak hours up to about 0.8 GB/day, most hours far lower; report readings that stay above about 1 GB/day (section 1). |
| `book_rows_per_hour` | `{"book_event": n, "book_level": n}` book rows written in the last hour. |
| `book_share` | Share of all written bytes that is book data. |
| `resyncs_per_hour` | Resyncs by reason. `seq_gap` (a missed sequence number) and `records_book_changed` (a token started or stopped recording its book) are normal in small numbers; a steady climb is worth a look. |
| `md_dropped_per_hour` | Dropped messages by reason. Normal, and possibly large: `out_of_band` (outside the recorded band), `snapshot_unchanged`, `book_not_recorded` (a token whose book is not recorded), `awaiting_delta` (a change while a token waits for its book) and `duplicate_entry`. `unsequenced_entry` (a change without a sequence number) should stay near 0. `stale_unsequenced_book` (a late copy of a book already held) and `pre_request_book` (a book older than its resync request) are harmless in small numbers. |
| `overflow_frames_dropped`, `overflow_trades_lost`, `inbound_overflows` | Should stay 0. Non-zero means the Mac or drive fell behind; the affected tokens resync, but lost trades are not recovered. |
| `mirror` | `{class: {ok: n, violation: n}}` for the classes `neg_risk`, `binary` and `unknown`: whether a market's two tokens moved as mirror images. Totals for this run only. Feeds the `both_books` decision (section 8). |
| `book_mismatch_at_seq` | Should stay 0. Non-zero means the local book differed from the exchange's at the same sequence number (the local one is then replaced); report it. |
| `book_rows_deleted` | Book events removed by retention since the start (section 7). A lower bound. |

The log's hourly rate line prints the same market-data counters by name, even at zero.

## 7. Book retention

Book data older than `book_retention` is deleted at startup and then every
`retention_interval`, in small steps in the background. Discovery, lifecycle, trades and
`feed.status` are kept forever. Both keys are optional:

```
book_retention = "P30D"       # default 30 days; must be at least 1 day
retention_interval = "PT1H"   # default 1 h; between 1 minute and 1 day
```

Write durations as strings like these. A bare number means seconds (`book_retention = 30` is
30 seconds and is refused). The database file does not shrink: freed space is reused, so the
file levels off after about 30 days. `book_rows_deleted` is a lower bound: deletions already
committed by a pass that failed or was interrupted are not counted. A failed pass is logged as
an ERROR and retried at the next interval; it does not stop the runner.

**Caution: clock jumps.** Retention measures age against the Mac's system clock. A forward
jump of N days deletes the oldest N days of book data early, and a jump of 30 days or more
deletes all of it, recent data included. The deletion cannot be undone. Keep "Set time and
date automatically" on. If the clock is badly wrong, stop the runner (section 5) and fix the
clock before restarting, since retention also runs at startup.

## 8. After the next recording run: mirror check and `both_books`

`both_books` (under `[marketdata]`, default `"neg_risk"`) decides which markets also record
the book of their second token: `"never"` (one book per market), `"neg_risk"` (both books
where the market is negRisk or unknown) or `"always"`. Work through these steps in order:

1. **Read the mirror counters.** `mirror` is a total per run, so after a restart add up the
   last row of every run:
   ```
   uv run python -c '
   import glob, json, sys
   total = {}
   for f in glob.glob(sys.argv[1] + "/runs/*/measure.jsonl"):
       rows = open(f).read().splitlines()
       for cls, counts in (json.loads(rows[-1])["mirror"] if rows else {}).items():
           for k, n in counts.items():
               total.setdefault(cls, {}).setdefault(k, 0)
               total[cls][k] += n
   print(total)
   ' /Volumes/poly/polymake-run1
   ```
2. **Take a 30-minute capture while games are trading** (for example during the evening's
   games; it connects to Polymarket on its own and can run alongside the runner):
   ```
   uv run python scripts/spike_capture.py --ws-minutes 30
   ```
   It writes `data/spike/<run>/` (`ws.jsonl` and `gamma/*.json`), where `<run>` is the UTC
   start time.
3. **Build the class map and check offline.** The map gives each market its Gamma `negRisk`
   flag, the same way discovery reads it:
   ```
   uv run python -c '
   import glob, json, sys
   run = sys.argv[1]; m = {}
   for f in glob.glob(run + "/gamma/event_*.json"):
       ev = json.load(open(f))
       for mk in ev.get("markets", []):
           flags = [v for v in (ev.get("negRisk"), mk.get("negRisk")) if isinstance(v, bool)]
           if mk.get("conditionId") and flags:
               m[mk["conditionId"]] = any(flags)
   json.dump(m, open(run + "/neg_risk.json", "w"))
   print(len(m), "markets")
   ' data/spike/<run>
   uv run python scripts/check_mirror.py data/spike/<run>/ws.jsonl --neg-risk data/spike/<run>/neg_risk.json
   ```
   It prints one line per market and a `total` line per class. A class's offline violations
   are `a_violation + b_violation + c_violation`; `b_skew` is not a violation. A market
   missing from the map is `unknown`.
4. **Decide `both_books`** (rule confirmed by the operator 2026-12-15, OQ20):
   - `"never"` only if the `neg_risk` class (and `unknown`, if present) has at least 1,000
     live `ok` checks, 0 live violations and 0 offline violations. Offline `unknown`
     violations block `"never"`.
   - `"always"` if the `binary` class shows violations, live or offline.
   - Otherwise keep `"neg_risk"`, including when there are too few checks to tell.

   Set it under `[marketdata]` (section 3) and restart (sections 5 and 4).

## 9. Format-1 archives and the `store-format-1` tag

`/Volumes/poly/polymake-3h` and `/Volumes/poly/polymake-nex` hold store format 1, which the
current code refuses. The git tag `store-format-1` (commit `d9574a7`, already created) marks
the last code that reads it.

The archives were closed cleanly in WAL mode, so there is no `-wal` or `-shm` file next to
them. A plain `sqlite3 -readonly <path>` then fails with "unable to open database file";
open them as immutable instead. This writes nothing:

```
sqlite3 -readonly "file:/Volumes/poly/polymake-3h/events.sqlite?immutable=1" "SELECT seq, type, ts_us, body FROM events ORDER BY seq DESC LIMIT 5"
sqlite3 -readonly "file:/Volumes/poly/polymake-nex/events.sqlite?immutable=1" "SELECT seq, type, ts_us, body FROM events ORDER BY seq DESC LIMIT 5"
```

`immutable=1` is only safe while no `-wal` file exists next to the archive. If one ever
appears, copy all three files instead.

To read an archive with the old code, do it only while the runner is stopped:

1. Copy the archive to **another disk**, not `/Volumes/poly`, so the copy can't eat into the
   recording drive's 5 GB guard. The old store opens files read-write, so never give it an
   archive itself:
   ```
   sqlite3 -readonly "file:/Volumes/poly/polymake-3h/events.sqlite?immutable=1" ".backup /Volumes/<other>/polymake-3h.sqlite"
   ```
   (Or copy `events.sqlite` together with any `-wal`/`-shm` file.)
2. Check out the tag, preferably in a separate worktree with its own `.venv`:
   ```
   git worktree add ../polymake-format-1 store-format-1
   cd ../polymake-format-1 && uv sync
   ```
   Or, in the main checkout, `git checkout store-format-1` and `uv sync`. Go back with
   `git checkout main` and `uv sync`.
3. Read the copy with that version's store:
   ```
   uv run python -c '
   import asyncio, sys
   from polymake.runner import SystemClock
   from polymake.store import SqliteEventStore

   async def main() -> None:
       store = await SqliteEventStore.open(sys.argv[1], clock=SystemClock())
       async for stored in store.replay():
           print(stored.seq, stored.event.type)
       await store.close()

   asyncio.run(main())
   ' /Volumes/<other>/polymake-3h.sqlite
   ```
   `replay` also takes `start`, `end` (UTC datetimes) and `types`.
4. Remove the worktree when done: `git worktree remove ../polymake-format-1`.

Never start the runner on an archive (section 3).

## 10. Mac notes

- Keep the Mac on power and run under `caffeinate -ims`. Sleep suspends the process; on wake the
  feeds reconnect and the gap is recorded.
- Exclude the data directory from Time Machine and Spotlight (System Settings), so the
  multi-GB store is not backed up every hour or indexed constantly.
