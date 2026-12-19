# POLYMAKE

A Python system that follows "smart money" on Polymarket sports markets (soccer, NBA, NFL).
It enters positions before kickoff and manages them through the game.
Full design: `docs/architecture.md`. Read it before you touch a component.

## Hard rules (never break these)
1. **Paper mode is the default.** Live order placement only happens when the operator sets `POLYMAKE_LIVE=1` themselves. Agents never set it, export it, or write it into any file, script or CI config.
2. **No secrets.** Never read, print or edit `.env*`, `secrets/`, `*.pem`, `*.key`, or any private key or API credential. Code gets credentials from environment variables at runtime.
3. **Tests never touch the network.** Use recorded fixtures (`tests/fixtures/`) and the simulated venue. Mark anything that must hit a real API with `@pytest.mark.live`; those tests are excluded by default.
4. **Components talk only through the event bus.** No direct imports of one component's internals from another. Shared types live in `src/polymake/events/` and `src/polymake/contracts/`.
5. **Only `src/polymake/execution/` talks to an order-placing endpoint.**
6. **Smart-money logic stays pluggable.** Scoring, filtering and signal rules are implemented behind the `WalletScorer` / `SignalRule` interfaces and picked by versioned config. Never hard-code a definition into the pipeline.

## Commands
- Install: `uv sync`
- Tests (fast, offline): `uv run pytest`
- Lint and format: `uv run ruff check --fix . && uv run ruff format .`
- Types: `uv run pyright`
- All checks: `uv run ruff check . && uv run pyright && uv run pytest`

## Layout
```
src/polymake/
  events/        typed event models (pydantic), shared by everything
  contracts/     component interfaces (Protocols), incl. Venue, WalletScorer, SignalRule
  bus/           event bus (in-process asyncio first)
  discovery/     1. market universe and lifecycle (Gamma)
  wallets/       2. wallet intel and pluggable scorers (Data API)
  marketdata/    3. books and trades (CLOB WS)
  signals/       4. smart-flow signal engine
  strategy/      5. entry decisions and exit plans
  risk/          6. risk gate
  execution/     7. OMS plus venue adapters (paper / polymarket_us)
  watchers/      8. per-position watchers (pre-kickoff and in-play modes)
  store/         9. event store
  backtest/      10. replay (the simulated venue lives in execution/)
  api/           11. control and read API for the UI
tests/           mirrors src/; fixtures in tests/fixtures/
docs/plans/      planner output, one file per feature
docs/polymarket/ researcher notes on API behaviour (with source links and dates)
docs/adr/        architecture decision records
```

## Agent workflow
Feature work goes: **planner → (operator approves plan) → tester → implementer → reviewer → (operator approves) → commit**.
- Hand off through files, not chat. Plans go in `docs/plans/<feature>.md` and API facts go in `docs/polymarket/`.
- Each plan step must be small, testable, and touch one component.
- Parallel implementers each get their own git worktree, and only after `events/` and `contracts/` for that area are merged.
- If an API behaviour is uncertain, ask `polymarket-researcher` instead of guessing.

## Code style
Python 3.11+, asyncio, strict pyright, pydantic v2 models for events and config, `ruff` defaults. Prefer small pure functions; keep I/O at the edges so logic is unit-testable. Use `Decimal` for prices and sizes, not float. Use UTC-aware datetimes everywhere.

Docstrings are short (operator, 2026-12-19). A module docstring holds the purpose, the invariants the code can't show, and one plan link. A function gets a docstring only when its name and types don't say what it does. Plan text, acceptance criteria and decision-id lists go in `docs/plans/`, not in source.

Tests are lean and behaviour-level. Use a few tests per behaviour and parametrised tables. Don't write tests that check removed names, docstring or runbook wording, or pydantic field shapes.
