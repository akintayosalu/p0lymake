# Plan: Phase 4 paper trading (`risk/`, `watchers/`, sizing, live paper venue, `polymake-paper`)

Status: APPROVED 2026-12-22; operator picks in section 6.1. API facts:
`docs/polymarket/phase4-paper.md`. Builds on `docs/plans/phase3-signals.md`.

## What it does (plain language)
A long-running `polymake-paper` command trades on paper, live. It polls the followed smart
wallets (as the shadow watcher does), turns their trades into signals, sizes an entry, checks
it against risk limits, and fills it against the **live** order book at that moment, without
sending anything to Polymarket. A watcher then manages each position until it is closed: it
exits on the exit plan (a time, a take-profit or a stop-loss), and settles it at the game's
result. Every step is an event in the command's own store, so a restart resumes open positions
and `polymake-paper status` shows positions, P&L and how much of each risk limit is used.

Example: `0x6ac5…` buys Spurs at 0.59; we see it ~150 s later. `fixed@2` sizes 1% of a $10,000
paper bankroll ($100). The risk gate checks the game, sport and total exposure and the daily
loss limit, and approves. The paper venue buys ~166 shares at the live asks (0.60). There's no
take-profit, so the watcher holds; Spurs win; the position settles at $1.00 a share:
+$66 gross, less the taker fee.

Same event flow as the backtest (architecture: "live, paper and backtest run the same event
flow"), so the backtest also runs risk and watchers (PD11).

## 1. Event flow
```
TradePoller → WalletTradeSeen → SignalEngine → SmartFlowSignal → StrategyEngine
  → OrderIntent(entry) → RiskGate → RiskDecision(approved | resized | blocked)
  → Oms(SimulatedVenue + LiveQuoteSource: band books folded from this process's own feed)
  → OrderFilled | OrderRejected → Portfolio (shared fold) → Watchers
Tick (every 10 s live; every 60 s in replay while positions are open) → Watchers
  → OrderIntent(exit, reason) → RiskGate (exits are never blocked) → Oms
MarketLifecycleChanged(resolved) → Watchers → PositionSettled
DiscoveryService (own Gamma polling) → market events → MarketIndex, Portfolio, and, only for
  markets with a signal or an open position, MarketDataService → BandSnapshot/BandDelta
```
The paper command is independent of the recorder (PD1 b): it runs its own discovery and its
own market WebSocket, subscribed only to the tokens it trades (the root forwards a market's
events to `MarketDataService` when a signal for it appears or a position is open; no change to
`marketdata/`).

## 2. Contracts (merge first)
- `events/order.py`: `ExitPlan` gains `take_profit: Price | None` and `stop_loss: Price | None`
  (`exit_at=None` still means hold). `OrderIntentPayload` gains
  `reason: Literal["entry","exit_at","take_profit","stop_loss","kill"]`. `OrderFilledPayload`
  gains `fees: ExactDecimal` (USDC, from the venue's fee model).
- `events/risk.py`: `RiskDecision` (intent_id, verdict, approved_size, reasons).
- `events/position.py`: `PositionSettled` (portfolio, entry intent, token, condition, shares,
  payout per share). P&L is not on the event: the `Portfolio` fold computes it, so there is one
  source of truth (changed in C1 review).
- `events/clock.py`: `Tick` (not stored).
- `events/portfolio.py`: `Portfolio`, a pure fold over fills, settlements and market events:
  open positions per token (shares, cost, fees, exit plan, sport, condition), realized P&L,
  P&L per UTC day, exposure per market, sport and total, and equity marked at cost. Risk,
  watchers and `status` all read it. It is idempotent (an intent is forgotten once filled,
  rejected or blocked) and never raises on stored history: events it cannot reconcile are
  applied as far as safe and listed in `anomalies`, which `status` shows.

## 3. Steps (one PR per area, ~400–700 lines each)
**C1 events + portfolio.** The contracts above, goldens, and fold tests (open, partial exit,
settle, half payout, fees).

**R1 risk.** `risk/gate.py` `RiskGate` handler with `RiskLimits` config (PD5). Entries:
block, or shrink to the tightest remaining room (per market, sport, total, open-position
count); block all entries after the day's realized loss limit or while the kill switch is on
(PD6). Exits are always approved. Every limit is configurable per portfolio (PD5). Pure apart
from an injected `kill_switch()` callable. When the switch turns on, the watchers sell every open
position (PD7 b; below).

**S1 strategy.** `fixed@2` (PD3, PD4): notional = bankroll fraction, limit = smart vwap + 3¢
(as `fixed@1`), exit plan from config. `StrategyEngine` stops scheduling exits (watchers own
them); `fixed@1` keeps its kickoff exit through the watcher's `exit_at` path. From the C1
review: one position per **(portfolio, token)**, not per token, so three followings can hold
the same token; and a `blocked` `RiskDecision` frees the token like an `OrderRejected`.

**W1 watchers.** `watchers/engine.py` `WatcherEngine` handler (PD10): on `OrderFilled` it
opens a watched position; on `Tick` it checks `exit_at`, then take-profit and stop-loss
against the injected `QuoteSource` best bid. At kickoff the book is cleared
(`clearBookOnStart`), so it tolerates `NoQuote` for a few minutes and retries; in-play it uses
the same rules (no score feed, PD9). On `MarketLifecycleChanged` resolved it emits
`PositionSettled` (1, 0 or 0.5 per share); unknown outcomes stay open and are flagged. While the
kill switch is on, every open position gets an exit intent (`reason="kill"`, sell into the bids);
one that finds no book (e.g. the kickoff clear) is retried on each tick until it is sold (PD7 b).

**E1 execution.** `Oms` acts on `RiskDecision` (approved or resized) instead of raw intents,
and fills carry `fees` from a `FeeModel` (PD8: the Polymarket US taker fee, `theta × shares ×
p × (1−p)` rounded to the cent, theta 0.0695 by default and configurable). New `execution/venues/live.py`
`LiveQuoteSource`: folds `BandSnapshot`/`BandDelta`/`FeedStatus` events into books with the
shared `book_at` rules (so paper and backtest read books the same way) and, for a token that
was just subscribed, waits up to 10 s for its first snapshot before answering `no_book`.
(`orderMinSize` and tick sizes: Phase 5, see 3.1.)

**B1 backtest parity (PD11).** Replay adds `RiskGate`, `WatcherEngine` and synthetic `Tick`s.
The report gains a risk funnel (approved, resized, blocked by reason) and keeps its four fee
models on the ledger (the backtest OMS runs without fees, so nothing is charged twice). Existing results must not change when limits are off and the
exit plan is the kickoff exit (regression check).

**P1 `polymake-paper`.** `run`: its own `DiscoveryService` and `MarketDataService` (reusing the
recorder runner's wiring), the shadow's poller loop, and the handlers above, dispatched
in-process; a `Tick` every 10 s; its own store on the USB drive in a separate folder from the
recording (`/Volumes/poly/polymake-paper/paper.sqlite`, operator pick), holding every event
including the traded tokens' band events; at startup it restores the portfolio, watchers and rule state
from that store; lock file; hourly status line (equity, open positions, risk usage, lag).
`status`: a table of open positions with their marks and unrealized P&L, plus realized P&L by
day and following. Config `config/paper.toml`, runbook `docs/runbook-paper.md`. Paper only:
the OMS refuses a live venue, and nothing reads `POLYMAKE_LIVE`.

**N1 paper results (`research/paper_run.py`, results finding 8).** After the run, read the paper
store read-only at a cut-off through the explorer's `PaperBook` (a Decimal view of closed trades
and open positions) and `polymake-paper status`'s marks (shared with `polymake-explorer` in
`paper_book.py`). Per following: realized P&L, return on bankroll, closed trades, win rate,
mean return per position with a market-clustered bootstrap, fees, open positions at bid, and
positions held on both sides of one game, with their P&L. Compare with `replay_following`
over the same window (paper strategy, limits, wallets config and tick): entries, overlap on
token and wallet, and paired returns held to the result. Figure and table in `docs/figures/`.

### 3.1 Batch 2 outcomes (R1, S1, W1, E1; cross-track review 2026-12-23)
- **S1**: a portfolio holds a token for the whole run (freed only by a rejection or a blocked
  decision), so there is no re-entry after a take-profit; this keeps `fixed@1` backtest results
  unchanged.
- **W1**: every exit (kill, `exit_at`, take-profit, stop-loss) first needs a book; `NoQuote` is
  counted and retried, so no orders are sent at the kickoff clear or while waiting for the
  result. No exit is sent once a market has resolved; a position whose exit is in flight at
  resolution is settled for what the exit leaves.
- **E1**: `orderMinSize` (5) and per-market tick sizes are **not** enforced: the paper venue
  fills any size and our limits sit on the 0.01 grid, valid on 0.01 and 0.001 markets. Moved to
  Phase 5 (live venue). `LiveQuoteSource` must be fed from its own task (see its docstring).
- **For B1**: wire `StrategyEngine(schedule_exits=False)` with the watchers (never both owning
  `exit_at`); "limits off" means large limits (`daily_loss=0` blocks every entry).
- **For P1**: a **restore mode**: rebuilding from the store must not re-decide stored intents
  (the gate must apply stored `RiskDecision`s) or re-place orders (gated OMS replays stored
  fills); one bankroll value per portfolio feeds both `StrategyEngine` and `RiskGate`; feed
  `LiveQuoteSource` outside the handler dispatcher.
- **P1a outcomes, for P1b** (review 2026-12-23): append each dispatch's input and outputs in
  one `append_many`; a dispatch that raises stops the run (restart restores from the store);
  restore reads the store in write (`seq`) order; subscribe a token through a `QuoteSource`
  wrapper on its first quote (waits up to 10 s, blocking the serial dispatcher); dispatch and
  store smart sets as `SmartWalletSet` events; drop re-polled wallet trades whose id is already
  stored before dispatch; the hourly line reuses `status()` / `format_status` with `fetch_marks`.

## 4. Risks and open questions
- **USB drive**: the paper store lives on the external drive, which unmounted twice during
  Phase 3 (idle sleep on battery). Run under `caffeinate -dims` and plugged in; startup refuses
  if the folder is missing, and a lost drive stops the command (restart resumes from the store).
- **First book after subscribing**: a token's book arrives about a second after its market is
  forwarded to the feed; the quote source waits up to 10 s. Measure in P1.
- **Kickoff**: the clear's signature on the WS and when it happens are [U]; the watcher just
  retries on `NoQuote`. Resting orders don't exist in paper (taker only).
- **Settlement lag**: about 2 h after the final whistle in one sample; positions stay open
  until discovery sees the resolution. `market_resolved` (dropped by the recorder today) could
  shorten this later.
- **No edge**: the signals lost in the backtest; paper P&L is expected near zero or negative
  after fees. Phase 4 proves the execution layer, not the strategy.

## 5. Not built
Polymarket US venue and real orders (Phase 5); maker or resting orders; the sports score
WebSocket (PD9; later idea: record scores to study price reactions); one task per position
(PD10 b, the ideal end state); UI (Phase 6, the explorer is separate); splitting into processes.

## 6. Operator decisions (pick explicitly)
| # | Decision | Options | Recommendation |
|---|---|---|---|
| PD1 | Where live books come from | **a** read the recorder's store as it writes (reuse `RecordedQuoteSource`); **b** its own WebSocket connection inside `polymake-paper` | b: independent of the recorder (down ~55% of the backtest window), real time, reusable in Phase 5 |
| PD2 | Followings to paper-trade | **a** one (`follow1-pnl1-all`, most signals); **b** 2–3 side by side, each with its own paper portfolio; **c** all 8 | b: `follow1-pnl1-all`, `follow1-pnl2-top20`, `follow2-pnl1-all` |
| PD3 | Sizing (`fixed@2`) | **a** fixed $100; **b** 1% of a $10,000 paper bankroll per entry, following equity; **c** scale with the smart wallet's stake, capped | b |
| PD4 | Exits | **a** hold to the result only; **b** hold, plus optional take-profit and stop-loss in config (off by default); **c** also keep the kickoff exit | b (the kickoff exit lost in the backtest) |
| PD5 | Risk limits (defaults) | per game 3% of bankroll; per sport 25%; total open 50%; at most 25 open positions; daily realized loss 5% stops new entries for the UTC day | as listed |
| PD6 | Kill switch | **a** a `KILL` file in the data dir; **b** config value plus restart; **c** a Unix signal | a |
| PD7 | What the kill switch does | **a** block new entries; **b** also sell every open position | a |
| PD8 | Fee model in paper P&L | **a** International taker fee on every fill; **b** US model; **c** compute both | a, with US shown in `status` |
| PD9 | In-play score feed | **a** defer: watchers use prices only; **b** add the sports WebSocket now | a |
| PD10 | How watchers run | **a** one handler driven by `Tick` events (deterministic, same in backtest); **b** one asyncio task per position | a |
| PD11 | Backtest runs risk and watchers too | **a** yes (same flow); **b** paper only | a |
| PD12 | Reporting | **a** `status` command plus hourly log line; **b** also a JSON export for the explorer later | a |

### 6.1 Operator picks (2026-12-22)
| # | Pick |
|---|---|
| PD1 | **b**: own live connection, subscribed to traded tokens only; store on the USB drive in a separate folder (`/Volumes/poly/polymake-paper/`) |
| PD2 | **b**: `follow1-pnl1-all`, `follow1-pnl2-top20`, `follow2-pnl1-all`, each with its own paper portfolio and limits |
| PD3 | **b**: 1% of a $10,000 paper bankroll per entry, following equity |
| PD4 | **b**: hold to the result; take-profit and stop-loss available in config, off by default |
| PD5 | as listed (per game 3%, per sport 25%, total open 50%, 25 open positions, daily realized loss 5%), every limit configurable per portfolio |
| PD6 | **a**: a `KILL` file in the paper folder |
| PD7 | **b**: block new entries **and** sell every open position; retried each tick until sold |
| PD8 | **b**: Polymarket US taker fee, theta 0.0695 (no rebate; the 70% API rebate ends 2026-12-31), configurable; fills use International books, so paper P&L is "International prices, US costs" until the Phase 5 mapper |
| PD9 | **a**: defer the score feed; watchers use prices only. Noted for later: record live scores to study how prices react to score changes |
| PD10 | **a** for now: one `WatcherEngine` driven by `Tick` events. Operator: **b** (one task per position) is the ideal end state, revisit later |
| PD11 | **a**: the backtest runs the same risk gate and watchers |
| PD12 | **a**: `polymake-paper status` plus an hourly log line |

## 7. Hard-rule check
Paper only (the OMS refuses non-paper venues; `POLYMAKE_LIVE` is never read or set). No
credentials. Tests stay offline (recorded fixtures and the simulated venue). Components talk
through events; shared folds live in `events/`. Only `execution/` places orders. Strategy,
sizing and rules stay versioned plugins.
