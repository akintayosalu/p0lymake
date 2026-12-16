# Data API v2: wallet intel and the post-NEX wallet join

Checked 2026-12-16. Base URL `https://data-api.polymarket.com`, no auth, all GET. Data API **v1 retires 2026-11-02 (already past)**; use `/v2/*` only. Tags: [V] verified from official docs/OpenAPI or a live probe; [U] unverified/inference.

## Answer

### 1. The wallet join (blocking)

Verified facts:
- [V] WS `last_trade_price` fields: `event_type, asset_id, market (conditionId), price, size, fee_rate_bps (deprecated, always "0"), side (taker's perspective), timestamp (ms, string), transaction_hash (optional)`. No trade id, no wallet, no order hashes. (docs `api-reference/wss/market.md`)
- [V] NEX separates matching from settlement: matching returns without waiting for chain. Trades go `MATCHED -> CONFIRMED` (or `FAILED`, possibly later `CONFIRMED` with a NEW hash). "MATCHED trades have an empty `transaction_hash`. The hash arrives with `CONFIRMED`." (docs `nex/trading-reference.md`). So the empty hash in the WS is by design: the WS fires at match time, before any tx exists. It is not a bug and will not be backfilled into the WS.
- [V] The on-chain tx still exists post-NEX. Data API `/v2/trades` rows (probed 2026-12-16, Dec 16 trades) carry a non-empty `transaction_hash` ("Hash of the settling transaction"). Both counterparties of one fill share the same hash; several makers can share one settlement.
- [V] Trade ids (`trade_id`, `maker_orders`, settlement id) exist ONLY on the authenticated user feed. Not usable (needs credentials, and only shows our own orders).
- [V] No public wallet-attributed stream found in the docs: market topic has no wallet field; `sports` and `prices.*` topics irrelevant; docs do not say PolyBolt/RTDS offers a trades-with-wallet topic. [U] I did not find an "activity/trades" RTDS topic in current docs.
- [V] Data API `/v2/trades` row: `proxy_wallet, side, token_id, condition_id, size, price, timestamp (epoch SECONDS), title, slug, icon, event_slug, outcome, outcome_index, name, pseudonym, bio, profile_image, profile_image_optimized, transaction_hash`. No trade id, no ms timestamp, no fee field.
- [V] `taker_only` defaults to `true`; with `taker_only=false` you get one row per counterparty (maker rows too). With `taker_only=true` each fill appears once, as the taker, so its `side` matches the WS `side` (taker perspective).

Recommended join (deferred, fuzzy, key = market + token + side + price + size + time):
1. On each WS `last_trade_price`, store a pending trade keyed `(asset_id/token_id, side, price, size, ts_ms)`.
2. Poll `GET /v2/trades?condition=<cid>&taker_only=true&limit=...` per traded market (newest first; stop at first row older than the oldest pending trade minus slack).
3. Match a Data API row to a pending WS trade on `token_id == asset_id`, `side` equal, `price` equal (Decimal), `size` equal within rounding, `|timestamp_s*1000 - ts_ms| <= ~2-3 s` (ms vs s). If several candidates match, disambiguate by order/arrival and mark confidence "ambiguous"; never guess wallet in that case.
4. Once `transaction_hash` is known, it is the stable id: dedupe API rows by `(transaction_hash, proxy_wallet, token_id, side, size, price)`.
5. Treat attribution as an async enrichment (`trade.attributed` event referencing the original trade), not a blocking step.

Expected delay: [U] not measured. Delay = NEX settlement (tx confirmation, probably seconds to tens of seconds on Polygon) + Data API indexing. The docs give no figure. I could not measure it without a live match in progress (the probed market was idle at resolution). Must be measured by recording WS trades and polling `/v2/trades` in a `@pytest.mark.live` spike before relying on it. Plan for Phase 3 signals to be wallet-attributed with a lag, with a pre-attribution fallback (e.g. unattributed trade size) if the lag is too large.

Known risks [U]: size precision differs (fixture WS size `1.538462`, six decimals; Data API sizes seen with at most 2 decimals, e.g. `183.38`, `1326.3`). Do NOT require exact size equality; use a tolerance (e.g. 0.01 abs or 1%). Also a single WS trade may map to several Data API rows if it fills multiple makers and the API aggregates differently (unknown). Same-second same-price same-size trades in one market are ambiguous. FAILED then re-CONFIRMED trades can change hash.

Alternatives, unverified: reading on-chain `OrderFilled` events (maker/taker addresses) from Polygon logs or Goldsky/Dune/Allium (docs list them as third-party resources). More work, and post-NEX event shape not checked. Fallback only.

### 2. Per-wallet history
- `GET /v2/positions?user=<0x>`: status `OPEN` (default), `REDEEMABLE`, `REDEEMABLE_LOST`, `MERGEABLE`, `CLOSED` [V]. Closed = realized-PnL history; `status=CLOSED` default sort `REALIZED_PNL`; CLOSED ignores `filter_amount`. Params: `condition` (CSV, max 20), `event_id` (CSV, max 20, user-anchored), `title` (substring, max 200), `sort_by` (`CURRENT_VALUE|PRICE|AVG_PRICE|TOKENS|UNREALIZED_PNL|REALIZED_PNL|TOTAL_PNL|TIMESTAMP`; `AVG_PRICE` is 400 for CLOSED/REDEEMABLE_LOST), `sort_direction`, `start`/`end` (epoch s on `last_event_at`), `include_archived` (not with CLOSED), `limit` (max 1000), `cursor`.
- `GET /v2/activity?user=<0x>`: `type` CSV (`TRADE, SPLIT, MERGE, REDEEM, CONVERSION, REWARD, MAKER_REBATE, ...`; default all except TIP), `condition`/`event_id` (mutually exclusive), `side`, `start`/`end` (epoch s; default start = 3 years back, `start=1` for full history; default end = now+1d), `sort_by=TIMESTAMP`, `sort_direction` (default DESC), `exclude_deposits_withdrawals` (default true), `limit` (default 100, max 1000), `cursor`.
- `GET /v2/trades?user=<0x>`: same as the market form; `start`/`end` honored ONLY with `user`; default start 3 years back. `side`, `condition`, `event_id`, `limit` max 1000, `cursor`. `taker_only` default true: for a wallet's FULL history set `taker_only=false` (otherwise maker fills are omitted) [V param; effect inferred].
- Others [V]: `/v2/user-pnl` (series), `/v2/user-stats` (`data.trades` = distinct markets; unknown user `data:null`), `/v2/user-volume`, `/v2/value`, `/v2/positions/snapshot` (daily, gzip only, 30 s between exports).
- Pagination [V]: opaque `cursor`; follow `pagination.next_cursor` until `null`/`has_more=false`. **`offset` is rejected with HTTP 400** (even 0), as are `market`, `market_id`, `marketId` (use `condition`). `limit` ignored when `cursor` set. Changing filters/sort between pages breaks cursors; a CLOSED cursor can return 400 `positions order changed; restart pagination without cursor`: restart without cursor (dupes possible; dedupe). Envelope: `{"data": [...], "pagination": {limit, offset, has_more, next_cursor}}`; response keys are snake_case; request params accept camelCase too.
- History depth: default 3-year window on trades/activity; positions have no stated depth. Rows seen back to at least 2026-07 for closed positions. [U] true maximum depth.

### 3. Per-market trades
- `GET /v2/trades?condition=<cid>[,<cid>...]` (max 20) or `event_id=` (max 20), no `user`. Newest first always. `limit` max 1000; cursor pagination. `start`/`end` do NOT apply without `user`, so you page backward with the cursor.
- Probe: one page `limit=1000` for a single NBA moneyline covered only ~1000 s of the final stretch (~17 min) at resolution time; i.e. busy markets need many pages to reach tip-off. [V observation]
- [U] Whether the cursor has a depth cap on market-wide feeds (v1 had a 10,000-row offset cap; v2 states no cap, no truncation text found). Verify by paging a large market to the end in a live spike.
- Use `taker_only=false` if you want both counterparties (each fill appears twice, once per wallet, same `transaction_hash`).
- Alternative for holders: `/v2/holders?condition=<cid>&include_pnl=true` (limit max 100 with pnl).

### 4. Leaderboards / discovery
- `GET /v2/leaderboard?time_period=day|week|month|all&category=overall|sports|esports|combos&sort_by=PNL|VOLUME&limit<=1000&cursor` [V]. `category` takes a Gamma category such as `sports` [V]. `user=<0x>` returns that wallet's `rank_pnl`/`rank_volume`. Row: `rank, user_id (wallet), user_name, profile_image, x_username, pnl, volume, verified`. Ranks tie and skip. Probe `category=sports&time_period=all&limit=3` returned 3 rows, `has_more` true.
- `GET /v2/biggest-winners` (per-position wins at resolution; rows: `user_id, pnl, initial_value, final_value, resolved_at, condition_id, event_slug,...`).
- Note: the leaderboard `category=sports` is all sports, not per soccer/NBA/NFL. [U] whether finer tags (e.g. `nba`) work.
- Candidate discovery also possible via `/v2/trades?condition=` on past markets and `/v2/holders`.

### 5. Rate limits
Documented (Cloudflare, IP-based, sliding windows, requests are THROTTLED/queued rather than rejected) [V, docs `api-reference/rate-limits.md`]:
- v2 general: 800 req / 10 s. `/v2/trades`: 300 / 10 s. `/v2/positions`, `/v2/activity` (+combos): 200 / 10 s. `/v2/prices-history`: 200 / 10 s. `/v2/status`: 100 / 10 s. Leaderboard has no listed specific limit (falls under general).
- Snapshot: 429 if a new export starts within 30 s of the previous; honor `Retry-After`. Error schema has `code: rate_limited`, `retryable`, `trace_id`.
- Gamma: 4000/10 s general, `/markets` 300/10 s, `/events` 500/10 s.
- Not documented: response headers for limits. [U] My fetch tool does not expose headers, so observed 429/headers are unknown. I made about 8 requests, no errors.
Recommended pacing [rec]: <= 10 req/s overall (~100/10 s) per endpoint family with a token bucket, honour `Retry-After`, exponential backoff on 429/503, concurrency <= 4. Throttling means slowness (queued) may appear before errors, so set client timeouts of 30 s+.

### 6. Resolution / outcome data
- `GET /v2/resolutions?condition=<cid>[,..max 20]` (or `question_id`, or `event_id`) [V]. Returns `data[]` with `status` (e.g. "resolved"), `payouts` (int array, e.g. `[1000000, 0]` = outcome 0 wins; index order matches `outcome_index`), `resolved_at`, `resolved_block`, `resolution_source`, `was_disputed`, `was_arbitrated`, `transaction_hash`, `price`, `proposed_price`, etc. Probe: the NBA Spurs-Cavaliers market resolved 2026-12-16T04:05:18Z; the payout was `[1000000, 0]`.
- A 50/50 resolution would appear as equal payouts [U, not probed]. Gamma also carries `outcomePrices`/closed flags (see `gamma-sports-markets.md`).
- Easiest realized PnL: `/v2/positions?user=&status=CLOSED` already returns `realized_pnl`, `total_pnl`, `avg_price`, `total_size`, `entry_fees_usdc`, `percent_realized_pnl` per wallet per token (one row per `token_id`). Position `status=REDEEMABLE`/`REDEEMABLE_LOST` covers resolved-not-yet-redeemed, which has not entered CLOSED. For own computations (scorer needs per-trade timing): replay `/v2/activity` TRADE/REDEEM and settle with `payouts`. Docs note settlement data "can take up to a minute to update".
- `current_price` on a CLOSED row of a resolved market is `1.0`/`0.0`.

## Example payloads
Fixtures: `tests/fixtures/data_api/v2_trades_sample.json`, `v2_positions_closed_sample.json` (README there has date).

WS trade (NEX, from `tests/fixtures/clob_ws/nex_session.jsonl`, shape only):
```json
{"event_type":"last_trade_price","market":"0xcfaa…b303","asset_id":"3957…3383","price":"0.65","size":"1.538462","fee_rate_bps":"0","side":"BUY","timestamp":"1797341554682","transaction_hash":""}
```
Data API trade (row, trimmed): `{"proxy_wallet":"0xe516…","side":"SELL","token_id":"3957…","condition_id":"0xcfaa…","size":183.38,"price":0.999,"timestamp":1797393917,"outcome":"Spurs","outcome_index":0,"transaction_hash":"0x3ae8…"}`

Leaderboard row: `{"rank":1,"user_id":"0x…","user_name":"…","pnl":18480000.0,"volume":1850000000.0,"verified":false,"x_username":"","profile_image":""}` (shape from OpenAPI; values rounded from probe).

## Unknowns
- Match-to-API latency (and settlement time) post-NEX. Needs a live recording spike.
- Whether a one-WS-trade to many-API-rows mapping occurs; size rounding rules (6dp WS vs 2dp API).
- Whether market-wide `/v2/trades` has a cursor depth cap or truncation for large markets.
- Rate-limit headers and actual 429 behaviour.
- Maximum history depth of positions/closed positions; per-sport leaderboard categories below `sports`.
- Whether RTDS/PolyBolt has a public wallet-attributed trades topic (not found in docs; not probed on the socket).
- Python SDK `polymarket-client >= 0.10.0` supports v2 [V per migration doc]; not evaluated.
- The OpenAPI page was read only in part (first 100k chars plus the schema tail); some response schemas (e.g. Activity pagination) may have extra details.

## Sources (all checked 2026-12-16)
- https://docs.polymarket.com/llms.txt
- https://docs.polymarket.com/migrate/data-api-v1-to-v2.md
- https://data-api.polymarket.com/v2/openapi.json
- https://docs.polymarket.com/trading/wallet-activity.md
- https://docs.polymarket.com/api-reference/rate-limits.md
- https://docs.polymarket.com/api-reference/wss/market.md
- https://docs.polymarket.com/nex/trading-reference.md
- https://docs.polymarket.com/nex/whats-different.md
- https://docs.polymarket.com/nex/websocket-feeds.md
- https://docs.polymarket.com/market-data/realtime-data.md
- https://docs.polymarket.com/market-data/public-analytics.md
- https://docs.polymarket.com/resources/blockchain-data.md
- Live GETs: `/v2/trades` (condition, limit 5 and 1000), `/v2/leaderboard?category=sports`, `/v2/resolutions`, `/v2/positions?status=CLOSED`
