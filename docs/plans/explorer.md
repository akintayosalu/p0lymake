# Smart-wallet explorer (side tool, 2026-12-22)

A local, read-only web UI for research: pick smart wallets and see their bets, or pick a
market and see which smart wallets bet on it. Operator request during the Phase 3 review
("we are missing something"); no trading path, nothing written to any store.

## What it does
- **Wallets tab.** Pick a wallet set (any configured scorer, e.g. `sports_pnl@2`), its stored
  set (the newest, or an earlier one), a rank range, and a trade window (revised 2026-12-24:
  `docs/plans/strategies-explorer.md` 7b). Each wallet shows bets, staked dollars, the share
  staked in recorded moneylines, won–lost and P&L on resolved bets, and Polymarket's P&L. Click
  one for its bets (one bet = a wallet's fills on one outcome from its first buy on, in the
  window when that buy is): minutes before kickoff, staked, average price, sales, result, P&L
  to the result, Polymarket's position P&L, and every fill.
- **Markets tab.** Every market the picked wallets bet on in the window, with the money split
  by outcome. Click one for each wallet's bet on it. "Include ranked + every other stored
  wallet" widens either tab to all ~1,000 wallets in the wallets store.
- **Paper tab** (2026-12-23). With `--paper-config`, the paper store written by
  `polymake-paper run`. One card per portfolio (equity, realized, fees, open n/max); pick one
  for its tiles (plus unrealized, if sold now, realized by UTC day), its **open positions**
  (market and outcome, shares, average cost, cost, entry fees, opened at, exit plan, mark with
  its age, unrealized, if sold now, realized from partial exits, the signal's wallet and rank) and its **closed trades** (one
  row per entry: entry time and average price, how it closed — exit reason(s) and/or settlement
  won/lost/half — proceeds, fees, realized P&L, the signal's wallet and rank). Market and wallet
  links open the Markets and Wallets tabs.

## Data and limits
- Wallet trades and positions come from the wallets store; market names, kickoffs and results
  from the recording store (moneylines only). Markets outside the recording are named from
  their slugs (sides only where the slug shape's outcome order is verified, else "outcome N"),
  have no kickoff, and take their result from the stored positions when every wallet's agree
  (section 7b of `docs/plans/strategies-explorer.md`), else "pending".
- Trades are what `polymake-wallets fetch` stored: about the last week for capped wallets.
- Loaded once at start (about 40 s); "Reload data" re-reads every store. Smart sets are the stored ones, read at load.
- Paper: the stored events are folded in write order with the shared `Portfolio`
  (`events/portfolio.py`), bankroll and `max_open` from the paper config's settings per
  following, so equity, realized and fees match `polymake-paper status`. Each change in a
  portfolio's realized P&L and fees is booked to the entry whose position it touched, so the
  closed trades' P&L plus the open positions' realized (partial exits) equals the Realized
  tile. A trade's wallet and rank come from the `SmartFlowSignal` that caused its entry intent.
- Anomalies the `Portfolio` records are folded as it folds them: a second entry on a held token
  joins the first entry's trade; an exit fill above the shares held closes the trade with all
  its proceeds; an exit fill with nothing held adds its fee to the portfolio's fees but belongs
  to no trade (so the trades' fees can be less than the Fees tile).
- Two small differences from `status`: a portfolio found only in stored intents (not in the
  config) is shown with the config's default bankroll and `max_open`; realized by day lists only
  days with a close attributed to a trade (an anomaly day with zero P&L is omitted).
- Paper marks: computed exactly as `polymake-paper status` (`polymake.paper.stored_marks`,
  `MARK_MAX_AGE`, `sibling`, `markets_by_token`): one `now`, taken before the store is read;
  each open token's and its binary sibling's band events read over `[now - 2 h, now)`, cached
  per token; the own book, else the sibling's complement, each only if its newest event is at
  most 15 min old; feed breaks up to `now` honoured. Marks and ages are as of that `now` (shown
  on the page) until a reload. Unrealized and "if sold now" follow `status`: value at a fresh bid
  less cost and entry fees; less the taker fee to sell at that bid (the paper config's fee
  model). A position without a fresh bid (no usable book, stale, or no bids) is valued at cost
  (both are minus its entry fees), stays in the totals and is counted as unmarked; its bid shows
  "-" (no usable book or stale) or "no bid", with the age of the newest book event read.
- Positions and trades are named as in `status`: "question · outcome" (the question is cut
  with … in the table, the full name on hover).
- The paper store is opened read-only and without the run's lock, so it is safe while `run`
  writes; a missing store is never created (the tab says "no paper store"). Any failure reading
  or folding it is logged and shown on the tab; the Wallets and Markets tabs still load.

## Layout
- `src/polymake/explorer/views.py`: pure views over shared event types (tests in
  `tests/explorer/`).
- `src/polymake/explorer/paper.py`: pure paper views (portfolio fold, closed trades, mark
  states).
- `src/polymake/explorer/static/index.html`: the page (no build step, no external assets).
- `src/polymake/explorer_cli.py`: loads the stores read-only, scores sets, serves the page and
  a JSON API on 127.0.0.1 only (top-level: it wires wallets scoring, the paper config and its
  fee model to the views).

## Run
```
uv run polymake-explorer --config config/wallets-local.toml   # then open http://127.0.0.1:8765
uv run polymake-explorer --config config/wallets-local.toml --paper-config config/paper-local.toml
```
`--port` changes the port. The recording store is optional: if the drive is not mounted the
explorer still runs, without kickoffs or results. Deep links: `#wallet=0x…`, `#market=0x…`,
`#paper=<portfolio>`.

JSON routes (GET): `/api/meta`, `/api/wallets`, `/api/wallet?wallet=`, `/api/markets`,
`/api/market?cid=`; filters `scorer`, `set` (a stored set id; default the newest), `rank_from`, `rank_to`, `scope=all`, `start`,
`end` (dates, end inclusive), and for markets `q`, `league`, `recorded_only=1`.
Paper: `/api/paper` (every portfolio's summary, or `available: false` and why), and
`/api/paper/<portfolio>` or `/api/paper?portfolio=` (summary plus `positions` and `trades`).
POST `/api/reload` re-reads the stores.
