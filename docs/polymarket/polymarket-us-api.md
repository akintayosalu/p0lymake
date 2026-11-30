# Polymarket US API (execution venue)

Checked 2026-11-29. Docs only plus public unauthenticated GETs for shape capture. No login, no keys, no order calls.
Tags: [V] verified from official docs.polymarket.us or a public official endpoint; [I] inferred; [U] unverified.

## Answer

### 1. Sports coverage

League list: [V] `GET https://gateway.polymarket.us/v2/leagues` (public, `limit` max 50, `offset`). Fetched 3 pages (offset 0, 50, 100; 150 leagues, last page full, so there may be more pages; not checked at offset 150).

| POLYMAKE pick | US league slug | Listed on US? |
|---|---|---|
| NBA | `nba` | Yes. Live events seen (`nba-mia-cle-2026-11-29`). Also `nbasl`, `wnba`, `cbb`. NBA slug itself was not in the three pages I summarised by hand, but the live `/v2/leagues/nba/events` call returned events [V]. |
| NFL | `nfl` | Yes (sportId 3) [V] |
| EPL | `epl` | Yes (sportId 2); live event `epl-cov-ips-2026-12-01` [V] |
| La Liga | `lal` | Yes [V] |
| Bundesliga | `bun` | Yes [V] |
| Serie A | `sea` | Yes [V] |
| Ligue 1 | unknown (not `fl1`) | **Listed** (operator confirmed 2026-11-29). The research looked for the wrong slug: no `fl1`, `l1` or `ligue1` in the first 150 leagues fetched, and `pl1` is Liga 1, a different league. The US league slug is still to be found. |
| UCL | `ucl` | Yes [V] |

Other soccer present [V]: `uel`, `uecl`, `mls`, `fwc` (World Cup), `dfb`, `intf`, `ligpor`, `tsl`, `scp`, `lmx`, `bra`, `nwsl`, `wsl` and many more.

Market types [V] (`sportsMarketType` string, plus `outcome_type` in instrument metadata):
- `outcome_type` values: `moneyline`, `spreads`, `totals`, `props`, `futures`, `drawable_outcome` (trader-guide/sports-schema). Docs say use `market_sport_type` as the source of truth.
- Soccer: `soccer_team_full_time_winner` (3-way, `drawable_outcome`, three markets Home/Tie/Away), spreads, totals, BTTS, first team to score, exact score, advance, corners, extra time, player props. Soccer market types went live 2026-06-06 (changelog).
- NBA: `basketball_team_full_game_winner` (moneyline), half/quarter winners (from 2026-10-21), spreads, totals, player props.
- NFL: ~50+ types including winner, spread, totals, props; live "next TD / next FG" products.
- Moneyline, spreads, totals all exist for all picked sports. Props exist too (we skip them per OD2).
- Caveat [V changelog 2026-10-09]: from 2026-10-15, `GET /v1/events`, `/v2/leagues/{slug}/events` and `/v2/sports/{slug}/events` return only the PRIMARY market per event. Other markets (spreads/totals) must come from the markets endpoints. The EPL sample event had `markets` length 3 but `marketCounts.numMarkets` 103 and `numSpreadsAndTotalsMarkets` 28. [I] this is the US analogue of International companion events. How to list the non-primary markets of an event on the public gateway is not yet confirmed (see Unknowns).

In-play trading:
- [V] Sports rules "apply to both pregame and in-game trading" (sports FAQ). Changelog mentions in-game volume rewards for NBA moneylines and live football products (next TD/FG). So in-play trading exists. [V]
- Resting orders at game start: [V] the "Order Types" page lists "Start of game (for games that haven't started)" as an expiry option for an order, so a user-selectable expire-at-start exists. [U] whether unflagged resting orders are auto-cancelled at start on US (International does this; see `sports-kickoff-resting-orders.md`). Not documented in any page I read. Trading-hours page says nothing on game start.
- Per-market matching delay or `clearBookOnStart` equivalent: not present in the US market object [V, one NBA and one EPL sample]. Unknown.

### 2. Identity and mapping

US hierarchy [V]: Series -> Event -> Market (each market is a yes/no or a two-side market). Slugs are what orders, books and WS subscriptions use.

Identifiers seen on public gateway objects [V]:
- Event: `id` (string, e.g. "305507"), `slug` = `ticker` (e.g. `epl-cov-ips-2026-12-01`, `nba-mia-cle-2026-11-29`), `seriesSlug` (`epl-2025`), `startDate`/`startTime` (event kickoff, UTC), `gameId` (int, e.g. 90114196), `sportradarGameId` (e.g. `sr:sport_event:72221444`; NBA used a UUID-style sportradar id), `fixtureId`, `period` ("NS" = not started), `teams[]` with `providerIds`.
- Market: `id`, `slug`, `gameStartTime` (UTC), `sportsMarketType`, `sportsMarketTypeV2`, `marketType`, `outcomes`/`outcomePrices` (JSON-encoded strings), `orderPriceMinTickSize`, `minimumTradeQty`, `feeCoefficient`, `status`, `bestBidQuote`/`bestAskQuote`, `eventSubcategory`.
- Market slug prefixes: `atc-` (3-way/soccer team winner, contract terms ATC.pdf) and `aec-` (2-way event contract, AEC.pdf) followed by the event slug, then `-<team abbr>` for soccer. Examples: `atc-epl-cov-ips-2026-12-01-cov`, `aec-nba-mia-cle-2026-11-29`, `aec-nfl-phi-gb-2025-11-10`. Docs say do not parse symbols or slugs [V]; the patterns are for matching hints only.

Cross-reference between International and US [V, public Gamma call `GET https://gamma-api.polymarket.com/events/slug/epl-cov-ips-2026-12-01`, one sample]:
- **Correction 2026-11-30 (operator's `spike_game.py` run):** `usId` is **not** always equal to the International slug. For NFL `nfl-car-tb-2026-12-01` (kickoff 2026-12-01 01:15 UTC, which is Monday night 30 Nov US time) Gamma has `usId: "nfl-car-tb-2026-11-30"`. The US slug uses the US-local game date, while the International slug used the UTC date here. In the first capture, `nfl-lv-cle-2026-11-29` (kickoff 2026-11-30 01:20 UTC) used the US date, so International slugs are not consistent either. **Use the `usId` field, never slug equality.** Original note follows.
- The International Gamma event/market objects carry a `usId` field (value `epl-cov-ips-2026-12-01`, equal to the US event slug). That looks like an official link. Documentation for `usId` was not found. Treat as [V that it exists on one sample], [U that it is populated for all sports events].
- Event slug is IDENTICAL on both sides in the two samples (`epl-cov-ips-2026-12-01`; NBA `nba-mia-cle-...` pattern matches International `nba-<away>-<home>-YYYY-MM-DD` from `gamma-sports-markets.md`).
- `gameId` is identical (90114196) on both sides for the EPL sample. [I] shared sports-data key; [U] for other sports.
- Market slugs differ: International `epl-cov-ips-2026-12-01-cov` vs US `atc-epl-cov-ips-2026-12-01-cov`. International has separate Home/Draw/Away markets with `sportsMarketType` "moneyline"; US uses `soccer_team_full_time_winner` / `drawable_outcome`. So match on event, then on outcome/team abbreviation, not on market slug or type string.
- `gameStartTime` agrees (2026-12-01T20:00:00Z both sides; International formats as `2026-12-01 20:00:00+00`).
- Sportradar id: US has it; International sample had none (it has OpticOdds ids). Do not rely on it for cross-matching.

Recommended matching approach [I]: 1) read `usId` (or same event slug) from the International event; 2) fetch US event by slug (`GET /v1/events/slug/...` path; see Unknowns for exact path); 3) verify `gameId` and `gameStartTime` agree; 4) map outcomes by team abbreviation (`long_participant_id`, e.g. `nba-bos`, `mlb-cle`; soccer slug suffix) and by `outcome_strike` for spreads/totals; 5) fall back to league + both team abbreviations + date (UTC date can differ from local date, so compare timestamps within a tolerance).
Spread/total sign convention: `outcome_strike` is unsigned; `long_participant_id` says which side pays out [V].

### 3. Market data on US

- REST (public, no key; the docs' Quickstart says omit credentials for public endpoints [V]; the OpenAPI for book sets `security: []`). Base `https://gateway.polymarket.us`:
  - `GET /v1/markets`, `/v1/market/id/{id}`, `/v1/market/slug/{slug}`, `/v1/markets/{slug}/book`, `/v1/markets/{slug}/bbo`, `/v1/markets/{slug}/settlement`, `/v1/price-history`
  - `GET /v2/leagues`, `/v2/leagues/{slug}/events` (params `limit`, `offset`, `excludeEventId`, `type=sport|futures`, `section`; sports-data page also lists `active`, `closed`), `/v2/sports/{slug}/events`, `/v1/sports/players`, `/v1/sports/teams`.
  - Book response: `marketData{marketSlug,bids[],offers[],state,stats,transactTime}`; entry `{px:{value,currency},qty}`; top levels only.
- WebSocket: `wss://api.polymarket.us/v1/ws/markets` and `/v1/ws/private`. [V] REQUIRE API key headers (`X-PM-Access-Key`, `X-PM-Timestamp`, `X-PM-Signature`; signed over timestamp + `GET` + path). So live books/trades need an account and key even though REST reads are public.
  - Subscribe: `{"subscribe":{"requestId":"...","subscriptionType":"SUBSCRIPTION_TYPE_MARKET_DATA|_MARKET_DATA_LITE|_TRADE","marketSlugs":[...]}}`; max 100 markets per subscription; server sends `{"heartbeat":{}}`.
  - No sports-score / live-game stream on this WS [V]. Game state is in event objects (`period`, "NS" = not started; docs say in-progress games expose score, period, ended).
- Trade data identity: [V] trade message has `marketSlug`, `price`, `quantity`, `tradeTime`, `maker{side,intent}`, `taker{side,intent}`. NO wallet, user id or order id. So US data cannot be used for smart-money wallet tracking; that stays International (consistent with D3).
- gRPC streaming and FIX exist but are institutional [V pages listed; not read in detail].

### 4. Order API basics

- Retail endpoint [V]: `POST https://api.polymarket.us/v2/orders` (v2 introduced 2026-11-25; DAY orders deprecated in favour of GTD). Body: `marketSlug`, `side` (`BID` buys / `ASK` sells the YES-quoted instrument), `price{value,currency:"USD"}` (0 < p < 1, must match `orderPriceMinTickSize`; extra decimals rejected, not rounded, since 2026-11-12), `quantity` (decimal string), `time_in_force` (`TIME_IN_FORCE_GOOD_TILL_CANCEL` default, `_GOOD_TILL_DATE` needs `expiration_time_ms`, `_IMMEDIATE_OR_CANCEL`, `_FILL_OR_KILL`; the endpoint says "FOK orders are disabled"), `post_only`. Optional `Idempotency-Key` header. Waits up to 5 s for executions. Older v1 SDK shape used `intent` (`ORDER_INTENT_BUY_LONG` etc.), `type` (`ORDER_TYPE_LIMIT`), `tif`.
- Related: preview, cancel, cancel-all, modify, close-position, batch create/cancel/modify, combos/RFQ.
- Order types [V]: limit and market (market = fills immediately within a price limit). Prices are on the YES side; YES + NO = $1.00.
- Tick and size [V on samples]: `orderPriceMinTickSize` 0.01 and `minimumTradeQty` 0.01 on NBA and EPL moneylines. Fractional (partial-contract) markets since 2026-06-11. Some types use 0.5 cent ticks (soccer advance). Read tick per market at runtime.
- Fees [V]: taker `Θ × C × p × (1 − p)`; API taker coefficient flat 0.0695 (sample market object shows `feeCoefficient` 0.11 for app tiers); 70% taker rebate on API taker trades 2026-11-21 to 2026-12-31; maker rebates only at high volume tiers; rounded to $0.01 (banker's).
- Rate limits [V]: 25 requests/s general (per source IP and Cloudflare location), 1 req/s for combo/RFQ create and RFQ gets; 429 on excess; no WS limits stated. Orders not processed in 5 s under latency are rejected.
- Trading hours [V]: nearly 24/7, weekly maintenance Thursday 6:00-8:00 AM ET, trading day rolls at 5 PM ET. Trading may be paused without notice.
- Limits [V]: single market buy capped at $1,000,000 in app/web; no position-limit info found.

### 5. Auth and access (mechanism only)

- [V] Retail: create account in the Polymarket US app, complete identity verification (required before trading or API use), sign in to the developer portal (`polymarket.us/developer`), generate a key: Key ID plus Secret Key (shown once).
- [V] Request headers: `X-PM-Access-Key` (Key ID), `X-PM-Timestamp` (ms), `X-PM-Signature` = base64 of Ed25519 signature over `timestamp + METHOD + path` (no separators), key = first 32 bytes of the base64-decoded secret. Timestamp must be within 30 s of server time.
- [V] Public: market data and events REST need no key. Authenticated: trading, portfolio, and BOTH WebSockets.
- [V] Official SDKs: Python `polymarket-us` (Python 3.10+, `PolymarketUS(key_id, secret_key)`) and TypeScript `polymarket-us`. Env var names in docs: `POLYMARKET_KEY_ID`, `POLYMARKET_SECRET_KEY` (docs convention only).
- [V] Separate institutional path (portal application for entities, Client ID, FIX/gRPC); not relevant to an individual.
- Eligibility: "Built for US residents" [V]; Polymarket US is a CFTC-regulated DCM/DCO [V].

## Example payloads

Public US event (EPL, `GET https://gateway.polymarket.us/v2/leagues/epl/events?limit=1&active=true`, abbreviated from a summarised fetch, 2026-11-29; values as reported, not byte-exact raw):
```json
{"id":"305507","ticker":"epl-cov-ips-2026-12-01","slug":"epl-cov-ips-2026-12-01",
 "title":"Coventry City FC vs. Ipswich Town FC","startDate":"2026-12-01T20:00:00Z",
 "startTime":"2026-12-01T20:00:00Z","seriesSlug":"epl-2025","period":"NS","category":"sports",
 "gameId":90114196,"sportradarGameId":"sr:sport_event:72221444",
 "marketCounts":{"numMarkets":103,"numSpreadsAndTotalsMarkets":28},
 "markets":[{"id":"2859696","slug":"atc-epl-cov-ips-2026-12-01-cov",
   "marketType":"drawable_outcome","sportsMarketType":"soccer_team_full_time_winner",
   "sportsMarketTypeV2":"SPORTS_MARKET_TYPE_DRAWABLE_OUTCOME","gameStartTime":"2026-12-01T20:00:00Z",
   "orderPriceMinTickSize":0.01,"minimumTradeQty":0.01,"feeCoefficient":0.11,
   "outcomes":"[\"Yes\",\"No\"]","outcomePrices":"[\"0.4200\",\"0.4300\"]",
   "status":"MARKET_STATUS_OPEN","eventSubcategory":"SOCCER",
   "bestBidQuote":{"value":"0.4200","currency":"USD"},"bestAskQuote":{"value":"0.4300","currency":"USD"}}]}
```
NBA market: slug `aec-nba-mia-cle-2026-11-29`, `marketType` "moneyline", `sportsMarketType` "basketball_team_full_game_winner", `sportsMarketTypeV2` "SPORTS_MARKET_TYPE_MONEYLINE", `outcomes` `["Heat","Cavaliers"]`; event `eventState` carries `mainSpreadLine` -1.5 and `mainTotalLine` 237.5.

International side of the same game (`GET https://gamma-api.polymarket.com/events/slug/epl-cov-ips-2026-12-01`, summarised): event `id` "1449627", `gameId` 90114196, markets `epl-cov-ips-2026-12-01-cov|-draw|-ips` with `sportsMarketType` "moneyline", `gameStartTime` "2026-12-01 20:00:00+00", `usId` "epl-cov-ips-2026-12-01", OpticOdds ids.

Instrument metadata (doc, trader-guide/sports-schema; illustrative per the doc page):
```json
{"event_id":"nba-bos-lal-2026-01-15","event_start_time":"2026-01-15 00:30:00+00",
 "event_subcategory":"BASKETBALL","outcome_type":"spreads","market_sport_type":"basketball_team_second_half_spread",
 "outcome_strike":"2.5","long_participant_id":"nba-bos","long_participant_name":"Boston Celtics","short_participant_id":"nba-lal"}
```
Trade WS message (doc): see section 3 field list; sample `{"trade":{"marketSlug":"...","price":{"value":"0.555","currency":"USD"},"quantity":{"value":"0.50","currency":"USD"},"tradeTime":"...","maker":{"side":"ORDER_SIDE_BUY","intent":"ORDER_INTENT_BUY_LONG"},"taker":{...}}}`.

## Unknowns
- Ligue 1's US league slug. The operator confirmed on 2026-11-29 that Ligue 1 is listed on Polymarket US, but under a slug other than `fl1`. Find it with `offset=150` or `/v1/search`.
- Whether `usId` is populated across all International sports events/markets, and its docs. Whether it maps market-level too.
- Exact public path for fetching a US event by slug with all markets (docs list `Get Event By Slug` and `Get Events`; path not read) and how to enumerate spreads/totals markets after the 2026-10-15 "primary market only" change (try `/v1/markets` filters; the `/v1/markets` fetch was truncated and showed only old 2025 moneylines).
- Soccer spread/total slug formats and `outcome_strike` values on US (not captured). International spread/total slugs not cross-checked.
- Resting-order behaviour at game start on US (auto-cancel? clear book? delay?). Any US matching delay for in-play. Should be asked of Polymarket support or tested in a funded account later.
- Whether `ucl`/`epl` etc. have in-play (live) trading enabled for all markets, and whether trading is suspended around goals/events (`MARKET_STATE_SUSPENDED` exists).
- WS reconnect/limits, number of connections; whether a public (keyless) market-data stream exists (docs say key required).
- Position limits, state-by-state access restrictions (page says "not addressed"). Eligibility for non-resident-of-covered-state users unknown.
- Fee behaviour per sport: sample `feeCoefficient` 0.11 vs API flat 0.0695; confirm which applies to API orders.
- Exact raw JSON: all samples above came through a summarising fetcher. Re-capture with plain HTTP (curl) before using as test fixtures.

## Sources (all checked 2026-11-29)
- https://docs.polymarket.us/llms.txt
- https://docs.polymarket.us/getting-started/what-is-polymarket-us.md
- https://docs.polymarket.us/getting-started/quickstart.md
- https://docs.polymarket.us/concepts/events-and-markets.md
- https://docs.polymarket.us/concepts/orders.md
- https://docs.polymarket.us/learn/trading/basics/order-types.md
- https://docs.polymarket.us/trader-guide/sports-schema.md
- https://docs.polymarket.us/data-guide/sports-data.md
- https://docs.polymarket.us/faqs/sports-faqs.md
- https://docs.polymarket.us/api-reference/sports/overview.md
- https://docs.polymarket.us/api-reference/sports/get-all-leagues.md
- https://docs.polymarket.us/api-reference/market/overview.md
- https://docs.polymarket.us/api-reference/markets/get-market-book.md
- https://docs.polymarket.us/api-reference/websocket/overview.md
- https://docs.polymarket.us/api-reference/websocket/markets.md
- https://docs.polymarket.us/api-reference/authentication.md
- https://docs.polymarket.us/api-reference/rate-limits.md
- https://docs.polymarket.us/api-reference/orders-v2/create-order-v2.md
- https://docs.polymarket.us/fees.md
- https://docs.polymarket.us/changelog.md
- https://docs.polymarket.us/learn/trading/access-and-limits/trading-hours.md
- https://docs.polymarket.us/learn/trading/access-and-limits/trading-limits.md
- https://docs.polymarket.us/learn/trading/access-and-limits/trading-restrictions.md
- https://docs.polymarket.us/trader-guide/onboarding.md
- https://docs.polymarket.us/learn/faq/api.md
- Public official endpoints (unauthenticated GET): https://gateway.polymarket.us/v2/leagues (offsets 0, 50, 100), https://gateway.polymarket.us/v2/leagues/epl/events, https://gateway.polymarket.us/v2/leagues/nba/events, https://gateway.polymarket.us/v1/markets, https://gamma-api.polymarket.com/events/slug/epl-cov-ips-2026-12-01
