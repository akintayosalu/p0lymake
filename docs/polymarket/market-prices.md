# Current prices and books for arbitrary markets/tokens (public, no auth)

Checked 2026-12-24. Tags: [V-live] confirmed by a real GET today (via the fetch tool, generic client); [V-doc] from official docs.polymarket.com / docs.polymarket.us pages (fetch-tool summaries, not raw pages); [U] unknown; [I] inferred. Rate limits are already in `cloud-access.md` section 4 and not repeated beyond a pointer. No POST endpoints were called live (the fetch tool is GET only), so all batch POST shapes are [V-doc].

## Answer

### 1. CLOB REST (`https://clob.polymarket.com`, no auth)
All are keyed by **token id** (decimal-string asset id from Gamma `clobTokenIds`), NOT condition id. One call per outcome token; there is no condition-id lookup on the CLOB price endpoints.

| Endpoint | Params | Response | Batch |
|---|---|---|---|
| `GET /book` | `token_id` | `OrderBookSummary` (below) | `POST /books` body `[{"token_id": "..."}]` -> array of books |
| `GET /price` | `token_id`, `side=BUY\|SELL` | `{"price":"0.71"}` (string) | `GET /prices?token_ids=a,b&sides=BUY,SELL` or `POST /prices` body `[{"token_id","side"}]` -> `{token_id: {"BUY": 0.45}}` (numbers, doubles) |
| `GET /midpoint` | `token_id` | `{"mid":"0.715"}` (string) | `GET /midpoints?token_ids=a,b` or `POST /midpoints` -> `{token_id: "0.45"}` (strings) |
| `GET /spread` | `token_id` | `{"spread":"0.01"}` | `POST /spreads` body `[{"token_id"}]` -> `{token_id: "0.02"}` |
| `GET /last-trade-price` | `token_id` | `{"price":"0.72","side":"BUY"}` | `GET /last-trades-prices?token_ids=` or `POST /last-trades-prices` -> `[{token_id, price, side}]` |
| `GET https://data-api.polymarket.com/v2/prices-history` | `token_id` + one of `interval` / `start[,end]` / `as_of` | `{data:[{price,resolution_seconds,timestamp}], pagination}` | none |

- Live verified [V-live]: `/book`, `/price` (both sides), `/midpoint`, `/last-trade-price`, `/spread` on an open sports moneyline token; `/book` and `/midpoint` on a resolved token (404).
- **Side semantics (resolves a doc conflict).** The endpoint page for `/price` says BUY = best bid, SELL = best ask. The guide `market-data/prices-order-books.md` says the opposite (BUY = lowest ask, "the price you pay"). **Live today: book best bid 0.71 / best ask 0.72; `side=BUY` returned 0.71, `side=SELL` returned 0.72.** So BUY = best BID, SELL = best ASK (the endpoint page is right, the guide is wrong or uses a different convention). [V-live] Prefer `/book` or midpoint to avoid the ambiguity; the `side` in `/last-trade-price` is the aggressor side of the last trade (taker side, [I]), not the same thing.
- **Book ordering** [V-live]: `bids` ascending (best bid is the LAST entry), `asks` descending (best ask is the LAST entry). Do not take index 0. Sizes/prices are strings; up to 6 decimals in size.
- **Batch limits**: guide says batch endpoints accept up to 500 items [V-doc]; the last-trades-prices page says "Maximum 500 token IDs per call" with 400 `"Payload exceeds the limit"`. `/books`, `/prices`, `/midpoints`, `/spreads` pages state no max [U per page; use 500 as the cap].
- Rate limits [V-doc, cloud-access.md]: `/book` `/price` `/midpoint` 1,500 per 10 s each; `/books` `/prices` `/midpoints` 500 per 10 s each; throttled (delayed), not rejected. `/spreads`, `/last-trades-prices` rows not listed [U].
- **Closed/resolved markets** [V-live]: `GET /book` and `GET /midpoint` for a token of a market that closed today return **404** (body not captured; docs: `{"error":"No orderbook exists for the requested token id"}`). Documented 404 also for `/price` and `/prices`. `/midpoints` batch lists only 400/500 [U what it does with a dead token; [I] may fail the whole batch or omit it, test before relying]. Never-traded token with empty book: `/last-trade-price` returns `"0.5"` with empty `side` [V-doc]; batch last-trades omits never-traded tokens [V-doc].
- **Freshness**: no cache headers or TTL documented [V-doc]. Book has `timestamp` (ms epoch string; live example `1798094723184`) and `hash` (compare across reads to detect change). Treat as live (matching-engine state) [I].
- **Gotcha, book `last_trade_price` is unreliable** [V-live]: for the token with book 0.71/0.72 the `/book` `last_trade_price` was `"0.280"` (looks like the other outcome's price, 1 - 0.72), while `/last-trade-price` returned 0.72 and Gamma `lastTradePrice` 0.72. Use `/last-trade-price` or Gamma, not the book field.
- Book also carries `min_order_size`, `tick_size`, `neg_risk`, and (new) `"version":"v2"`.
- Prices-history moved to the Data API host: `GET https://data-api.polymarket.com/v2/prices-history` [V-doc]; final page of a resolved market ends with a settlement point (`resolution_seconds` 0) carrying the token's payout (useful for final 0/1). Window cap 15 days for explicit ranges; 1-min retention >= 7 days. Rate limit row `/prices-history` 200 per 10 s (Data API list). See also `phase3-signals-backtest.md`.

### 2. Gamma API (`https://gamma-api.polymarket.com`, no auth)
- `GET /markets` filters, all arrays with **max 100 values each** [V-doc]: `id`, `slug`, `clob_token_ids`, `condition_ids`, `question_ids`. `closed` omitted/false = open only; `closed=true` = closed only; `closed=any` = both, **only valid with an identifier filter (else 422)** [V-doc]. Single-market routes: `GET /markets/slug/{slug}`, `GET /markets/{id}` [V-doc, pages listed]. `limit` max not stated [U]. Rate limit `/markets` 300 per 10 s [cloud-access.md]. Events: `GET /events` (slug/id routes), markets embedded in `events[].markets`.
- Verified live [V-live]: `?condition_ids=<cid>&clob_token_ids=<token>` returns the market (array of 1). Combining both filters did not break the lookup. Closed market lookup via `closed=true&...` works.
- Price fields on a Market (live, string vs number is exact):
  - `outcomes`: string-encoded JSON array, e.g. `"[\"Paul\", \"Doumbé\"]"`; `outcomePrices`: string-encoded JSON array of decimal strings, e.g. `"[\"0.715\", \"0.285\"]"`; `clobTokenIds`: string-encoded JSON array, same order as `outcomes`. Parse with `json.loads`.
  - `bestBid`, `bestAsk`, `lastTradePrice`, `spread`, `oneDayPriceChange`, `oneWeekPriceChange`: JSON numbers (nullable). `volume`, `liquidity`: strings; `volumeNum`, `liquidityNum`, `volume24hr`: numbers.
  - **bestBid/bestAsk/spread/lastTradePrice refer to outcome index 0 (`clobTokenIds[0]`, the first outcome)**. Live: Paul (token 0) CLOB book 0.71/0.72 matched Gamma bestBid 0.71 / bestAsk 0.72, outcomePrices[0]=0.715 (= the midpoint). For outcome 1 use 1 - ask / 1 - bid [I; consistent with data, not separately verified with a book fetch of token 1].
  - `outcomePrices` for an open market looks like the midpoint of the book (0.715 = (0.71+0.72)/2) [V-live, one sample].
  - Status: `active`, `closed`, `acceptingOrders`, `enableOrderBook`, `resolutionStatus` (live values seen: `"active"`, `"resolved"`), `umaResolutionStatuses` (string-encoded array, `"[]"` seen), singular `umaResolutionStatus` (nullable, absent in samples). `closedTime` set when closed.
  - **Resolved market live example**: `closed:true`, `outcomePrices:["1","0"]`, `bestBid 0.999`, `bestAsk 1`, `liquidity "0"`, `acceptingOrders:false`, `resolutionStatus:"resolved"`. Note `active` stayed `true` and bestBid/Ask stayed non-trivial; so do not infer liveness from `active` or from bestBid/Ask. [V-live]
- **Freshness**: no documentation. Observation: the market's `updatedAt` was 06:44:05Z; the event's 06:44:15Z; fetched at ~06:45Z, so the object looked within about a minute [V-live, one sample]. The CLOB book `timestamp` and Gamma bestBid/Ask agreed to the tick at the same moment. Gamma is a DB-backed view fed from the CLOB, with unknown lag, plausibly seconds [I]. Treat as 'recent', not tick-accurate. Whether HTTP caching (CDN) applies is [U] (no cache headers inspected; the fetch tool hides them).

### 3. Data API (`https://data-api.polymarket.com`)
- `/v2/positions` is per-user (requires a wallet address `user`) [V-doc partly]; the page we fetched does not document `curPrice`/`currentValue` [U]; `condition` filter takes up to 20 condition ids. Prices there are per held position, not per market, and only exist for wallets that hold it. **Not suitable** as a general price source. The only market-wide price endpoint on the Data API is `/v2/prices-history` (history, not current; `as_of` gives the latest observation at or before an instant).

### 4. Recommendation for a UI "current price" column
1. Keep a market registry (from Gamma/recorder DB) mapping `conditionId -> [token ids]`. Prices need token ids; if you only have a condition id or slug, one Gamma `/markets?condition_ids=...` (up to 100) or `?slug=` call yields `clobTokenIds`, `outcomes`, and the embedded price snapshot.
2. **Cheapest path for a table of N markets**: one Gamma `/markets?condition_ids=a,b,...` (chunks of 100, `closed=any` if the list can contain closed ones) returns `outcomePrices`, `bestBid`, `bestAsk`, `lastTradePrice`, `closed`, `resolutionStatus` in one call. 300 markets = 3 calls versus 300 CLOB calls. Good enough for a display column (Gamma lag unknown, seconds-to-minute [I]).
3. For precise live quotes on visible rows only (e.g. 20-50 on screen): `POST /midpoints` (or `/books` when depth is needed) chunked at 500; use the midpoint as the display price, plus book best bid/ask where needed. 1 call per refresh well inside 500 per 10 s.
4. Cache: server-side TTL cache keyed by token id, about 10-30 s for visible rows (<= ~6 calls/min per request type), 5 min for off-screen/closed rows; coalesce concurrent requests; back off on 429 and on slow responses (throttling delays rather than rejects). Never fan out one request per row per client. For markets the recorder already subscribes to, prefer the recorder's own latest book/price over REST.
5. Live vs resolved: use Gamma `closed` (and `resolutionStatus == "resolved"`), not `active`. A closed market has `outcomePrices` of `["1","0"]` / `["0","1"]` (or 0.5/0.5 for the '50-50' fallback resolution seen in sports descriptions, e.g. `fallbackResolutionType: equal_split`), CLOB `/book` and `/midpoint` return 404, `acceptingOrders:false`. A pre-resolution closed market (closed but UMA still pending) can show non-0/1 prices [I]; check `umaResolutionStatuses` and treat only exact 0/1 (or equal-split 0.5) with `resolutionStatus=resolved` as final. If CLOB 404s, fall back to the cached Gamma `outcomePrices`.
6. WebSocket (`/ws/market`, see `clob-market-websocket.md`) is the proper path for continuous live prices of a bounded set; REST is for the long tail.

### 5. Polymarket US public data (`https://gateway.polymarket.us`, no key) [V-doc]
- `GET /v1/markets/{slug}/bbo` -> `{marketData: {marketSlug, currentPx, lastTradePx, settlementPx, bestBid, bestAsk, bidDepth, askDepth, bidShares, askShares, longQuote, shortQuote, state, sharesTraded, openInterest, lastPriceSample}}`.
- `GET /v1/markets/{slug}/book` -> `{marketData: {marketSlug, bids:[{px:Amount, qty:string}], offers:[...], state, stats{currentPx,lastTradePx,settlementPx,...}, transactTime}}`. Prices are `Amount = {value: decimal string, currency: string}`; whether the scale is 0-1 dollars is [U] (page does not say; confirm with a live sample in Phase 5).
- Keyed by **market slug**, one market per call (no batch route found). Also: markets list/by-slug/by-id, `.../settlement`, price-history (paths on docs index). No dedicated last-trade REST; trades via WS `wss://api.polymarket.us/v1/ws/markets` (authenticated API host). `MarketState` enum: OPEN, PREOPEN, SUSPENDED, EXPIRED, TERMINATED, HALTED, MATCH_AND_CLOSE_AUCTION. Rate limit 25 req/s per IP (cloud-access.md). 404 for unknown slug. Not probed live.

## Example payloads (live, 2026-12-24)
`GET /book?token_id=7788...973184` (bids/asks truncated; 23 levels each):
```json
{"market":"0x01b8d057f0c4441b0fe88cca6db150620a000000000000000000000000000000","asset_id":"778850642613670749811392627140203573099833331751499501491304721096778973184","timestamp":"1798094723184","hash":"bb54f50cea3d97a86f586f31e21f2b0d1687c652","bids":[{"price":"0.01","size":"2100000"},{"price":"0.70","size":"494622.563781"},{"price":"0.71","size":"256154.403431"}],"asks":[{"price":"0.99","size":"2100046.29"},{"price":"0.73","size":"385244.02"},{"price":"0.72","size":"316827.680577"}],"min_order_size":"5","tick_size":"0.01","neg_risk":false,"last_trade_price":"0.280","version":"v2"}
```
Singles: `/price?side=BUY` -> `{"price":"0.71"}`; `side=SELL` -> `{"price":"0.72"}`; `/midpoint` -> `{"mid":"0.715"}`; `/spread` -> `{"spread":"0.01"}`; `/last-trade-price` -> `{"price":"0.72","side":"BUY"}`.

Gamma price subset (open moneyline): `"outcomes":"[\"Paul\", \"Doumbé\"]","outcomePrices":"[\"0.715\", \"0.285\"]","spread":0.01,"lastTradePrice":0.72,"bestBid":0.71,"bestAsk":0.72,"closed":false,"acceptingOrders":true,"resolutionStatus":"active","umaResolutionStatuses":"[]","clobTokenIds":"[\"...184\", \"...185\"]"`.
Gamma resolved: `"closed":true,"outcomePrices":"[\"1\", \"0\"]","bestBid":0.999,"bestAsk":1,"spread":0.001,"liquidity":"0","acceptingOrders":false,"resolutionStatus":"resolved"`.

Batch shapes (doc-sourced, not called): `POST /midpoints` body `[{"token_id":"..."}]` -> `{"<token>":"0.45"}`; `POST /prices` body `[{"token_id":"...","side":"BUY"}]` -> `{"<token>":{"BUY":0.45}}`; `POST /last-trades-prices` -> `[{"token_id":"...","price":"0.45","side":"BUY"}]`.

## Unknowns
- Body of the 404 on resolved tokens (status verified, text not captured); behaviour of batch endpoints when one token is dead/404 (whole call fails vs omitted).
- Max batch size for `/books`, `/prices`, `/midpoints`, `/spreads` (500 only stated for last-trades-prices and the guide); rate-limit rows for `/spreads` and `/last-trades-prices`.
- Gamma freshness/lag and HTTP cache headers (fetch tool hides headers; probe with `curl -i` from the operator's machine and compare `bestBid` to `/book` at the same instant over a few minutes).
- Gamma `limit` max; whether `condition_ids` combined with `clob_token_ids` ANDs or ORs.
- Why book `last_trade_price` showed 0.280 (possibly the other outcome's last price); only one sample.
- Data API `/v2/positions` row schema (`curPrice`?) not confirmed.
- US: price scale of `Amount`, no live sample, no batch route confirmed; docs index may have more paths.
- Doc conflict on side semantics resolved empirically on one liquid market only; re-check on a market with a crossed or one-sided book.

## Sources (all checked 2026-12-24)
- https://docs.polymarket.com/api-reference/market-data/get-order-book.md
- https://docs.polymarket.com/api-reference/market-data/get-market-price.md
- https://docs.polymarket.com/api-reference/market-data/get-order-books-request-body.md
- https://docs.polymarket.com/api-reference/market-data/get-market-prices-query-parameters.md
- https://docs.polymarket.com/api-reference/market-data/get-market-prices-request-body.md
- https://docs.polymarket.com/api-reference/market-data/get-midpoint-prices-query-parameters.md
- https://docs.polymarket.com/api-reference/market-data/get-spreads.md
- https://docs.polymarket.com/api-reference/market-data/get-last-trade-prices-request-body.md
- https://docs.polymarket.com/api-reference/markets/get-a-tokens-price-history.md
- https://docs.polymarket.com/api-reference/markets/list-markets.md
- https://docs.polymarket.com/market-data/prices-order-books.md
- https://docs.polymarket.com/_llms/en/api-reference/predictions.txt (index)
- https://docs.polymarket.com/api-reference/core/get-current-positions-for-a-user.md
- https://docs.polymarket.us/llms.txt, https://docs.polymarket.us/api-reference/markets/get-market-bbo.md, https://docs.polymarket.us/api-reference/markets/get-market-book.md, https://docs.polymarket.us/api-reference/introduction.md
- Live GETs 2026-12-24: https://clob.polymarket.com/{book,price,midpoint,spread,last-trade-price}, https://gamma-api.polymarket.com/markets (open top-volume, closed latest, condition_ids+clob_token_ids lookup).
