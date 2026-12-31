# POLYMAKE

A prediction-market signal research platform for Polymarket sports (NBA, NFL, soccer). It
records order books and trades, scores wallets, turns their trades into signals, and evaluates
those signals with backtests over recorded books and with live paper trading. Paper mode is the
default; nothing places a real order.

**Live site:** [polymake.akintayosalu.com](https://polymake.akintayosalu.com) (the ranked wallets,
the markets they trade, and the paper portfolios, updated as the simulation runs)

**Results:** [`docs/results.md`](docs/results.md) · **Architecture:**
[`docs/architecture.md`](docs/architecture.md) · **Storage write-up:**
[`docs/book-storage-results.md`](docs/book-storage-results.md)

## Key findings

The first signal family tested is "copy the pre-kickoff buys of wallets that rank well on
profit". The platform's verdict ([full report](docs/results.md)):

- **Copying does not pay after costs.** Selling before kickoff loses about **8.5% per position
  after US fees** at every signal delay from 0 to 300 s; holding to the result is negative but
  not significant.
- **Speed is not the problem.** We see a smart wallet's trade a median **143 s** after it
  happens, and an oracle with zero delay does no better.
- **Skill does not persist.** Wallets profitable in three periods in a row: **19, against 19.5
  expected by chance.**
- **Consensus and prices:** wallets agreeing on a side do not beat its price, and pre-kickoff
  prices are calibrated across 988 games.
- **Live paper trading agrees.** Over 5.5 days and 258 closed positions, one of three portfolios
  made money and none is distinguishable from zero. On trades taken by both, paper and backtest
  returns differ by **at most 0.1 points**.

![Cumulative realized P&L of the three paper portfolios over 5.5 days](docs/figures/paper_run.png)

## Architecture

Live paper trading and backtests run the same event flow. Components talk only through typed
events on a bus, and every event is written to an append-only store that backtests replay.

```mermaid
flowchart TB
    subgraph Sources["Public data"]
        direction LR
        G[Gamma API] ~~~ WS[CLOB WebSocket] ~~~ DA[Data API]
    end
    G --> D[Discovery]
    WS --> M[Market data]
    DA --> W[Wallet intel<br/>pluggable scorers]
    D --> S[Signal engine<br/>pluggable rules]
    M --> S
    W -->|smart sets| S
    S -->|signals| ST[Strategy]
    ST -->|order intents| R[Risk gate]
    R -->|approved or resized| O[Order manager]
    O -->|fills| PW[Position watchers]
    M -.->|books| O
    PW --> E[(Event store<br/>every event)]
    E -->|replay| B[Backtest]
```

| Component | What it does |
|---|---|
| Discovery | Finds NBA, NFL and soccer markets and tracks each one from listing to resolution |
| Market data | Keeps live order books from the CLOB WebSocket and stores a compact band near the price |
| Wallet intel | Pulls wallet positions and trades; versioned scorers pick each "smart set" |
| Signal engine | Joins trades with smart sets and runs versioned signal rules |
| Strategy, risk gate | Sizes entries, sets exit plans; limits per market, sport, total, open positions and daily loss |
| Order manager | Fills against recorded or live books with the exchange fee model; the only code that could place orders |
| Position watchers | Exit before kickoff, hold to the result, or take profit / stop loss |
| Event store | SQLite, append-only, opened read-only for replays; compact band books |

### How components communicate

Components never call each other. They exchange typed, immutable events (pydantic models with
an id, a UTC timestamp and the id of the event that caused them), in two layers:

- **The in-process bus carries the live feeds.** The order-book WebSocket and market discovery
  run as separate asyncio tasks and publish to `InProcessBus`. Each subscriber gets its own bounded
  queue and pulls from it at its own pace; the bus never runs subscriber code. When a queue is
  full the publisher waits (or, if the subscriber opted in, the oldest event is dropped and
  counted), and a stalled publish logs a warning instead of failing silently. One publish lock
  gives every subscriber the same order.
- **A single dispatcher drives the trading components.** Bus events, smart-wallet orders from
  the wallet poller and clock ticks join one queue. Each event goes to every component that
  declares it `accepts` that type, and whatever events they return are queued and dispatched in
  turn: a trade becomes a signal, an order intent, a risk decision and a fill, all in causal
  order. A component may never emit an event timestamped before its cause. Each event and
  everything it caused is written to the store in one batch.

The backtest drives the same components with the same rules over recorded events on a
simulated clock, and a restart replays the store to rebuild positions, so paper trading,
backtests and recovery all run the same component code.

## Design choices

- **One event flow for paper and backtest**, so a backtest exercises the same strategy, risk
  gate, order manager and watchers as paper trading; only the clock and the book source differ.
- **Pluggable research.** Wallet scorers and signal rules sit behind interfaces and are chosen
  by versioned config, so several definitions run side by side and history can be re-scored.
- **Compact book storage.** Only price levels within 5¢ of the touch are kept, and a two-team
  market stores one book, since the other is its mirror. About **50× less disk per update**,
  with every stored book checked exact against the exchange about a million times
  ([write-up](docs/book-storage-results.md), [ADR](docs/adr/0002-compact-book-storage.md)).
- **Safety.** Paper is the default, and no live venue is wired in yet. The risk gate can only
  block or shrink orders, never create them, and a kill file stops new entries and closes
  positions.
- **Honest evaluation.** Fees use the exchange's formula; intervals are clustered by market or
  game; each result states how its wallets were selected.

## Hosting

The recorder, the paper run, the daily wallet scoring and the site all run on one AWS Lightsail
server ([runbook](docs/runbook-server.md)).

- **Services:** each part is its own `systemd` service with a memory limit, and restarts if it
  crashes. When memory runs short, the site stops before the paper run does.
- **Public site:** Caddy serves it over HTTPS with rate limits. It is read-only.
- **Deploys:** the server checks GitHub every 2 minutes and installs a new `main` only after its
  CI checks pass. If the new version isn't healthy, it goes back to the previous one. GitHub
  holds no key to the server.

## Running it

Python 3.11+ and [uv](https://docs.astral.sh/uv/). Configs in `config/` hold no credentials;
the public APIs used need none. Copy a config to an untracked `*-local.toml` to set local paths.

```sh
uv sync

# Record order books and trades
uv run polymake --config config/phase1-local.toml

# Fetch wallets and score them into smart sets
uv run polymake-wallets fetch --config config/wallets-local.toml
uv run polymake-wallets score --config config/wallets-local.toml

# Backtest the followings over the recording
uv run polymake-backtest --config config/backtest-local.toml

# Paper trade live, and check on it
uv run polymake-paper run --config config/paper-local.toml
uv run polymake-paper status --config config/paper-local.toml

# Browse wallets, markets and the paper portfolios in a local web UI
uv run polymake-explorer --config config/wallets-local.toml --paper-config config/paper-local.toml
```

Runbooks: [recording](docs/runbook-phase1.md), [wallets](docs/runbook-wallets.md),
[signals](docs/runbook-signals.md), [backtest](docs/runbook-backtest.md),
[paper](docs/runbook-paper.md). The report's figures are rebuilt by [`research/`](research/README.md).

## Development

```sh
uv run ruff check . && uv run pyright && uv run pytest
```

About 25k lines of strictly typed Python (pyright strict, pydantic v2, asyncio) and 7,000
offline tests; tests never touch the network and use recorded fixtures. Feature work follows a
plan, test, implement, review loop with AI coding agents, with each step a reviewed pull
request ([`CLAUDE.md`](CLAUDE.md), [`docs/plans/`](docs/plans/)).

### How the agents work

Each agent has one job and limited tools ([`.claude/agents/`](.claude/agents/)). They hand off
through files in the repo, not chat, and the operator approves at two gates.

```mermaid
flowchart LR
    RS["(research) Researcher agent"] --> P["(plan) Planner agent"]
    P -->|operator approves| T["(write tests) Tester agent"]
    T --> I["(implement) Implementer agent"]
    I --> R["(review) Reviewer agent"]
    R -->|findings| I
    R -->|operator approves| M[Merge]
```

- **Researcher:** looks up how the Polymarket APIs and market rules actually work and writes
  the facts, with sources, to `docs/polymarket/`. It writes notes, never code.
- **Planner:** turns a feature into small steps, each touching one component, with tests to
  pass and options for the operator to choose between. It writes the plan, never code.
- **Tester:** writes the tests for each step before any code exists. It only touches `tests/`.
- **Implementer:** writes the code until the tests pass, in its own copy of the repo so several
  can work at once.
- **Reviewer:** reads the finished change and reports bugs, broken rules and trading risks. It
  can read but not edit, so it can't fix its own findings away.

Why the loop holds up:

- **Tests come before code.** The tester writes tests from the plan's acceptance criteria, so
  the implementer works toward a fixed target; it may not weaken, delete or skip a test, and
  the reviewer checks that it didn't.
- **The reviewer is independent and read-only.** It checks the diff against the plan, the hard
  rules and trading failure modes. It caught, for example, a race where a position could settle
  while its exit order was still in flight, and a research script that dated bets by payout
  time instead of entry time.
- **Hooks enforce the rules for every agent.** Each edit is formatted, linted and type-checked
  at once; an agent cannot finish while tests fail; and a guard blocks secrets and live-trading
  switches ([`.claude/hooks/`](.claude/hooks/)).
- **Small, isolated steps.** Each step touches one component, and parallel implementers each
  get their own git worktree, so work merges cleanly. The project took about 150 pull requests.
- **The human decides.** The operator picks between options in each plan and approves each pull
  request; agents never merge.

## Layout

```
src/polymake/   discovery, marketdata, wallets, signals, strategy, risk, execution,
                watchers, store, backtest, explorer, events (shared types), contracts
tests/          mirrors src/, with recorded fixtures
research/       scripts that rebuild the report's figures
docs/           results, architecture, plans, ADRs, runbooks, Polymarket API notes
config/         example configs (no credentials)
```

## License

[MIT](LICENSE)
