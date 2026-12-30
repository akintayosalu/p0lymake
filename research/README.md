# Research scripts

One script per finding of the results report. Each one reads the operator's local data,
writes a figure to `docs/figures/<name>.png` and the table the report quotes to
`docs/figures/<name>.md`, and nothing else. Stores are opened read-only. No store, cache or
raw data is committed, and wallet addresses only appear shortened (`0x6ac5…4b6e`).

| Script | Question | Data it reads |
|---|---|---|
| `backtest_delay` | Does copying smart wallets pay after US fees, and does the signal delay matter? | backtest ledger CSV (`polymake-backtest`, `csv` in `backtest-local.toml`) |
| `signal_delay` | How late do we see a smart wallet's trade? | shadow watcher store (`polymake-signals`, `store_path` in `signals-local.toml`) |
| `rejected_entries` | Were the entries the backtest could not fill hidden winners? | wallets store and the recording store (replays one backtest run with `polymake.backtest_cli.replay_following`) |
| `persistence` | Does a wallet's past return predict its next one? | wallets store |
| `consensus` | Does a side many tracked wallets hold win more often than its price says? | wallets store |
| `calibration` | Are pre-kickoff prices calibrated, and do underdog take-profit rules pay? | public Gamma and Data API prices, cached in `~/polymake-data/research-cache/` |
| `top_wallet` | Where does the top wallet's (by robust PnL) profit come from? | wallets store |
| `paper_run` | What did paper trading earn, and does a backtest over the same days agree? | paper store (`store_path` in `paper.toml`, read-only); for the comparison also the wallets and recording stores (replays each paper following with `polymake.backtest_cli.replay_following`) |

The module docstring of each script states its method, exclusions and caveats.

## Running

`uv sync` installs the `research` dependency group (matplotlib) with the dev tools. Run
from the checkout that holds your untracked `config/*-local.toml` files, as with the other
commands (their relative paths resolve against the current directory):

```
uv run python -m research.backtest_delay
uv run python -m research.signal_delay
uv run python -m research.rejected_entries --end 2026-12-22T02:30:43.283886+00:00
uv run python -m research.persistence
uv run python -m research.consensus
uv run python -m research.calibration
uv run python -m research.top_wallet
uv run python -m research.paper_run
```

Every script takes `--config-dir` (default `./config`) and `--out-dir` (default
`docs/figures/`). Paths can also be given directly: `--ledger` (backtest_delay),
`--signals-store` (signal_delay), `--wallets-store` (persistence, consensus, top_wallet),
`--cache-dir` (calibration), `--paper-config` and `--paper-store` (paper_run).
`rejected_entries` loads `backtest-local.toml` as `polymake-backtest` does and takes
`--following`, `--delay` (default 170 s), `--start` and `--end`.

The committed `rejected_entries` output uses `--end 2026-12-22T02:30:43.283886+00:00`, the
wallets fetch that ended the window of the committed backtest ledger. With `--end` the
wallets store is read as it stood then, and the run is the backtest's own (same window,
smart sets, ticks and flow), so its entry fills are the ledger's; the table note prints both
counts. Outcomes come from the recording store as it is now, so returns move as more games
resolve. The recording store keeps books for 30 days, so old windows cannot be re-run; the
ledger CSV is the durable record of finding 1.

`paper_run` reads `paper.toml` (default `<config-dir>/paper.toml`) and, for the backtest
comparison, `backtest-local.toml` (for the recording store); relative paths inside them resolve
against the folder above `--config-dir`, so it can run from a worktree with `--config-dir`
pointing at the checkout's `config/`. `--end` sets the cut-off (default: the paper store's
newest trading event); the store is read as it stood then, and open positions are valued at
their fresh best bid then, as `polymake-paper status` does. The backtest replays each paper
following from the run's first event with the paper's strategy, limits, wallets config and
tick at `--delay` (default 170 s), ending at the wallets store's last fetch at the latest (a
fetch after the cut-off counts, but only for wallets already known by then); it takes a few
minutes per following. `--no-backtest` skips it (it is also skipped when the recording store is
missing). The restart and recorder-gap notes are constants for the 2026-12-23 run.

`persistence`, `consensus` and `top_wallet` study wallets seeded from the sports
leaderboard, i.e. chosen on profit in the periods they compare; their tables say so, and
read `wallets-local.toml` (through `--config-dir`) to describe the seeding.

`calibration` makes network requests only when a cache file is missing: read-only public
GETs to Gamma and the Data API, one at a time with a short pause, and a generic User-Agent.
The other scripts never touch the network.

## Shared code

- `_common.py`: config and store loading (the wallets store optionally as of a time), when
  a bet was placed (`bet_date`: first entry, else the game date), the market classifier
  (team-to-win slugs: `<league>-<a>-<b>-<date>` or with a `-<a>`/`-<b>` suffix; draws,
  spreads, totals and props have other shapes), the leaderboard selection note, wallet
  shortening and the Markdown table writer.
- `_stats.py`: rank correlation, quarters, quantiles, standard errors (plain and
  cluster-robust by game or market).
- `_chart.py`: the figure style (white background, fixed series colours, 1600 x 900 px).
  Only plotting code imports it, so the tests run without matplotlib.

Tests for the pure computations are in `tests/research/` (synthetic data, offline).
