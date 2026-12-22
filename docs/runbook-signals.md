# Runbook: live shadow signals

`polymake-signals shadow` follows the smart wallets live. It places **no orders**. Every ~15 s it
asks the Data API for each followed wallet's new trades. It runs the `follow@1` / `follow@2`
rules on them and stores what it saw and what it would have signalled. It measures the real
delay between a smart trade and the moment we see it. Plan: `docs/plans/phase3-signals.md` (L2).

## Setup (once)

```
cp config/signals.toml config/signals-local.toml
```
In `config/signals-local.toml`, set `wallets_config` (your `config/wallets-local.toml`),
`recording_store_path` (the recorder's live `events.sqlite`) and `store_path` (for example
`~/polymake-data/signals.sqlite`). A `store_path` that is the wallets store, the recording store or
any `events.sqlite` is refused (exit 2).

**Your local wallets config must list every scorer the followings use, including
`sports_pnl` version `"2"`** (the two `pnl2-top20` followings). `config/wallets.toml` lists it;
if your `config/wallets-local.toml` predates that, add the `[[scorers]]` block and run
`polymake-wallets score` once.

The `[[followings]]` are the backtest's 8 (`config/backtest.toml`), with the same names and
fields (`name`, `rule`, `set`, `max_rank`), so live and backtest results line up by name.

## Run it beside the recorder

```
caffeinate -ims uv run polymake-signals shadow --config config/signals-local.toml 2>> ~/polymake-data/signals.log
```
- It opens the wallets and recording stores read-only, so the recorder and the wallets job can
  keep running. Only one shadow can run per `store_path` (a `.lock` file beside it).
- Every 10 min it re-reads new market events and newly stored smart sets.
- **Fresh sets need `polymake-wallets fetch` and `score` daily** (runbook-wallets section 2).
  Without a stored set, a following stays silent and a warning is logged at each refresh.
- Ctrl-C (or SIGTERM) stops it after the current cycle; a second Ctrl-C forces the exit.
- `-v` logs one DEBUG line per cycle.
- On restart, it first feeds the orders already in `store_path` back through the rules (no
  output), so rule state (`repeat`, `two_sided`) carries over. The first poll of each wallet
  looks back `start_lookback` (default 15 min); orders already stored are skipped, not stored or
  evaluated again.

## The hourly line

```
hour: orders=42 lag_n=40 lag_p50=161s lag_p90=245s signals: follow1-pnl1-all=3 ... poll: failed=0 bad_rows=0 truncated=0 wallets=171
```
- `orders`: smart orders seen this hour (fills grouped by transaction).
- `lag_p50` / `lag_p90`: median and 90th percentile of `seen_at − at` (trade time to the time
  we saw it), over `lag_n` orders. A wallet's polls up to its first successful one are backlog
  and are left out. Compare
  them with the backtest delays (60 / 170 / 300 s).
- `signals`: signals per following this hour.
- `poll`: wallet polls lost to Data API errors, rows skipped as unparsable, and polls that hit
  the page cap. Non-zero `failed` for hours on end means the Data API is refusing us.
- A `final:` line with the same fields covers the last partial hour at shutdown.

## Where signals are stored

In `store_path` (its own SQLite event store): every `wallet.trade_seen` and `signal.smart_flow`
event. Read it with `SqliteEventStore.open_read_only(...).replay(types=[...])`.
