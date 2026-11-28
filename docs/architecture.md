# POLYMAKE architecture

## Thesis
Some wallets on Polymarket consistently trade sports markets well. If we detect their flow before kickoff and position alongside them, we can exit at a profit either before the game or during it.

## Decisions (2026-11-27)
| # | Decision | Consequence |
|---|---|---|
| D1 | **Exit before kickoff *and* allow holding through the game.** | Watchers have two modes (pre-kickoff and in-play) and must handle the kickoff transition. In-play needs live score data and faster reactions. |
| D2 | **Smart money definition is undecided and will come from discovery work.** | Scoring and signal rules are plugins chosen by versioned config. Several definitions can run side by side in shadow mode. Raw trades are stored so history can be re-scored under any definition. |
| D3 | **Operator is in the US.** Polymarket International is close-only for US users, so no new positions are allowed there. | Data comes from International, where wallet activity is public on-chain. Execution goes through a `Venue` interface: `PaperVenue` (default) and later `PolymarketUSVenue` (a separate CFTC-regulated exchange with its own API and KYC). A **market mapper** links International markets to US markets. |
| D4 | **Paper first.** | Run shadow and paper mode for weeks before going live. Live is gated by `POLYMAKE_LIVE=1`, which only the operator sets. |

## Components
1. **Market Discovery** (`discovery/`). Polls Gamma for soccer, NBA and NFL markets and stores token IDs, kickoff time and liquidity. It owns each market's lifecycle: `discovered → watching → entry_window → in_play → resolved`. It also includes the International-to-US market mapper.
2. **Wallet Intel** (`wallets/`). A batch job that pulls historical trades and positions from the Data API and runs every configured `WalletScorer`. Each run outputs a versioned `SmartWalletSet` (definition id, version, wallets with scores).
3. **Market Data Feed** (`marketdata/`). Runs the CLOB market WebSocket for universe tokens, keeps live order books, and publishes trades. The in-play phase adds the sports WebSocket for scores.
4. **Signal Engine** (`signals/`). Joins observed trades with each active `SmartWalletSet`, runs the `SignalRule` plugins, and emits a `SmartFlowSignal` tagged with the definition id and version.
5. **Strategy** (`strategy/`). Turns signals into `OrderIntent`s (side, size, price limit) and gives each position an `ExitPlan`.
6. **Risk Gate** (`risk/`). Checks every intent against exposure limits (per market, per sport, total), a daily loss limit, a maximum number of open positions, and the kill switch. It can block or shrink an order but never create one.
7. **Execution / OMS** (`execution/`). Owns order lifecycle and reconciliation behind the `Venue` interface. It is the only code holding credentials.
8. **Position Watchers** (`watchers/`). One asyncio task per open position. In **pre-kickoff mode** it watches the book and smart flow against the exit plan. At **kickoff** it re-checks resting orders, since sports markets may treat open orders differently at game start (to be researched). In **in-play mode** it reacts to score events and price shocks, with tighter risk.
9. **Event Store** (`store/`). Records every event that enters or leaves the system. This is the source of truth for replay, research and test fixtures.
10. **Backtest / Paper** (`backtest/`). Replays the event store through components 4 to 8 against a simulated venue. The simulated venue itself lives in `execution/` (e.g. `execution/venues/simulated.py`) with the other venues, so outside `execution/` the only mention of `place_order` is its declaration in `contracts/venue.py` (operator decision, 2026-11-28).
11. **Control & Read API** (`api/`). Exposes state and commands for any UI.

## Concurrency
asyncio for all I/O. Wallet scoring runs in its own process, because it is CPU-heavy batch work, and execution runs in its own process to keep credentials isolated. Components exchange typed events over a bus, in-process queues first and Redis or NATS once split into processes. Live trading, paper trading and backtest all run the same event flow.

## Data sources
| Need | Source |
|---|---|
| Markets, kickoff times | Gamma `https://gamma-api.polymarket.com` |
| Wallet history | Data API `https://data-api.polymarket.com` |
| Books and trades | CLOB `https://clob.polymarket.com`, `wss://ws-subscriptions-clob.polymarket.com/ws/market` |
| Live scores | `wss://sports-api.polymarket.com/ws` |
| Execution (later) | Polymarket US API (docs.polymarket.us). Needs research. |

## Build phases
1. Discovery, market data and event store (record only).
2. Wallet Intel with the pluggable scorer framework, plus discovery notebooks.
3. Signal Engine and backtest. Does the edge survive the delay between their trade and ours?
4. Strategy, risk, watchers and paper venue.
5. Polymarket US venue with small live size.
6. UI.

## Open research items (for `polymarket-researcher`)
- How sports markets treat resting orders at kickoff.
- Polymarket US API: auth, endpoints, sports coverage, market IDs, how to map them to International markets.
- Which Data API endpoints give per-wallet trade history, and their pagination and rate limits.
- Sports WebSocket message format.
