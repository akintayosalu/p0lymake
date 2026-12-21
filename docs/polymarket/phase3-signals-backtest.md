# Phase 3 research: live attribution, backtest prices, costs

Checked 2026-12-19. Tags: [V-doc] official docs/OpenAPI (URL in Sources); [V-live] unauthenticated public GET made 2026-12-19 (fetch tool, summarised output, so values are transcribed); [I] inferred; [U] unknown. Builds on `data-api-wallets.md` (not repeated: row shapes, cursors, rate limits, NEX empty hash, `taker_only`), `clob-market-websocket.md`, `polymarket-us-api.md`.

## Answers

### RQ1 Live attribution of ~170 wallets
- **No multi-user call.** [V-doc] `user` on `/v2/trades` and `/v2/activity` is a single string (only `condition`, `event_id`, `type` are CSV). [V-live] `/v2/trades?user=<A>,<B>` returned HTTP 200 with `data: []`, no error, so a CSV is silently treated as one unknown address. Do not rely on it.
- **Polling cost.** One call per wallet per cycle. Trades limit is 300/10 s: 170 calls need >= 5.7 s of budget (floor cycle ~6 s). Activity limit is 200/10 s: floor ~8.5 s. [I] Under our own pacing rule (<= 10 req/s, `data-api-wallets.md` s5) a full cycle is ~17 s, which uses ~100 of the 300 trade-calls per 10 s and leaves room for market-form calls. Poll cost adds only ~half a cycle (~9 s) to the ~158 s indexing lag, so cycle time is not the bottleneck; the indexing lag is.
- **Which endpoint.** Use `/v2/trades?user=W&taker_only=false&start=<watermark - overlap>&limit=100`: smaller rows, higher limit than activity [V-doc]. `/v2/activity` filters `start`/`end` on `block_timestamp` (chain time) [V-doc]; for trades the doc says only "epoch seconds" and honoured with `user` [V-doc].
- **`start=` for incremental polling.** [V-doc] honoured with `user`, inclusive, epoch seconds. [V-live] `start=1797704000` for one active sports wallet returned exactly the 2 rows newer than it, newest first, `has_more=false`. Order is timestamp DESC with ties in the same second (market-form feed showed two rows with the same second) [V-live]; seconds-level timestamps and late-indexed rows mean a strict watermark can miss rows. Recommended [I]: per wallet keep `max_ts`, request `start = max_ts - 600`, dedupe on `(transaction_hash, token_id, side, size, price)`. No "since row id" or new-rows cursor exists; `cursor` is only for paging within one query [V-doc].
- **Push source.** [V-doc] re-checked: realtime page lists market WS (no wallet field), sports WS (`sport_result`), PolyBolt `price.crypto|equity|crypto.twap`; "does not describe an activity or trades channel"; RTDS appears only in a migration note. Authenticated order/trade updates are own-account only. **No wallet-attributed push for other wallets exists.** `llms.txt` lists no such page.
- **Per-user freshness vs market form.** [I] Both are the same indexer (same hash, same values per `data-api-wallets.md`), so per-user is expected to equal the ~158 s lag. [V-live] attempt was inconclusive: probed wallet `0xf0318c32...c80c` (weekly sports #1); its newest trade (ts 1797704856, an epl-liv-tot-2026-12-19 spread) was ~26 min older than the newest market-form row for the Liv-Tot moneyline (ts 1797706434), and no trade of that wallet was fresh enough to measure lag. Also my fetch tool shows no `Date` header, so "now" was only bounded via the newest prices-history point (1797705891). Liv-Tot was live/recent, but this wallet traded nothing in the last minutes. [U] per-user lag. Measure in the live spike by comparing WS `ts_ms` with the row for the same fill.

### RQ2 Prices for unrecorded games
- **`GET data-api.polymarket.com/v2/prices-history`** [V-doc OpenAPI]: params `token_id` (required), exactly one window form: `start` (+optional `end`, exclusive; `start` alone is capped at 15 days back), or `interval` (`max,all,1m,1w,1d,6h,1h`, case-sensitive), or `as_of` (point-in-time, inclusive). Also `bucket_seconds` (60 to 86400; if sent, used exactly and expired data gives an empty page), `limit` (default and max 10,000), `cursor`. `0` bounds are 400. NOT the legacy `market`/`fidelity`/`startTs`/`endTs`. Points oldest first, each `{timestamp (s), price, resolution_seconds}`; terminal point = latest observation (`resolution_seconds` 0); for resolved markets a settlement point gives payout (0, 1, fractional for voids) [V-doc]. Limit 200/10 s [V-doc, `data-api-wallets.md`].
- **CLOB `/prices-history`**: [V-live] `GET clob.polymarket.com/prices-history?market=<token>&interval=1d&fidelity=1` returned **HTTP 410 Gone**. Use the Data API v2 one.
- [V-live] Example (live moneyline token, `interval=1h&bucket_seconds=60`): 51 points, 60 s grid, e.g. `{"timestamp":1797702300,"price":0.515,"resolution_seconds":60}`; last point `{"timestamp":1797705891,"price":0.425,"resolution_seconds":0}`. Pagination envelope `{limit:10000, offset:0, has_more:false, next_cursor:null}`.
- **Price meaning:** [U] docs do not define it. [I] Bucket values look like last-trade-style (0.69 then 0.40 in adjacent minutes during a live match, impossible for a mid on a liquid book, so likely last trade or a trade-derived value; bid-ask bounce / book thinness). Treat as a trade price, not mid.
- **Depth for resolved markets:** [U] not probed (no resolved token chosen; Gamma NBA probe returned futures first). `interval=all|max` and `as_of` exist; check with one resolved moneyline token in the spike. [V-doc] `bucket_seconds` can give "empty page for expired data", so fine-grained history may expire; [I] hence record what we need.
- **Historical bid/ask or spread:** none found in any doc or endpoint ([V-doc] llms.txt has no such page; prices-history is single-price). Model a spread (e.g. from recorded books on the markets we do have) [I].
- **Trade tape via `/v2/trades?condition=`** [V-doc]: newest first, `limit` max 1000, cursor paging; `start`/`end` honoured **only with `user`** (confirmed in OpenAPI: condition/event_id shapes use a fixed three-year window; bare feed uses current-plus-previous month). So "price at t+delay" needs paging backward from the end of the game. Busy NBA markets: ~17 min per 1000-row page near resolution (`data-api-wallets.md` s3). Cursor depth cap [U]. Row has taker price, side, second-resolution timestamp: good for "what price could a taker pay 2.5 min after the smart trade" (nearest trade at/after t+delay on the same token).

### RQ3 Costs
- **International sports (taker 0.05, maker 0)** [V-doc fees.md]: `fee = C x feeRate x p x (1-p)`; sports (incl NFL, college football) rate 0.05, makers never charged, fees at match time, rounded to 5 dp, min 0.00001 USDC. Example 100 shares: $0.50 -> $1.25 (peak), $0.10 or $0.90 -> $0.45. Maker rebate programme funds from fees (tiered, daily); taker rebate programme exists (tiers not captured). No effective date given [U]. Consistent with Gamma `feeSchedule {rate 0.05, takerOnly true, rebateRate 0.15, feeType sports_fees_v3}` in `gamma-sports-markets.md`. WS `fee_rate_bps` is deprecated, always 0.
- **International tick / min size** [V-doc place-orders.md, `clob-ws-book-storage-rq.md`]: ticks 0.1, 0.01, 0.005, 0.0025, 0.001, 0.0001; price decimals follow tick; size 2 decimals. Min order is per market, in shares (`min_order_size` in the book; example 5). Gamma sports markets: `orderPriceMinTickSize 0.001, orderMinSize 5` (sample in `gamma-sports-markets.md`).
- **Polymarket US sports** [V-doc docs.polymarket.us/fees.md]: standard trade `fee = Theta x C x p x (1-p)`. Taker Theta by tier 0.11 (<$10k 30-day taker vol), 0.10, 0.09, 0.0695 (>=$250k); **all API taker trades flat 0.0695**; API taker 70% rebate of that fee 2026-11-21 through 2026-12-31 (so effective ~0.021 until year end, then 0.0695 unless extended [U]). Maker rebate coefficient -0.0035 to -0.0104 by maker volume (tier 1 under $10M: none). Banker's rounding to the cent; tiny trades can round to $0. New accounts days 1 to 7 use 0.0695. No sports-specific coefficient on the page; same schedule for all non-combo markets. Deposit fee 2% card/PayPal from 2026-12-01 (ACH, USDC, wire free). Tick 0.01, `minimumTradeQty` 0.01 on NBA/EPL moneylines; some types 0.005 [V on samples, `polymarket-us-api.md`]. Which Theta applies to API orders (market `feeCoefficient` shows 0.11) [U, noted in the US note].
- Backtest rule [I]: taker fee = theta x p(1-p) per share; at p=0.5 that is 2.5 c/share (intl 0.05) or 1.74 c (US 0.0695) vs ~0.5 c (US with 70% rebate). Smart-wallet follow trades are takers by assumption; passive entry would be maker (0 fee intl).

### RQ4 Faster attribution (desk research only)
- [V-doc] Settlement is still on Polygon: CTF Exchange `0xE111180000d2663C0091e4f400237545B87B996B`, NegRisk CTF Exchange `0xe2222d279d744050d28e00520010520000310F59`, V2 Exchange proxy `0xe3333700cA9d93003F00f0F71f8515005F6c00Aa` (docs `resources/contracts.md`). The V2 Exchange emits `OrderFilled`, `OrdersMatched`, `FeeCharged` (`onchain-position-data.md`); V2 EIP-712 domain version "3", CTF "2". Docs do NOT list the `OrderFilled` maker/taker field layout or subgraph names [U]; the contract source is `github.com/Polymarket/ctf-exchange-v2` (not read).
- Trade statuses `MATCHED -> CONFIRMED | FAILED`; the hash only exists at CONFIRMED [V-doc, `data-api-wallets.md`]. Docs give **no** MATCHED-to-CONFIRMED time ([V-doc] order-lifecycle: no seconds figure, no batching statement, "no time to finality stated"). Polygon blocks are ~2 s [I, general knowledge].
- Free near-real-time reads [I, unverified]: public Polygon RPC `eth_subscribe logs` on the three exchange addresses (needs a WS RPC endpoint; free tiers rate-limit); Goldsky streams (docs call it "real-time", but it is a pipeline into our DB, third-party and "can lag contract upgrades"). Whether the Data API 158 s is mostly settlement or mostly indexing is [U]. If settlement is a few blocks, a listener could cut attribution to maybe 5 to 30 s [I, a guess]; the ~158 s then is indexing. Moderate work: log decode (needs ABI), exchange-address versioning, maker vs taker address mapping (proxy/funder wallets vs `proxy_wallet` in the Data API [U]), reorg handling. Defer; test cheaply first by recording CONFIRMED hashes against WS match times.

## Example payloads
prices-history point: `{"timestamp":1797702300,"price":0.515,"resolution_seconds":60}`; envelope `{"data":[...],"pagination":{"limit":10000,"offset":0,"has_more":false,"next_cursor":null}}`.
Trades per-user (trimmed, [V-live]): `{"timestamp":1797700711,"side":"BUY","price":0.5200000038,"size":83.333334,"slug":"epl-liv-tot-2026-12-19-liv","token_id":"1149414779...895424"}`. Note fills can have float noise in price (0.5200000738, 0.6299999282): round to tick before joining WS trades.

## Implications for the Phase 3 plan
1. Live source: poll `/v2/trades?user=W&taker_only=false&start=max_ts-600&limit=100` for each of ~170 wallets; token bucket ~10 req/s (cycle ~17 s); dedupe on `(tx_hash, token_id, side, size, price)`. No push alternative exists. Expect signal delay ~158 s + ~9 s polling; backtest delay parameter ~170 s, sweep 60/170/300 s.
2. Backtest price for recorded markets: our books/WS trades. For unrecorded games: `/v2/prices-history` (`token_id`, `start`/`end`, `bucket_seconds=60`) as entry/exit proxy plus a modelled spread; better, the per-condition trade tape (nearest trade at/after t+delay) when reachable. Use `as_of` for point lookups.
3. Do not use CLOB `/prices-history` (410).
4. Fee model, taker: intl `0.05 x p(1-p)`; US `Theta x p(1-p)` with Theta 0.0695 (0.0209 net while the 70% rebate lasts, to 2026-12-31). Report both gross and net; makers 0 (intl) / small rebate (US tiers high only). Round per US rules (cent, banker's).
5. Tick/min size: model ticks 0.01 (US) and per-market (intl, 0.001 seen), min 5 shares intl / 0.01 qty US; round fills accordingly.
6. Wallet-attribution joins: a per-user poll replaces the fuzzy WS join for signals; still use the market-form join only if we need exact WS match.
7. Survivorship: positions endpoints stay the PnL source (`data-api-wallets.md`); the backtest must replay trades, not positions.

## Unknowns
- Per-user indexing lag (no fresh trade seen from the probed wallet; needs a live spike during games).
- What `price` means in prices-history; history depth/expiry for resolved markets and for 60 s buckets; whether `interval=all` returns a settlement point as documented.
- Whether per-condition cursor paging has a depth cap.
- Fee effective date and taker rebate tier table on Intl; whether sports fee changed over the backtest window (trades before the fee start are fee-free? not documented).
- US: which Theta applies to API orders; what happens to the 70% rebate after 2026-12-31.
- Settlement (MATCHED to CONFIRMED) time; `OrderFilled` post-NEX field layout; mapping of on-chain maker/taker addresses to Data API `proxy_wallet`.

## Addendum 2026-12-19: `/v2/prices-history` retention by age (main session probe)
[V-live] Probed 2026-12-19 ~19:30Z on sports tokens traded by `sports_pnl@1` wallets, a ±6 h window around one of their trades, `start`/`end` + `bucket_seconds`:

| Trade age | 60 s | 300 s | 3600 s | 86400 s |
|---|---|---|---|---|
| 2.6–8 d | yes | yes | yes | yes |
| 10–60 d | **none** | yes | yes | yes |
| 70–90 d | none | none | yes | yes |
| 200–380 d | none | none | none | yes (`interval=all` gives 43200 s) |

- Buckets are sparse: only buckets with trades appear (a ±30 min window often returns `[]` even when 60 s data exists). Each point is `{timestamp, price, resolution_seconds}`.
- [I] Tiered downsampling: 60 s kept ~8–9 days, 300 s ~60 days, hourly ~90 days or more, then daily.
- Implication: our measured delay (p50 ~158 s) is smaller than a 300 s bucket. For games older than ~8 days, prices-history cannot tell a 60 s delay from a 300 s one. Only our recorded books (bid/ask, sub-second) or the per-market trade tape (`/v2/trades?condition=`, per-second trades, costly backward paging) resolve the delay. 60 s buckets are usable only if captured within ~8 days.

## Sources (checked 2026-12-19)
- https://data-api.polymarket.com/v2/openapi.json (first 100k chars; trades, activity, prices-history params)
- https://docs.polymarket.com/trading/fees.md
- https://docs.polymarket.com/trading/place-orders.md
- https://docs.polymarket.com/market-data/realtime-data.md
- https://docs.polymarket.com/llms.txt
- https://docs.polymarket.com/concepts/order-lifecycle.md
- https://docs.polymarket.com/nex/trading-reference.md
- https://docs.polymarket.com/resources/blockchain-data.md
- https://docs.polymarket.com/resources/onchain-position-data.md
- https://docs.polymarket.com/resources/contracts.md
- https://docs.polymarket.us/fees.md
- https://docs.polymarket.us/learn/trading/access-and-limits/trading-limits.md
- Live GETs 2026-12-19: data-api `/v2/leaderboard?category=sports&time_period=week`, `/v2/trades` (user, user CSV, user+start, condition), `/v2/prices-history`; clob `/prices-history` (410).
