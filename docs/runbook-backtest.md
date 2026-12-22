# Runbook: backtest

`polymake-backtest` asks whether copying smart sports wallets still pays after the delay
between their trade and the moment we see it. It is a one-shot command you run by hand. It
opens the wallets store and the recording store read-only, writes nothing to either and
places no orders: fills come from the simulated venue over our recorded books. Plan:
`docs/plans/phase3-signals.md`. Commands run from the main checkout.

## 1. Setup

1. `cp config/backtest.toml config/backtest-local.toml` (untracked).
2. Set `wallets_config` to your local wallets config (its `store_path` is the wallets store)
   and `recording_store_path` to the recorder's `events.sqlite`. Read-only opening is safe
   while the recorder runs.
3. Optional: `start` / `end` (UTC, `end` exclusive), `delays`, and `csv` for the ledger.
   `start` defaults to the recording store's first event; `end` to the earlier of its last
   event and the last `polymake-wallets fetch`, since wallet trades stop there. An explicit
   `end` after the last fetch is kept with a WARNING (orders after the fetch are missing);
   run a fetch first. The 8 followings (2 rule versions x 4 wallet subsets) and `fixed@1`
   are already listed.

A bad key or an unknown rule, scorer or strategy exits 2 before any store is opened.

## 2. Run

```
uv run polymake-backtest --config config/backtest-local.toml
```

Exit 0 ok, 1 on failure (see the log on stderr), 2 for a config error. Smart sets are
re-scored in memory at each UTC midnight of the window, so a long window takes longer.

## 3. Reading the output

- **Table:** one row per following x delay x sport (and `all`) x exit. `kickoff` sells into
  the recorded bids 2 minutes before kickoff; `resolution` holds to the result. Columns:
  positions, markets, wallets, mean return per $ under each fee model (`us` is the
  headline), hit rate, a 95% market-clustered bootstrap interval of the `us` mean, `thin`
  below 30 markets, and why rows were left out (`exit_no_book`, `unresolved`, ...).
- **Funnel:** per following and delay, where every smart order went: engine dispositions
  (`not_in_set`, `rank_filtered`, `rule:<reason>`) and signals, then strategy skips (`held`,
  ...) and intents, then `filled`, `no_book` (recording gap or dead recorder), `no_liquidity`
  (nothing within the limit) and `retention` (books older than 29 days are gone).
- **CSV ledger:** one row per entry fill with levels, exit status and every return. It is
  the durable record: books older than 30 days are deleted, so old windows cannot be re-run.

## 4. Caveats

- **Optimistic.** Candidates come from today's leaderboard (selection bias), our own market
  impact is ignored and US fees are applied to International books.
- **Delay 0 is an oracle**, an upper bound, not a scenario. About 170 s is the realistic
  delay (measured p50 ~158 s).
- **Thin until weeks of recording.** Fills need our band books at that moment; recording has
  run continuously only since 2026-12-19. Expect `thin` and many `no_book` for a while.
- **Pending exits.** A position whose kickoff exit (K - 2 min) is after the recording's last
  event has no exit book yet: it shows as `exit_no_book` in the `kickoff` rows and as
  `unresolved` in the `resolution` rows, mixed with real recording gaps. The log line
  `N pending exits, game not played yet in the recording` gives how many; re-run after the
  game for their result.
- An exit is fixed at entry time; if the kickoff moved earlier it is in-play (flagged in the
  ledger).
