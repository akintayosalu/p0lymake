# Smart-wallet explorer (side tool, 2026-12-22)

A local, read-only web UI for research: pick smart wallets and see their bets, or pick a
market and see which smart wallets bet on it. Operator request during the Phase 3 review
("we are missing something"); no trading path, nothing written to any store.

## What it does
- **Wallets tab.** Pick a wallet set (any configured scorer, e.g. `sports_pnl@2`), the day it
  is scored as of (in memory, history cut at that midnight UTC, same as the backtest's
  re-scoring), a rank range, and a trade window. Each wallet shows bets, staked dollars, the
  share staked in recorded moneylines, won–lost and P&L on resolved bets. Click one for its bets
  (one bet = a wallet's fills on one outcome in the window): minutes before kickoff, staked,
  average price, sales, result, P&L to the result, the Data API's all-time position P&L, and
  every fill.
- **Markets tab.** Every market the picked wallets bet on in the window, with the money split
  by outcome. Click one for each wallet's bet on it. "Include ranked + every other stored
  wallet" widens either tab to all ~1,000 wallets in the wallets store.

## Data and limits
- Wallet trades and positions come from the wallets store; market names, kickoffs and results
  from the recording store (moneylines only). Markets outside the recording show their slug,
  "outcome N", no kickoff and result "pending"; their Data API position P&L still shows.
- Trades are what `polymake-wallets fetch` stored: about the last week for capped wallets.
- Loaded once at start (about 40 s); "Reload data" re-reads both stores. A wallet set is scored
  the first time it is asked for (a second or two) and cached.

## Layout
- `src/polymake/explorer/views.py`: pure views over shared event types (tests in
  `tests/explorer/`).
- `src/polymake/explorer/static/index.html`: the page (no build step, no external assets).
- `src/polymake/explorer_cli.py`: loads the stores read-only, scores sets, serves the page and
  a JSON API on 127.0.0.1 only (top-level: it wires wallets scoring to the views).

## Run
```
uv run polymake-explorer --config config/wallets-local.toml   # then open http://127.0.0.1:8765
```
`--port` changes the port. The recording store is optional: if the drive is not mounted the
explorer still runs, without kickoffs or results. Deep links: `#wallet=0x…`, `#market=0x…`.

JSON routes (GET): `/api/meta`, `/api/wallets`, `/api/wallet?wallet=`, `/api/markets`,
`/api/market?cid=`; filters `scorer`, `as_of`, `rank_from`, `rank_to`, `scope=all`, `start`,
`end` (dates, end inclusive), and for markets `q`, `league`, `recorded_only=1`.
POST `/api/reload` re-reads the stores.
