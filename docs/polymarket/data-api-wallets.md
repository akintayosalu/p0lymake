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

---

# Addendum 2026-12-16: Phase 2 research (RQ1 to RQ7, market-maker signal, timing-scorer data)

Method caveat: this session had no shell, only a summarising fetch tool. Values below were read through that tool (it cannot return raw JSON), so numbers are transcribed, not byte-exact. [V-live] = observed in a live public GET this session (about 40 requests, unauthenticated, paced). [V-doc] = official OpenAPI (`https://data-api.polymarket.com/v2/openapi.json`). [I] = inference. **No fixtures were recorded** (see "Fixtures" below).

## RQ1: losing positions and which PnL field (priority)
- [V-live] A loser that is never redeemed stays in `status=REDEEMABLE_LOST` and is never CLOSED. Wallet 0x2c33…0563 (sports leaderboard top 1 by month) had never-redeemed losers from 2026-10-23 games still listed 54 days later (earliest row, `sort_by=TIMESTAMP&sort_direction=ASC`). No expiry seen up to that horizon. [U] whether they ever expire.
- [V-live] **The row's own `status` field says `"REDEEMABLE"`, not `"REDEEMABLE_LOST"`**, even when requested with `status=REDEEMABLE_LOST` (checked on 3 wallets; the string `REDEEMABLE_LOST` appears only inside the base64 cursor). [V-doc] `status` on Position is a free string: "the row's actual state; can be narrower than the requested status". So `WalletPosition.status == "REDEEMABLE_LOST"` will never occur if parsed from the row. The loss flag must come from the request (`status=REDEEMABLE_LOST` run) or from `current_price == 0` / `redeemable=true` with `total_pnl < 0`.
- [V-live] `status=REDEEMABLE` (winners) returned only `current_price=1.0` rows (10 of 10, wallet 0x0d6a…aa98); losers are not in it. A scorer that skips `REDEEMABLE_LOST` loses all unredeemed losses.
- [V-live] Lost-row economics (e.g. NBA total, avg 0.4599, size 28541.3099): `entry_cost_usdc` 13128.974, `entry_fees_usdc` 354.48, `total_cost_usdc` 13483.46, `realized_pnl` -354.48 (fees only; sometimes 0.0), `unrealized_pnl` -13128.974, `total_pnl` -13483.46, `current_price` 0, `redeemable` true. So `total_pnl` holds the full loss including fees; `realized_pnl` does NOT hold the loss. [V-doc] `total_pnl = realized_pnl + unrealized_pnl`.
- [V-live] Redeemed or sold losers become CLOSED with the full loss in both fields (e.g. a -184,499.55 Gen.G CLOSED row, `current_price` 0.0). Some wallets redeem winners and leave losers, so CLOSED-only history is strongly upward-biased (wallet 0x6ac5…4b6e: 39 of 40 CLOSED rows in one month positive, while its REDEEMABLE_LOST list held 8+ big losses from the last 3 days).
- **Recommendation:** use `total_pnl` on all kept rows (CLOSED, REDEEMABLE, REDEEMABLE_LOST). Never use `realized_pnl` for REDEEMABLE rows. Fetch all three runs and tag each row by the run it came from. Dedupe by `token_id` (a token should appear in only one run at a time). Change plan: `WalletPosition.status` cannot be trusted as a loser flag; add a `lost: bool` (from the run, or `current_price == 0`) or drop the Literal for REDEEMABLE_LOST.
- Fees [V-live]: on CLOSED rows `realized_pnl` is gross of fees (37000 sh, avg 0.5125: 37000 x (1 - 0.5125) = 18037.5 = `realized_pnl`; `entry_fees_usdc` 462.5 is separate; `total_cost_usdc` = fees only, `entry_cost_usdc` 0). On lost REDEEMABLE rows `total_pnl` includes fees. So CLOSED PnL is slightly overstated vs lost PnL (fee about 1 to 2.5% of cost). [V-doc] `entry_cost_usdc` is fee-exclusive; `total_cost_usdc = entry_cost_usdc + entry_fees_usdc`; `entry_fees_usdc` is "disclosure only".

## RQ3: cost basis
[V-live] On CLOSED rows `avg_price x total_size` is the fee-exclusive cost; `percent_realized_pnl` = `realized_pnl / (avg_price x total_size) x 100` (95.1219 for the row above; matches the PR #69 row too). Fees separate: subtract `entry_fees_usdc` explicitly if the scorer wants net PnL (and then only on CLOSED rows; lost rows already include them). [V-doc] `total_size` is lifetime bought shares, not current balance.

## RQ2: CSV status
[V-live] `status=REDEEMABLE,REDEEMABLE_LOST` returned HTTP 400. [V-doc] description lists single values only. One call per status is required.

## RQ4: league tag (priority)
- [V-doc] Neither Position nor Trade schema has a category, tag, series, league or sport field. Only `title`, `event_title`, `group_item_title`, `slug`, `event_slug` exist. So the slug prefix is the only cheap tag.
- [V-live] Prefix reliable for game markets: `nba-`, `nfl-`, `lal-`, `ucl-`, `epl-` (Gamma) seen back to 2025-10 (e.g. `lal-elc-rea-2025-11-23`, `ucl-liv-rma-2025-11-04`, `lal-rea-rso-2026-08-26`, `epl-ars-che-2026-09-06`). `bun-dor-b04-2026-11-29` (team code with digits) and `ucl-rma1-ben-2026-02-25` fit `[a-z0-9]+`. Not directly seen on positions: `sea-` and `fl1-` (Gamma/Phase 1 fixtures only). [U] confirm on a wallet that traded them.
- [V-live] Companion markets keep the prefix. Position `slug` is the market slug (`lal-rea-rso-2026-08-26-total-3pt5`); `event_slug` is the main game event (NBA/NFL totals, spreads: same as the game) or `<game>-more-markets` (soccer totals/spreads/btts) or `<game>-player-props` / `-exact-score` etc. All regex-match `^([a-z0-9]+)-[a-z0-9]+-[a-z0-9]+-\d{4}-\d{2}-\d{2}(-.*)?$`. Use `event_slug`.
- [V-live] Non-matching slugs seen: futures (`will-real-madrid-win-the-202526-la-liga`, event_slug `la-liga-winner-114`, `uefa-champions-league-winner`), political/other (`jensen-huang-announced-…`): correctly `None`. Older/odd game slugs WITHOUT a year (`uslc-bro-bir-08-08`, `por-scb-gil-08-16`, `col1-bcf-atn-07-25`) appeared on one wallet's CLOSED rows (not our leagues; the same session also reported all-year slugs on a re-query, so treat as [U]); these would give `None` with the plan's regex. If a league of ours ever uses the no-year form, tag by prefix alone. Suggest the safer rule: `league = event_slug.split("-", 1)[0]` when `event_slug` matches `^[a-z0-9]+-[a-z0-9]+-[a-z0-9]+-` AND contains a date, and accept year-less `MM-DD` (`-\d{2}-\d{2}`) as well, then filter by the scorer's league set.
- Prefix collisions: `chi-` is Chinese Super League while `chi` is also a team code (only matters if you search inside slugs). `sea` is Serie A (prefix) and Seattle (team code, `nfl-ne-sea-…`): take only the first token. Cups share the pattern (`cdr-`, `clf-`, `fifwc-`, `uef-`, `fif-`), so they pass the regex but fall outside the league set.
- **Recommendation:** filter on `event_slug` prefix at fetch time is acceptable for our 8 leagues, but only if the regex also accepts year-less dates and you keep a counter of dropped rows by prefix (so mis-tags are visible). Operator's "keep only our leagues at fetch" choice carries irreversible data loss; OP9 (store all, compact) is safer and costs about the same pages (the pages are fetched anyway).
- Gamma cross-check: `/events` for `tag_slug=epl` returned `seriesSlug premier-league-2025`, tags `sports, games, soccer, premier-league, EPL`; slugs `epl-ars-che-2026-09-06[-player-props|-first-half-exact-score|…]`. `config/phase1.toml` has no league list (grep found none); league codes come from the plan.

## RQ5: end_date and time to resolution
- [V-doc] `end_date` = "market end date, YYYY-MM-DD; `1970-01-01` when Gamma has none". Handle the 1970 sentinel (the plan types it `date | None`).
- [V-live] On game markets `end_date` is the UTC date of the Gamma `endDate`, which equals kickoff (`gameStartTime`): `nba-sas-cle-2026-12-15` (slug is the US game date) has `end_date 2026-12-16`; `nfl-buf-gb-2026-12-14` endDate `2026-12-14T01:20:00Z`. Soccer: `end_date` = match date (2026-09-06 15:30Z).
- [V-live] Resolution (Gamma `closedTime`): NFL 2026-12-14 01:20Z kickoff, closed 04:58:16Z (3.6 h); EPL Arsenal-Chelsea kickoff 15:30Z, closed 17:46:01Z (2.3 h); NBA Spurs-Cavaliers resolved 04:05:18Z the next UTC day (earlier probe). So typically 2 to 4 h after kickoff, always `end_date`+1 day at the latest in these samples. The plan's `end_date 00:00 + 2 days` is conservative and safe; `end_date + 1 day` would also hold on these samples.
- [V-live] Non-game markets differ: tennis `itf-…-2026-12-16` rows had `end_date 2026-12-23`; `chi-zhe-wsz-2026-08-08` had `end_date 2026-09-18`. Not our leagues, but proves `end_date` is not a game date in general.
- [V-live] On REDEEMABLE rows `last_event_at` is the wallet's last trade (before resolution), not the resolution time. [V-live] CLOSED winners: `last_event_at` is the redeem/sell time.

## RQ6: `start`, ordering, re-entry
- [V-doc] `start`/`end`: "Inclusive lower/upper bound on `last_event_at`, epoch seconds; omit or 0 for unbounded". A position with no `last_event_at` is excluded by any bound. `sort_by=TIMESTAMP` "sorts by `last_event_at`". `end_date`'s sibling `last_event_at` "0 without native state".
- [V-live] `start=1797300000&end=1797400000` on CLOSED: 65 rows, all within bounds, min 1797302529, max 1797399722, non-increasing DESC, ties present (equal `last_event_at` on adjacent rows), `has_more=false`, `next_cursor=null`. Ties mean cursor paging must be stable on a secondary key (the cursor embeds the token id; [V-live] decoded cursor has `k` (last_event_at), `t` (token_id), `st`, `s`, `dir`).
- [I] Re-entry: [V-doc] `total_size` is lifetime bought shares, `realized_pnl` cumulative for the position, `first_entry_at` first acquisition: so one row per (wallet, token) that is updated (cumulative), not a new row. Not verified by observation. Consequence: `start` with a 1-day overlap is right; fold must let the latest row win (as planned).
- Cursor decoding [V-live]: cursors are base64url JSON `{"data":{"type":"positions","params":{"l":limit,"d":…,"k":…,"t":token,"a":"u","av":wallet,"st":status,"s":sort,"dir":dir}},"sig":…}`. Signed, so they cannot be forged; treat as opaque.

## RQ7: depth
- [V-live] Leaderboard `category=sports&time_period=all&sort_by=PNL`: `limit=1000` accepted; page 1 ranks 1 to 1000, page 2 (via `next_cursor`) ranks 1001 to 2000, page 2 still `has_more=true`. No cap found at 2000 (deeper not probed). The OP2 seed of top 500 needs one request per period.
- [V-live] Positions: CLOSED history for 0x2c33 reaches 2025-10-08 (14 months) ascending from the start. REDEEMABLE_LOST reaches 54 days for that wallet. `limit` up to 1000 accepted by doc ([V-doc]); `limit=100` and 40 worked live. Page cap depth not probed.

## Market-maker-like vs directional (OP10 rule)
- Both wallets appear on the sports all-time leaderboard. MM-like: rank 1 `0x204f…5e14` (pnl 18.5M, volume 1.85B, volume/pnl about 100). Directional: `0x6ac5…4b6e` (month pnl 3.1M, volume 50.8M, ratio about 16).
- [V-live] `0x204f` CLOSED rows (last 40): 32 distinct conditions, 8 with BOTH `outcome_index` 0 and 1 (25%, one row per token, same `last_event_at`), 34 of 40 rows under 100 shares, rows spread over every companion market of one game (soccer: 10+ markets per game within seconds), small per-row PnL (|total_pnl| mostly < 100), mixed signs. `0x6ac5`: 40 CLOSED rows, 0 conditions with both sides, 0 rows under 100 shares (min 1,860), a few huge rows per game on the main and total markets, mostly positive.
- So "rows on both outcomes" is a signal but not a clean one (the directional wallet held both sides of some games in older months). Better features from position data: (1) fraction of conditions with both tokens, (2) median `total_size`, (3) markets per event per wallet, (4) Leaderboard volume/pnl ratio (cheap, one call). [I] thresholds not calibrated; two wallets only.

## Timing scorer data (S11)
- [V-live] `/v2/trades?user=<w>&taker_only=false&limit=N` row keys (19): `proxy_wallet, side, token_id, condition_id, size, price, timestamp, title, slug, icon, event_slug, outcome, outcome_index, name, pseudonym, bio, profile_image, profile_image_optimized, transaction_hash`. `/v2/activity?user=<w>&type=TRADE` row keys (21): same minus `taker`-style fields plus `type` and `usdc_size`. Same values for the same fills (same size, price, timestamp, hash). Both: `timestamp` epoch seconds, cursor paging, `has_more`, `next_cursor`.
- Cheapest: `/v2/trades?user=&taker_only=false&start=<epoch>` (no `type` filter to apply, smaller rows, `start`/`end` honoured with `user`). Activity adds `usdc_size` and other types (filter `type=TRADE`), and its limit is 200/10 s like positions vs 300/10 s for trades [V-doc rate-limits]. Fills are per match, so a big order shows as several rows (e.g. 4 rows within 300 s on one market). There is no kickoff time on either; join with Gamma `gameStartTime` (= market `endDate` for game markets). Sort order newest first [V-live].
- [U] Trades `taker_only=false` volume for market-maker wallets (many pages).

## Fixtures (S3): recorded 2026-12-16
Recorded with curl (8 public GETs, generic client name) and listed with requests and capture times in `tests/fixtures/data_api/README.md`; display fields blanked, `next_cursor` values real. Observed while recording (verified on wallet `0x6ac5…4b6e`): `status=REDEEMABLE` and `status=REDEEMABLE_LOST` returned the **same five rows** (resolved unredeemed losers, `current_price` 0, row `status` "REDEEMABLE"), so `REDEEMABLE` appears to include lost rows. Dedupe by `token_id` across runs and take "lost" from `current_price == 0` rather than from the run alone. On these lost rows `realized_pnl` is a small negative (for example -1,209.60) while `total_pnl` is the full loss (-34,809.48), consistent with RQ1: use `total_pnl`.

## Additional sources (checked 2026-12-16)
- https://data-api.polymarket.com/v2/openapi.json (Position/Trade schemas, `start`/`end`/`status`/`sort_by` text)
- Live GETs (unauthenticated): `/v2/leaderboard?category=sports` (month limit 3; all limit 1000 and cursor page 2), `/v2/positions` (status CLOSED, REDEEMABLE, REDEEMABLE_LOST, CSV status, `start`/`end`, `title=`) for wallets 0x6ac5…4b6e, 0x2c33…0563, 0x0d6a…aa98, 0x204f…5e14, `/v2/trades?user=&taker_only=false`, `/v2/activity?type=TRADE`
- https://gamma-api.polymarket.com/markets?slug=<slug>&closed=true (NFL buf-gb, EPL ars-che: `closedTime`), `/events/keyset?tag_slug=epl&closed=true`

## RQ8 and RQ11 (checked 2026-12-16 with curl, wallet `0x6ac5…4b6e`)
- **RQ8, verified:** `/v2/trades?user=W&taker_only=false` includes the wallet's **maker** fills. In the same time window
  `taker_only=true` returned 78 rows and `taker_only=false` 200, all with `proxy_wallet` = W; 122 rows (by
  `transaction_hash` + `token_id`) appear only with `taker_only=false`. Use `taker_only=false` for a wallet's history.
  Fixtures: `v2_trades_user_p1.json`, `_p2.json`.
- **RQ11, partly verified:** `entry_fees_usdc` was present on every position row seen (CLOSED, REDEEMABLE, REDEEMABLE_LOST).
  - **CLOSED rows (winners and losers) are gross of fees.** Winner: 37,000 × (1 − 0.5125) = 18,037.5 = `total_pnl`, fee
    462.5 separate. Loser: 119,999.98 × 0.4916 ≈ 58,992 against `total_pnl` −59,000.75 (fee 1,401.58 not included; the
    small gap is `avg_price` rounding). On CLOSED rows `total_cost_usdc` equals the fee and `entry_cost_usdc` is 0.
  - **Unredeemed lost rows include fees:** `total_pnl` = −`total_cost_usdc` = −(`entry_cost_usdc` + `entry_fees_usdc`),
    and `realized_pnl` = −fee (for example −34,809.48 = −(33,599.88 + 1,209.60)).
  - **Unredeemed winners: not seen** (this wallet redeems winners promptly). Inferred, unverified: same as lost rows
    (`total_pnl` = `current_value` − `total_cost_usdc`, fees included).
  - So net PnL is `total_pnl − entry_fees_usdc` on CLOSED rows and `total_pnl` on unredeemed rows.

## Correction 2026-12-16 (S4 review): fees are inside `avg_price` on CLOSED rows
The RQ11 note above ("CLOSED rows are gross of fees") is **wrong**. Verified on a single-fill CLOSED row of wallet
`0x6ac5…4b6e` (`nhl-nyi-utah-2026-12-15`): the only buy in `v2_trades_user_p1.json` is 37,000 shares at 0.50, and the
row has `entry_fees_usdc` 462.5, `avg_price` 0.5125 = 0.50 + 462.5/37,000, and `realized_pnl` = `total_pnl` = 18,037.5 =
37,000 × (1 − 0.5125). So on CLOSED rows **the entry fee is folded into `avg_price`, and `realized_pnl`/`total_pnl` are
already net of fees**; `entry_fees_usdc` is informational. Several other CLOSED rows give round prices for
`avg_price − entry_fees_usdc / total_size` (0.50, 0.44, 0.32). On unredeemed lost rows `avg_price` excludes the fee
and `total_pnl` = −(`entry_cost_usdc` + `entry_fees_usdc`). Net: **`total_pnl` is net of fees on every row**; subtracting
`entry_fees_usdc` again would count the fee twice. The API also truncates `avg_price` and `percent_realized_pnl` to 4 dp.

