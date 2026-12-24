# How late we see a smart wallet's trade

The shadow signal watcher polls the public Data API for the smart wallets' trades; the delay is when it saw an order minus the order's latest fill.

![How late we see a smart wallet's trade](signal_delay.png)

## Delay from the trade to seeing it (seconds)

Window 2026-12-22 02:22 to 2026-12-23 04:22 UTC, 2 stretches of activity (a new one after 10 min without events, taken as a watcher restart; the store records no start events). The steady state drops orders traded before their stretch began: the 15-minute startup look-back and the catch-up after an outage.

| sample | orders | p50 | p90 | p99 | max |
|---|---:|---:|---:|---:|---:|
| all orders | 29,695 | 157 | 309 | 10538 | 11749 |
| steady state (backlog excluded) | 27,274 | 143 | 283 | 315 | 943 |
