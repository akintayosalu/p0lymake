# Runbook: wallets job

`polymake-wallets` is a one-shot job you run by hand, once a day or whenever you want fresh
sets. It has no scheduler and places no orders. Plan: `docs/plans/phase2-wallets.md`.

- `fetch` seeds wallets from the Data API sports leaderboard and stores the positions that are
  new or changed since the last run. With a recording store configured, it also stores those
  wallets' trades and the kickoff prices ("closes") of the tokens they traded, taken from the
  recorder's books.
- `score` folds everything stored and writes one `SmartWalletSet` per configured scorer
  (`sports_pnl@1`, `pre_kickoff@1`).

Everything goes into the wallets store, a separate file from the recorder's `events.sqlite`. The
recording store is only ever opened read-only, so the job can run while the recorder is running.
Commands run from the main checkout.

## 1. One-time setup

1. Copy the tracked template to an untracked local file:
   ```
   cp config/wallets.toml config/wallets-local.toml
   ```
2. In `config/wallets-local.toml`, set:
   ```
   store_path = "~/polymake-data/wallets.sqlite"
   recording_store_path = "/Volumes/poly/polymake-run1/events.sqlite"
   ```
   - `store_path` is the wallets store. The job creates the file and its folder. A path that
     is the recording store, or any file named `events.sqlite`, is refused (exit 2).
   - `recording_store_path` is the recorder's live store (runbook-phase1 section 3). It must be
     a format-2 store, never an archive (section 6).
3. `store_leagues` (optional) picks which leagues' rows are stored. When it is unset, the job
   stores our 8 leagues (`nba nfl epl lal bun sea fl1 ucl`, the same list discovery uses).
   `store_leagues = ["*"]` keeps every row, untagged ones included (about 3 times the size).
   The scorers always use their own pinned leagues, whatever is stored.

All keys are checked at load time. A bad value exits 2 with the file and the field named,
before any store is opened or any request is sent.

## 2. Daily run

On the server, the daily run is `polymake-wallets.timer` (11:00 UTC: `fetch`, then `score`, also
after a failed `fetch`). Its log is `journalctl -u polymake-wallets` (`docs/runbook-server.md`).
On the Mac:

```
caffeinate -ims uv run polymake-wallets fetch --config config/wallets-local.toml
uv run polymake-wallets score --config config/wallets-local.toml
```

- The first `fetch` takes about **20–30 minutes**: it reads each seeded wallet's whole history.
  Later runs read only what is newer than the stored watermarks, so they are much faster.
- Run `score` after `fetch`. It is quick and needs no network.
- Ctrl-C stops a run. Positions are stored in one batch when the `fetch:` line prints, and
  trades when the `trades:` line prints. Anything not yet stored is fetched again next run.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | OK. |
| 1 | A wallet failed to fetch, or the run failed (for example the recording store could not be read, or `--as-of` is in the future). Whatever was already stored stays stored. Rerun later; failed wallets are retried. |
| 2 | Config error, or the store folder cannot be created. Nothing was opened or sent. |

## 3. Reading the `fetch` report

`fetch` prints up to three blocks: positions (`fetch:`), trades (`trades:`) and closes.

```
fetch: seeded=… fetched=… failed=… capped=… requests=… new=… unchanged=… bad_rows=…
new rows by league: bun=… epl=… nba=… …
outside store_leagues: N rows read and not stored this run (L leagues, U untagged rows); top: …
trades: fetched=… failed=… capped=… requests=… new=… unchanged=… bad_rows=…
new trades rows by league: …
closes: band_mid=… band_sibling=… data_api_trade=… none=…
```

| Field | Meaning |
|---|---|
| `seeded` | Wallets taken from the leaderboard this run (top `seed_top_n` per `seed_periods`, merged). Stored wallets are fetched as well. |
| `fetched` | Wallets read successfully. |
| `failed` | Wallets whose fetch failed (logged as a warning, usually network trouble). They are retried next run and make the exit code 1. |
| `capped` | Wallets that hit the 10-page cap. Their oldest rows in the window are not read, so they are flagged `capped` in the sets. This is normal for market-maker-sized wallets. |
| `requests` | Data API calls made. HTTP retries are not counted. |
| `new` | Rows stored: new rows, or changed versions of stored rows. |
| `unchanged` | Rows equal to what is stored already, so not stored again. |
| `bad_rows` | Rows skipped because they failed to parse. Should stay near 0; report a steady count. |
| rows by league | `new` per slug prefix. |
| `outside store_leagues` | Rows read but not stored because their league is not in `store_leagues`, with the top 5 prefixes. Only printed when there are any. |
| `closes` | Kickoff prices worked out this run, by source: `band_mid` (the recorder's book mid at kickoff), `band_sibling` (one minus the other token's mid), `data_api_trade` (the last stored trade by a tracked wallet in the 30 minutes before kickoff) and `none` (no price). A close is worked out once the game is at least 1 hour past kickoff. |

The log line `store: duplicate_conflicts=…` should be 0.

`score` prints one block per scorer, `<id>@<version> as_of=… candidates=… selected=…`, then the
top 20 wallets with their score, market count and `capped` flag.

## 4. Options

- **`fetch --full`** ignores the stored watermarks and reads every wallet's whole history again.
  Run it once after widening `store_leagues`, so the newly added leagues get their older rows.
  It takes as long as a first run.
- **`score --as-of 2026-12-10T00:00:00Z`** scores the history as it was knowable at that time.
  A timezone is required and the time must not be in the future.
- **`score --no-save`** prints the sets and stores nothing.

## 5. Keep the recorder running

`pre_kickoff@1` needs **at least 20 markets per wallet** with a priced close. Closes only exist
for games the recorder was recording around kickoff (it gives the kickoff times and the books).
Keep the recorder running every day with games (runbook-phase1 section 4). Until enough game
days are recorded, `pre_kickoff@1` selects few or no wallets. That is expected.

Store size: about **450 MB** after the first `fetch` with our 8 leagues. It grows slowly after
that. If the wallets store is on the recorder's drive, it counts against the recorder's
`min_free_disk_gb` guard.

## 6. Troubleshooting

- **`no recording store (…): trades and closes skipped`** (warning). Either
  `recording_store_path` is unset, or the file is not there, for example because the drive is
  not mounted. Positions are still stored (exit 0). Mount the drive, check the path and run
  `fetch` again: trades and closes are picked up on the next run.
- **`recording store has no kickoffs`** (warning). The recording store has no discovered
  games yet. Trades and closes are skipped; this clears once the recorder has run.
- **Flaky network.** Failed wallets show in `failed=` and the exit code is 1. Run again
  later; the next run retries them.
- **`trades and closes failed; the positions are stored`**, with a store format error. The
  path points at a format-1 archive (`/Volumes/poly/polymake-3h` or `/Volumes/poly/polymake-nex`),
  which is refused unmodified. Point `recording_store_path` at the current run's
  `events.sqlite`.
- **Read-only open fails naming `-wal`/`-shm`.** A read-only open needs write access to the
  store's folder, unless the `-wal` and `-shm` files next to it already exist (they do while the
  recorder runs). Check the drive is mounted read-write.

## 7. Exploring the results

`notebooks/wallets_explore.ipynb` shows what the selected wallets win on, the "listing sniper"
pattern, a robust-profit ranking (for information only) and the market-maker rule's inputs.
Install its dependencies with `uv sync --group explore`. Point it at a **copy** of the wallets
store, and clear all outputs before committing.
