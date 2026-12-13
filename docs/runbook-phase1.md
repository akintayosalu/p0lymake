# Runbook: Phase 1 runner

The record-only runner (`uv run polymake`) records Gamma discovery and CLOB market data into
one event store. Plan: `docs/plans/phase1-runner.md`. Paths below assume the default
`data_dir` (`~/polymake-data`). Check the effective config with
`uv run polymake --check-config --config config/phase1.toml`.

## 1. Before the first run: free disk space

The disk had about **2.8 GB free on 2026-12-03**. The runner refuses to start (exit 2) when
free space on the data directory's volume is below `min_free_disk_gb` (**20 GB** by default),
and it logs the free amount. While running, it checks every minute and stops cleanly (exit 1)
if space drops below the threshold.

Free up space, or point `data_dir` at a disk with room (section 2). Lowering
`min_free_disk_gb` in `config/phase1.toml` is possible but not advised: store growth per day
is still unknown.

## 2. Moving the data

1. Stop the runner (section 4).
2. Move the whole `data_dir`. Keep `events.sqlite`, `events.sqlite-wal` and
   `events.sqlite-shm` together.
3. Update `data_dir` in `config/phase1.toml`.
4. Restart (section 3).

### External drive (HDD or SSD)

An external drive is fine: the recorder appends at most a few hundred KB/s.

- Format it **APFS** or **Mac OS Extended**, not exFAT. SQLite and the runner's lock rely on
  file locking, which is unreliable on exFAT (Disk Utility shows and changes the format).
- Point `data_dir` at it, e.g. `data_dir = "/Volumes/<drive>/polymake-data"`. The disk guard
  then checks free space on that drive.
- Keep spinning drives awake: start with `caffeinate -ims` (section 3) and turn off "Put hard
  disks to sleep when possible" in System Settings > Energy.
- Don't unplug it during a run. If it disconnects, the recorder's writes fail and the runner
  shuts down cleanly with exit 1; data already written stays intact.
- Exclude it from Time Machine and Spotlight (section 8).

## 3. Start

Run in a terminal or a tmux session:

```
caffeinate -ims uv run polymake --config config/phase1.toml
```

`-i` keeps the Mac from idle-sleeping, `-m` keeps the disk awake, and `-s` keeps the Mac awake
while on power.

## 4. Stop and force stop

(Paths below assume the default `data_dir`; replace `~/polymake-data` with yours, e.g. on an
external drive.)

- Stop: Ctrl-C, or `kill -TERM $(cat ~/polymake-data/polymake.lock)`. The runner shuts down
  in order and writes a final report row.
- Force stop: a second Ctrl-C (or a second SIGTERM) cancels the remaining shutdown waits,
  still closes the store, and exits 130.

Exit codes: 0 stopped by a signal with no fault, 1 a fault occurred, 2 startup refused,
130 forced.

## 5. Status

```
tail -f ~/polymake-data/logs/polymake.log
tail -n1 ~/polymake-data/runs/*/measure.jsonl
```

A report row is written at startup, every hour and at shutdown.

## 6. The MD9 raw switch, by hand (after about 24 h)

The runner never switches raw book retention itself (RN7). After about 24 h of recording:

1. Stop the runner (section 4).
2. In `config/phase1.toml`, set `retain_raw_book_events = false` under `[recorder]`.
3. Commit the config change.
4. Restart (section 3).

## 7. Full-store share query

```
sqlite3 -readonly ~/polymake-data/events.sqlite "SELECT type, count(*), sum(length(body)) FROM events GROUP BY type"
```

This scans the whole store. A long read holds back WAL checkpoints, so `events.sqlite-wal`
grows until the read ends (the report shows `wal_bytes` separately). The hourly report already
gives per-type rates without a scan.

## 8. Mac notes

- Keep the Mac on power and run under `caffeinate -ims`. Sleep suspends the process; on wake the
  feeds reconnect and the gap is recorded.
- Exclude the data directory from Time Machine and Spotlight (System Settings), so the
  multi-GB store is not backed up every hour or indexed constantly.
