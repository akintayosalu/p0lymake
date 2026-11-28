# Sports markets: resting orders at kickoff

Checked 2026-11-27.

## Answer
Verified (official docs, via docs.polymarket.com/llms-full.txt, "Sports Markets" section, quoted by the fetcher):
- "outstanding limit orders are automatically cancelled once the game begins", "clearing the order book at the official start time".
- Start times can move: "if a game starts earlier than scheduled, orders may not be cleared in time."
- Order lifecycle page: a sports/game delay is "enabled on configured sports markets around live game conditions". A marketable order waits for the market's delay window before matching; "During either delay, the order is pending and cannot be canceled." Status `delayed`; if the delay ends without a match the order rests with status `unmatched`. If market, balance, allowance or risk checks fail at delay end, the order is rejected.
- Gamma market objects include `clearBookOnStart: true` (seen on an NBA futures market). Docs read do not explain it, so its link to the cancel behaviour is an inference.
- CLOB heartbeat endpoint (auth required, not called): "The first accepted send enables timeout cancellation for all open orders owned by that API key."

Implications for POLYMAKE (design inference): the book is wiped at game start, so any resting entry or exit order is gone at kickoff. Watchers must re-check after the start time and must not assume orders survive. Pre-kickoff exits need to complete before `gameStartTime`. Because starts can be early, use a safety margin and watch the sports WebSocket `live` flag.

Unverified (third-party, via search summary, not confirmed against official docs): per-market matching delay values, e.g. 1 s on Premier League and none on NBA as of 2026-10-27. The delay is per market and can change; read it per market at runtime if exposed (field name unknown).

## Example payloads
`clearBookOnStart` as seen in a live Gamma market object: `"clearBookOnStart": true`. No sample of `delayed` order status was captured.

## Unknowns
- Whether `clearBookOnStart` is true for all game markets, and how it differs for futures.
- Where the delay seconds are exposed (Gamma field, CLOB market info?).
- Whether a market-WS event signals the clear (likely `book` snapshots or `price_change` removals; untested).
- Whether clearing applies on Polymarket US (separate exchange; research under docs.polymarket.us).
- Exact latency between actual start and the clear.

## Sources (checked 2026-11-27)
- https://docs.polymarket.com/llms-full.txt (Sports Markets, Order Lifecycle sections)
- https://docs.polymarket.com/concepts/order-lifecycle.md
- https://docs.polymarket.com/_llms/en/api-reference/predictions.txt
- Unverified lead: search result summary citing a third-party guide (startpolymarket.com/strategies/in-play-trading/), not opened.
