# Phase 4 research: kickoff, sports WS, resolution timing, fees, tick/min size

Checked 2026-12-22. Tags: [V-doc] official docs (URL in Sources); [V-live] public unauthenticated GET 2026-12-22 via a summarising fetch tool (values transcribed, not raw bytes); [I] inferred; [U] unknown. Builds on `sports-kickoff-resting-orders.md`, `clob-market-websocket.md`, `lifecycle-and-ws-sequencing.md`, `phase3-signals-backtest.md` (not repeated). No Bash/WS client was available, so no live WebSocket connection was made.

## Answers

### Q1 Kickoff transition
- [V-doc] "Outstanding limit orders are automatically cancelled once the game begins, clearing the order book at the official start time." Early starts: "orders may not be cleared in time." (markets-events.md).
- [V-live] `clearBookOnStart: true` on all 3 sampled live moneylines (CFB, NBA, NHL), so it is the per-market switch for the above [I; the docs never name the field]. Same markets expose `secondsDelay` (1 for CFB and NHL, 0 for NBA) [V-live]: the per-market matching delay for marketable orders, which answers the open "where is the delay exposed" item in `sports-kickoff-resting-orders.md` [I that it is that delay; field is not in the docs I read].
- Trading continues in-play: [I] (prices-history shows live prices, `phase3-signals-backtest.md`; Gamma keeps `acceptingOrders: true`; the docs' delay language is "around live game conditions"). No doc says "trading continues", no pause is documented [U formally].
- WS at the moment of the clear: [V-doc] market-channel page "doesn't document any message that clears a book at game start". No status or pause message exists. A `book` snapshot "replaces the book" on subscribe, but nothing says one is pushed at kickoff. [U] whether the clear shows up as `book`, `price_change` removals, or nothing. Needs a recording across a kickoff (our recorder data may already hold one: check `book` frames around `gameStartTime`).
- Tick size or fee in-play: [V-doc] neither doc page mentions any in-play change. `tick_size_change` exists (`old_tick_size`, `new_tick_size`, no `custom_feature_enabled` needed) but the trigger is undocumented [U]; [I] it fires when price nears the extremes (tick gets finer), not at kickoff.
- Watcher meaning: assume every resting paper order is dead at `gameStartTime` (cancel it in the paper venue at that moment, or earlier if the sports WS shows `live: true`). Subscribe `tick_size_change` and re-round on it. Re-snapshot the book after kickoff rather than trusting the pre-kickoff local book. Pre-kickoff exits must finish before kickoff. Model `secondsDelay` as a latency on marketable in-play paper orders (they stay cancel-proof while delayed).

### Q2 Sports live-score WS `wss://sports-api.polymarket.com/ws`
- Documented. [V-doc] AsyncAPI https://docs.polymarket.com/asyncapi-sports.json: no auth, no subscribe frame, all active games stream on connect. Server sends text `ping` every 5 s; client must reply text `pong` within 10 s or is dropped. No envelope: each frame is one JSON game object. Rate or connection limits: not documented [U].
- Spec fields [V-doc asyncapi, only `slug` required]: `slug` (e.g. `mci-liv-2025-02-03`), `live`, `ended`, `score` ("2-1" single string), `period`, `elapsed` ("MM:SS" or ""), `last_update`, `finished_timestamp` (ended only), `turn` (NFL).
- Docs prose page https://docs.polymarket.com/market-data/websocket/sports.md [V-doc] shows different names: `gameId` (number), `leagueAbbreviation`, `homeTeam`, `awayTeam`, `status`, `live`, `ended`, `score`, `period`, `elapsed`; SDK types add `sportradarGameId`, `slug`, `finishedAt`, `turn`. The two sources disagree (AsyncAPI has no `status`/`gameId`; prose has no `last_update`/`finished_timestamp`). Parse tolerantly; record raw frames. [U] which is current.
- `status` values (case-sensitive, per sport) [V-doc prose]: team sports `Scheduled, InProgress, Final, Suspended, Postponed, Delayed, Canceled, Forfeit, NotNecessary`, finals `F/OT`, `F/SO`; soccer `Scheduled, InProgress, Break, Suspended, PenaltyShootout, Final, Awarded, Postponed, Canceled`; esports `not_started, running, finished, postponed, canceled`; tennis `scheduled, inprogress, suspended, finished, postponed, cancelled`. Periods [V-doc asyncapi]: soccer `1H 2H HT FT PEN`; NFL/NBA `Q1-Q4 HT OT FT`; others `CAN POST INT AB`.
- Mapping to markets: Gamma event `gameId` (int, shared by main and companion events; `gamma-sports-markets.md`) matches prose `gameId` [I]. `slug` matches the Gamma event slug (`{league}-{team}-{team}-{date}`) [I; the asyncapi example slug has no league prefix, so exact-match is [U]]. Prefer `gameId`, fall back to slug.
- Caveat [V-doc]: page says data is informational, may be delayed or wrong; do not use as the sole trigger. Use `live`/`ended`/`status` as hints and `gameStartTime`/book state as the primary clock.
- [U] Update latency vs real play, whether `live` flips before or after the book clear, whether messages repeat per update or only on change. Verify with a 5-minute read-only connect during a live game (pong every ping, log raw frames).

### Q3 Resolution timing
- [V-doc] UMA path: proposal, 2 h challenge, disputes 4-6 days (resolution.md). The docs say nothing about sports auto-resolution, timing, or when `market_resolved` is sent.
- [V-live] 5 most recently closed moneylines (4 esports table-tennis, 1 CBB): `closed: true`, `acceptingOrders: false`, `automaticallyResolved: true`, `resolvedBy` the same single address `0x0A0a...4a87` on all 5, `outcomePrices` exactly `["1","0"]` or `["0","1"]`. `umaResolutionStatus` is not a field on these markets; only `umaResolutionStatuses` (`"[]"`) exists, so do not key on `umaResolutionStatus`. `closedTime` has microseconds (e.g. `2026-12-23 01:23:46.052283+00`) and equals `updatedAt` to ~25 ms.
- CBB sample: `gameStartTime` 21:00Z, `closedTime` 01:23Z, i.e. 4.4 h after start; a CBB game ends ~2.0-2.5 h after tip, so settlement lag ~2 h [I from one sample]. Esports samples closed 2.4-2.6 h after start, end times unknown, so lag [U]. No `finished_timestamp` comparison was done [U].
- `market_resolved` WS: shape [V-doc] `{event_type, id, market, assets_ids, winning_asset_id, winning_outcome, timestamp}` (needs `custom_feature_enabled`). Whether it fires for sports auto-resolution, how soon, and for 50-50 is [U] (our recorder drops it by MD5; enable counting or recording it to settle this).
- Watcher meaning: trigger a paper settle when the first of (WS `market_resolved`, Gamma `closed` true with exactly one `outcomePrices` entry at 1). Poll Gamma `/markets?id=` or by slug every 60 s for open positions after `ended: true`; expect ~1-3 h. Do not settle on `ended` alone; mark-to-market in between (book may be empty or pinned near 0/1). If prices are not `{0,1}` treat as void (50-50) and use the price as payout.

### Q4 Taker fees
- [V-doc] fees.md: `fee = C x feeRate x p x (1-p)`, sports `feeRate` 0.05, takers only, makers 0, rounded to 5 dp, min 0.00001 USDC, "calculated in USDC", applied at match time. Matches the Phase 3 formula; `exponent: 1` in Gamma `feeSchedule` is that single `p(1-p)` term [I].
- [V-live] `feeSchedule {"exponent":1,"rate":0.05,"takerOnly":true,"rebateRate":0.15}`, `feeType: "sports_fees_v3"` on CFB, NBA, NHL moneylines (2026-12-22).
- Buys vs sells, in-play: the docs do not distinguish buys from sells, do not carve out in-play, and say nothing about whether a sell fee is charged in USDC or shares [V-doc by absence; U]. [I] apply the same formula to every taker fill regardless of side or phase, deducted in USDC. `rebateRate 0.15` is the maker-rebate share of fees [I]; ignore for paper takers.
- Per-share fee: at p 0.5 -> 0.0125; 0.1 or 0.9 -> 0.0045. Recompute at each fill price (sell at p uses the same p(1-p)).

### Q5 Min size and tick
- [V-live] `orderMinSize` 5 (shares) on all 3 sampled moneylines; `orderPriceMinTickSize` 0.001 (CFB) and 0.01 (NBA, NHL). So tick varies per market; read it per market from Gamma and update from WS `tick_size_change`. Size has 2 decimals, price decimals follow tick [V-doc place-orders.md via `phase3-signals-backtest.md`].
- Paper rule [I]: reject size < `orderMinSize`; round price to the tick (buy down, sell up for passive orders; walk the book for takers); reject when the exit leg of a position is below min size (a residual < 5 shares can only be held to settlement, or sold with the book if the venue allows it [U for the real venue; the min applies to orders, not holdings]).
- Gamma market `minimum_order_size` appears as `orderMinSize`; the book also carries `min_order_size` and `tick_size` (REST `/book`, `lifecycle-and-ws-sequencing.md`).

## Example payloads
Gamma moneyline (trimmed, [V-live] 2026-12-22): `{"slug":"nba-tor-was-2026-12-22","gameStartTime":"2026-12-23 00:00:00+00","clearBookOnStart":true,"orderMinSize":5,"orderPriceMinTickSize":0.01,"secondsDelay":0,"feeType":"sports_fees_v3","feeSchedule":{"exponent":1,"rate":0.05,"takerOnly":true,"rebateRate":0.15},"acceptingOrders":true}`
Closed moneyline (trimmed): `{"slug":"cbb-presb-wake-2026-12-22","gameStartTime":"2026-12-22 21:00:00+00","closedTime":"2026-12-23 01:23:46.052283+00","closed":true,"acceptingOrders":false,"automaticallyResolved":true,"outcomePrices":["0","1"],"umaResolutionStatuses":"[]"}` (the tool showed `outcomePrices` as a parsed list; Gamma serves it as a JSON string [I]).
Sports WS (doc shape): `{"slug":"ars-che-2025-02-03","live":false,"ended":true,"score":"2-1","period":"FT","elapsed":"","finished_timestamp":"..."}`.

## Unknowns
- Book/WS signature of the kickoff clear; whether `live: true` precedes the clear; formal statement that in-play trading continues.
- Trigger for `tick_size_change`; any in-play tick/fee change.
- Sports WS: current schema (AsyncAPI vs prose), limits, latency, slug vs `gameId` matching.
- Sports settlement lag (one CBB sample ~2 h post game); `market_resolved` firing and timing; 50-50 representation.
- Fee on sells (USDC vs shares), taker rebate tiers, effective date.
- `secondsDelay` semantics are inferred from the field name only.

## Sources (checked 2026-12-22)
- https://docs.polymarket.com/asyncapi-sports.json
- https://docs.polymarket.com/market-data/websocket/sports.md
- https://docs.polymarket.com/market-data/websocket/market-channel.md
- https://docs.polymarket.com/concepts/markets-events.md
- https://docs.polymarket.com/concepts/resolution.md
- https://docs.polymarket.com/trading/fees.md
- Live GETs: `gamma-api.polymarket.com/markets?limit=3&closed=false&sports_market_types=moneyline&order=volume24hr&ascending=false`; `.../markets?limit=5&closed=true&sports_market_types=moneyline&order=closedTime&ascending=false`
