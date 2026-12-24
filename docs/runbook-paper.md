# Runbook: live paper trading

`polymake-paper run` trades on paper, live. It places **no real orders**: fills are simulated
against the live order book at that moment. It polls the followed smart wallets (as the shadow
does), turns their trades into signals, sizes an entry (`fixed@2`: 1% of each portfolio's
bankroll), checks it against the risk limits, fills it on paper and holds the position to the
game's result (or a take-profit or stop-loss, off by default). Every step is an event in its own
store. Plan: `docs/plans/phase4-paper.md` (P1).

It runs its own Gamma discovery and its own market WebSocket, so **the recorder is not
required**. The WebSocket subscribes only to the markets it trades (the first time an order or a
watcher asks for a price, and at startup for positions that are still open).

## Prerequisites

- The Mac plugged in, and the command run under `caffeinate -dims` (the USB drive unmounted
  twice in Phase 3 during idle sleep on battery).
- The USB folder **created by you**: `mkdir -p /Volumes/poly/polymake-paper`. The command never
  creates it: a missing folder means the drive is not mounted, and it refuses to start (exit 2).
- Fresh smart sets: `polymake-wallets fetch` and `score` daily (runbook-wallets section 2). The
  wallets store is opened read-only. A followed set with nothing stored stays silent, with a
  warning at each refresh.
- A local config: `cp config/paper.toml config/paper-local.toml`, then set `wallets_config` to
  your `config/wallets-local.toml`. Your wallets config must list every scorer the followings
  use (`sports_pnl` versions `"1"` and `"2"`). Leave `store_path` on the USB folder. A
  `store_path` that is the wallets store or any `events.sqlite` is refused (exit 2).

## Start and stop

```
caffeinate -dims uv run polymake-paper run --config config/paper-local.toml 2>> ~/polymake-paper.log
```
- The log goes to the internal disk, not the USB drive, so the traceback of a lost-drive
  failure survives it.
- One run per store: a lock file `paper.sqlite.lock` sits beside the store. A second run
  refuses to start (exit 2) and names the pid holding it.
- Ctrl-C (or SIGTERM) stops it cleanly: no new polls, the queued events are processed, then a
  `final:` status line, and the store is closed. A second Ctrl-C forces the exit (130): it stops
  at once without processing the queue or writing the last buffered book data (anything not
  stored is re-polled or re-sent after a restart).
- `-v` turns on debug logging.
- Exit codes: 0 clean stop, 1 a fault (see below), 2 a config error or a refused start.

## Status

```
uv run polymake-paper status --config config/paper-local.toml
```
Safe while `run` is running: it opens the store read-only, never creates or locks it and sends
no request. Prints each portfolio's equity, realized and unrealized P&L, exposure against the
limits, open positions with their exit plans, realized P&L by day, the risk funnel and exit
fills by reason.
```
kill switch: off

== follow1-pnl1-all
bankroll 10,000.00  equity 10,000.00  realized 0.00  unrealized 3.04 (if sold now -0.96)  fees 3.94
exposure 97.67 / 5,000.00  open 1 / 25
  nba: 97.67 / 2,500.00
  position                             sport       shares      cost bid                unreal  if sold  opened            exit
  Lakers vs. Timberwolves · Lakers     nba         232.55     97.67 0.450 · 12s ago      3.04    -0.96  2026-12-22 23:12Z hold

risk: approved=1
exit fills: -
watchers: -
```
- `position`: the market's question and the outcome held, shortened to fit (the outcome is
  kept). A token id appears only for a market with no stored discovery event.
- `bid`: the mark, the best bid of the newest book `run` stored for that token (or 1 minus the
  best ask of the other outcome's book), read with the backtest's rules (a disconnect, resync
  or stop since the last snapshot voids the book), and how old that book's newest event is.
  `no bid` means a fresh book with no bids.
- A book counts only if its newest event is under 15 min old: a stale own book falls back to
  a fresh book of the other outcome. Without one the mark is `-`, the position is valued at
  cost, and a note says why:
  ```
  note: no fresh book (newer than 15m) for 1 of 1 open positions, valued at cost; newest book event: 40m ago. Is `polymake-paper run` running?
  note: no usable book for 1 of 1 open positions, valued at cost: the feed disconnected, resynced or stopped since the last snapshot.
  ```
  The first means `run` is stopped or its feed is down (a very quiet market can also go 15 min
  without a book event while `run` is fine). The second means book events are recent but a
  feed break since the last snapshot voided the book (for example `run` just stopped).

"If sold now" is the unrealized P&L less the Polymarket US taker fee to sell at the best bid:
what closing the position now would leave. Without a mark it equals the unrealized P&L.

## The kill switch

```
touch /Volumes/poly/polymake-paper/KILL      # on
rm /Volumes/poly/polymake-paper/KILL         # off
```
While the file exists, every new entry is blocked **and every open position is sold** into the
bids (retried each tick until it sells; a position whose book is gone, e.g. at the kickoff clear,
waits for the next book). It is read on every decision, so no restart is needed.

## Restart behaviour

The store holds every event (wallet orders, smart sets, market events, signals, intents, risk
decisions, fills, settlements, and for the traded markets their band books, feed statuses and
trades, so their books can be replayed with the gap rules; ticks are not stored). At
startup the command replays it in write order: portfolios, watchers, risk usage and rule state
come back as they were, and no stored decision is re-made and no stored order re-placed. The
first poll of each wallet looks back 15 min; orders already stored are skipped. Orders placed
while it was down for longer than that are missed.

It stops with exit 1 (restart it: it resumes from the store) when:
- handling an event raises (the event and its outputs are not stored);
- a store write fails (for example the drive went away);
- market data stops on a fatal error, or discovery stops.

## Book retention

`book_retention = "P7D"` in the config deletes band books older than 7 days, at startup and then
every hour, in small steps while `run` keeps writing. Unset, the default, keeps them forever (the
always-on server sets `"P7D"`, plan B7). The value must be at least a day. Write it as a
string: a bare number means seconds. Positions, orders, fills and the other events are never
deleted, and restore doesn't read books, so a restart restores the same portfolios. `status` and
the explorer mark from the last 2 h of books only. The file does not shrink: freed space is
reused. Each pass logs `retention: deleted N book events before <cutoff>`, and a failed one is
logged and retried an hour later.

## The hourly line

One line per portfolio, then one summary line (and a `final:` set at shutdown):
```
hour: follow1-pnl1-all equity=10,012.40 realized_today=12.40 unrealized=-3.10 if_sold_now=-9.85 open=4/25 exposure=402.00/5,006.20 anomalies=0
hour: kill=off dispatched=1830 orders=41 lag_n=40 lag_p50=158.0s lag_p90=245.0s subscribed_markets=6 first_book_wait_p50=0.9s (n=6) poll_failed=0 no_quote=12 quote_stale=0 risk: approved=5,blocked=1,per_market=1 rejected: no_liquidity=1 exits: -
```
- `equity`: bankroll plus realized P&L (open positions at cost). `unrealized`: open positions
  at the live best bid, less their cost and entry fees. `if_sold_now`: `unrealized` less the
  US taker fee to sell at that bid.
- `orders` and `lag_*`: smart orders seen since start, and the join lag (`seen_at` minus the
  trade's time) over this hour's orders, p50 and p90 (a wallet's first poll is backlog and left
  out). Compare with the shadow's ~158 s median.
- `open` and `exposure`: against `max_open` and the total limit (50% of equity by default).
- `anomalies`: events the portfolio could not reconcile. Anything but 0: look at `status`.
- `first_book_wait_p50`: the median wait for a newly subscribed market's first book (the plan
  expects about 1 s; at most 10 s, then the order is rejected `no_book`).
- `poll_failed`: wallet polls lost to Data API errors since start; climbing for hours means the
  Data API is refusing us.
- `no_quote` / `quote_stale`: watcher checks that found no usable book, since start. Many
  around kickoff are normal (the book is cleared); climbing all day means the feed is down.
- `risk`: decisions by verdict and reason. `kill_switch` means the KILL file is there.
- `rejected`: paper orders the venue rejected, by reason (`no_book`, `no_liquidity`), since
  start.

## Known limits

- **Paper fills don't deplete books**: an order takes the levels it needs, but the next order
  sees the same book until the feed moves it. Small sizes keep this honest.
- **International books with US fees** (PD8): prices come from the International CLOB, costs from
  the Polymarket US taker fee (theta 0.0695). Paper P&L is "International prices, US costs" until
  the Phase 5 mapper.
- **No re-entry after a take-profit**: a portfolio holds a token for the whole run (freed only by
  a rejection or a blocked decision).
- Taker only: no resting or maker orders. `orderMinSize` and tick sizes are not enforced
  (Phase 5).
- Settlement waits for discovery to see the result (about 2 h after the final whistle in one
  sample; Gamma is polled hourly).
- A quiet book still quotes while its WebSocket connection is open. Once a connection drops,
  quotes need a market-data event within the last 5 min, else `no_book` (entries are rejected,
  watcher exits retry each tick) until it reconnects.
