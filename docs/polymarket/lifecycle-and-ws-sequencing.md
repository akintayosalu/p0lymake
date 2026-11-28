# Market lifecycle signals (Q2) and WS sequencing / resync (Q9)

Checked 2026-11-27 via a summarising fetcher over official docs. Follow-up to `gamma-sports-markets.md` and `clob-market-websocket.md`.

## Q2: lifecycle signals

### Answer (verified from official docs)
Market Details status table:
- `active`: "Market is deployed and not archived."
- `closed`: "Market has resolved or been closed, so no further trading is possible."
- `acceptingOrders`: "Order book is open for new limit and market orders."
- `archived`: "Market is archived and read-only: no trading, no resolution updates."
- Trade-ready = `active` true, `closed` false, `acceptingOrders` true. A market can exist before its book opens (`acceptingOrders` false) and stays discoverable after it closes.
- `gameStartTime`: "Scheduled start time of the underlying game for a sports market." The docs do not say how postponements are reflected.
- `umaResolutionStatus` (string) and `umaResolutionStatuses` (JSON string, `"[]"` in live sample) exist in Gamma; also a `resolution_status` filter (`inactive|active|resolved`, v2 markets only). NO enum values are documented for any of them.
- UMA process (resolution docs): proposal, 2 h challenge, optional dispute (4 to 6 days total). Outcomes include "Too Early" and "Unknown/50-50": "Market resolves 50/50, so each token redeems for $0.50". After resolution trading stops, winners redeem at $1, losers $0.
- Clarifications: each has `clearBook` ("Open orders were cleared when the clarification was posted"). So the book can be cleared mid-life by a clarification, not only at kickoff.
- WS `market_resolved` event (needs `custom_feature_enabled`) gives `winning_asset_id` and `winning_outcome`. Whether it fires for a 50-50 is unknown.

Not documented in anything I read: cancelled/voided/postponed game handling, a "voided" status field, how 50-50 shows in `outcomePrices`, whether `gameStartTime` is edited in place on postponement, and whether a market can jump from listed straight to resolved/voided. The resolution doc itself refers readers to each market's own rules, `#market-review` Discord.

### Practical inference (unverified, design guidance only)
- Treat a market as terminal when `closed` is true or `archived` is true or `market_resolved` arrives. Treat `acceptingOrders` false with `closed` false as "suspended/not tradable", not terminal.
- A 50-50 would most likely appear as `outcomePrices` of roughly `["0.5","0.5"]` with `closed` true; unconfirmed. Do not infer "winner" from `outcomePrices` alone: check for exactly one price at 1 before declaring a winner, otherwise record as void-like.
- Since postponement behaviour is undocumented, re-poll `gameStartTime` each discovery cycle and emit a change event if it moves, rather than assume it is immutable. A shifted time may also come with a new market/event (unknown).
- How a cancelled game resolves is unknown; likely UMA Unknown/50-50 (inference from the bond table).

### Unknowns
- `umaResolutionStatus` value set; whether `resolution_status` applies to v1 markets.
- Postponement/cancellation representation; whether gameStartTime mutates.
- Whether `closedTime`/`resolvedBy`/`automaticallyResolved` are reliable resolution markers (exist in schema, no descriptions).
- Capture real samples: a closed sports market (`/markets/keyset?closed=true&tag_id=745&limit=1`) and look for a 50-50 example in historical data.

### Contract impact (Q2)
Docs give no separate "cancelled/voided" flag, so a new `LifecycleState` member is NOT forced by the evidence. Recommended anyway (low cost now): add `VOIDED` (or `CANCELLED`) so a 50-50 / cancelled game is not silently recorded as a normal `RESOLVED`; alternatively keep `RESOLVED` and add a `resolution_kind` payload field (`normal|fifty_fifty|unknown`) plus an optional `suspended` / `acceptingOrders` flag. Also give the lifecycle payload a `game_start_time_changed` capability (carry previous and new `gameStartTime`). This is a judgement call for the planner, not a documented requirement.

## Q9: WS sequencing and resync

### Answer (verified from official docs)
- No sequence number is documented on any market-channel message (`book`, `price_change`, `last_trade_price`, `tick_size_change`, `best_bid_ask`). Fields are only those listed in `clob-market-websocket.md`. (Contrast: the separate PolyBolt/live-data feed has `seq`; that is not the CLOB market channel.)
- `hash` exists on `book` and on each `price_change` entry, and on REST `GET /book`. Docs say only that comparing a `hash` with the previous one tells you whether the book changed. The hash algorithm is NOT documented, so it cannot be used to verify a locally rebuilt book.
- `timestamp` is a string of Unix epoch ms on `book`, `price_change` and REST `/book`.
- REST `GET https://clob.polymarket.com/book` returns `market, asset_id, timestamp, hash, bids, asks, min_order_size, tick_size, neg_risk, last_trade_price`. Docs state bids are listed in ascending price and asks in descending price, so the best level is the LAST array element. (The doc example WS `book` shows the same ordering: bids 0.08 then 0.09, asks 0.99 then 0.98.) Do not assume best-first. Plural `/books` also exists. Limits: `/book` 1,500 / 10s, `/books` 500 / 10s.
- Docs state no recommended resync procedure and no gap-detection guidance. The only documented mechanism: a `subscribe` operation always sends fresh `book` snapshots for the added IDs; a new connection with the opening frame also sends snapshots unless `initial_dump:false`.

### Inference for design (unverified)
- No gap detection is possible from sequence numbers. Practical options: (a) periodic re-snapshot, via unsubscribe then subscribe on the token (forces a `book`) or REST `/books` batch, and diff against the local book; (b) use `best_bid`/`best_ask` on each `price_change` as a cross-check of the local top of book (a mismatch signals a missed message); (c) treat any reconnect, PING timeout or parse error as a gap and rebuild from fresh snapshots; (d) use `hash` only as a change detector between a WS-built book and a REST `/book` fetch taken close in time (a mismatch is not conclusive because of timing).
- Prefer re-subscribe (WS snapshot, no REST quota) for routine resync and REST `/book` for an out-of-band check. Neither is documented as "recommended".

### Unknowns
- Hash algorithm; whether any hidden sequence exists in real frames (docs examples show none; no live frames captured).
- Whether `price_change` can be delivered out of order or be dropped under load.
- Whether `unsubscribe` + `subscribe` is the cheapest resync (documented behaviour supports it, not tested).

### Contract impact (Q9)
No sequence number exists to carry, so `BookDelta` does NOT need a `sequence` field. Recommended optional fields: `hash` (str | None) and `exchange_timestamp` (ms epoch, per-change from the enclosing message), plus `best_bid`/`best_ask` (Decimal | None) for top-of-book cross-checks, and a separate book-snapshot/`is_snapshot` marker plus a locally assigned monotonically increasing `local_seq` (per token, assigned by marketdata) so the recorder and replay have a total order and `resync` events can be marked. Gap detection therefore has to be built from snapshots and cross-checks (O10 stays relevant).

## Sources (checked 2026-11-27)
- https://docs.polymarket.com/market-data/market-details.md
- https://docs.polymarket.com/concepts/resolution.md
- https://docs.polymarket.com/concepts/markets-events.md
- https://docs.polymarket.com/market-data/prices-order-books.md
- https://docs.polymarket.com/api-spec/gamma-openapi.yaml
- https://docs.polymarket.com/market-data/websocket/market-channel
- https://docs.polymarket.com/api-reference/rate-limits.md
