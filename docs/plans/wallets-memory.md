# Plan: wallets job memory

Status: built 2026-12-30. Operator asked for it before the daily job moves to the server.

## Problem

`polymake-wallets score` needed 5.7 GB on the server (2026-12-30, 1.1 GB store); the unit allows
2.5 GB high / 3 GB max. Both `fetch` and `score` read every wallet event into one list of pydantic
rows (1.12 M positions, 1.14 M trades), and the store grows by 60 to 90 MB on a normal day.

Smaller rows were measured first: shared values and field sets still need about 2.2 GB, so the
cap would be reached again within weeks.

## Design

- `StoredWallets` (`wallets/stored.py`) makes one pass over the store and keeps only each
  wallet's event numbers, its watermarks and the closes. `events(wallet)` reads one wallet.
- `SqliteEventStore.read_events(seqs)` is the new read behind it. No format change.
- `score` feeds a `ScoringRun` one wallet at a time. This relies on a rule now stated in the
  `WalletScorer` contract: a wallet is judged on its own rows and the closes, never against other
  wallets. A scorer that ranks wallets against each other needs a different run.
- `fetch` loads a wallet's stored rows only while that wallet is fetched, 8 wallets at a time
  (the client allows 4 requests in flight). New rows are still held until the run stores them.
- Closes read only the trades on tokens that are due.

The backtest and `research/` still fold the whole history; they run on the Mac.

## Results (Mac, store of 2026-12-30, as of 06:00 UTC)

| | Before | After |
|---|---|---|
| `score` peak memory | 5,468 MB | 341 MB |
| `score` time | 53 s | 55 s |
| Smart sets (3 scorers, 1,121 candidates) | – | identical |
| `fetch` peak memory (real run on a copy: 1,286 wallets, 16 min) | not measured | 544 MB |

The new code also resolved the 46 kickoff prices of the 2026-12-30 run again, all equal to the
stored ones.
