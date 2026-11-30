# Gamma: finding soccer, NBA and NFL markets

Base URL: `https://gamma-api.polymarket.com` (public, no auth). Checked 2026-11-27.
Caveat: pages were read through a summarising fetcher, so field lists are as reported by it. Re-verify against the OpenAPI spec before hard-coding.

## Answer (verified from official docs / live responses)

### Endpoints
- `GET /sports`: list of sports/leagues with tag IDs. No params. Live response is large (~158 KB).
- `GET /sports/market-types`: market types (moneyline, spreads, totals).
- `GET /teams` (e.g. `league=nba`).
- `GET /tags`, `GET /tags/slug/{slug}`, `GET /tags/slug/{slug}/related-tags`.
- `GET /events/keyset`, `GET /markets/keyset`: cursor-paginated listing (what the docs now recommend).
- `GET /events`, `GET /markets`: older `limit`/`offset` listing, still in the OpenAPI spec.
- `GET /events/{id}`, `GET /events/slug/{slug}`, `GET /markets/{id}`, `GET /markets/slug/{slug}`.
- `GET /public-search?q=...`.

### Sports discovery
`/sports` row shape: `id, sport, name, image, resolution, ordering, tags, primaryTagId, series, createdAt`.
`tags` is a comma-separated string of tag IDs. `series` is a series ID string.

League tag IDs seen in the live `/sports` response on 2026-11-27 (list was only partly read, so it is not complete):

| sport code | name | primaryTagId | series | tags |
|---|---|---|---|---|
| nba | NBA | 745 | 10345 | 1,745,100639 |
| nfl | NFL | 450 | 12185 | 1,450,100639 |
| epl | Premier League | 306 | 10188 | 1,82,306,100639,100350 |
| ucl | UEFA Champions League | 1234 | 10204 | 1,100977,100639,1234,100350 |
| mls | MLS | 100100 | 10189 | 1,100639,100350,100100 |
| sea | Serie A | 100618 | 10203 | 1,100639,101962,100350,100618 |
| uel | UEFA Europa League | 101787 | n/a | 1,100639,101787,100350 |
| lal | LaLiga | 780 | n/a | |
| bun | Bundesliga | 1494 | n/a | |
| fl1 | Ligue 1 | 102070 | n/a | |
| ere, mex, lec, col, usc, por, spl, ukr1, scop | other soccer | see live `/sports` | | |

Generic tags: `1` and `100639` appear on every sport row seen (meaning not confirmed). `100350` appears on soccer rows, so it looks like a "soccer" tag (inference).

Recommended discovery: call `/sports` once, pick leagues by `sport` code, then list events per league with `tag_id=<primaryTagId>`.
Companion events for one game (more markets, props): take the main event's `gameId`, then `GET /events/keyset?game_id=<gameId>`. Companion slugs add suffixes like `-more-markets`.

### Filters
`/events/keyset` params (from OpenAPI): `limit, order, ascending, after_cursor, id, slug, closed, live, featured, cyom, title_search, liquidity_min/max, volume_min/max, start_date_min/max, end_date_min/max, start_time_min/max, tag_id, tag_slug, exclude_tag_id, related_tags, tag_match, series_id, game_id, event_date, event_week, featured_order, recurrence, created_by, parent_event_id, include_children, partner_slug, include_chat, include_template, include_best_lines, locale`.
`/markets/keyset` params: `limit, order, ascending, after_cursor, id, slug, closed, decimalized, clob_token_ids, condition_ids, question_ids, liquidity_num_min/max, volume_num_min/max, start_date_min/max, end_date_min/max, tag_id, tag_match, related_tags, cyom, rfq_enabled, uma_resolution_status, game_id, sports_market_types, include_tag, locale` (docs page also lists `resolution_status`, `version`, `request_ids`, `onchain_event_ids`).
- `closed`: omitted or `false` gives open; `true` gives closed; `any` gives both. On markets, `closed=any` needs an identifier filter or returns 422.
- `version`: `v1` (CTF, default) or `v2` (Polymarket Protocol V2). Repeat the param to include both. Easy to miss v2 markets if you omit it (inference from docs wording).
- Each identifier filter takes at most 100 values.
- `/events` and `/markets` (legacy) additionally have `active`, `archived`, `offset`.

### Pagination
- Keyset: response carries `next_cursor`; pass it as `after_cursor`. `offset` is rejected with HTTP 422 on keyset endpoints.
- **Settled 2026-11-29 from the spike capture (`data/spike/20261129T201328Z/`, curated in `tests/fixtures/gamma/`):** the keyset envelope is `{"events": [...], "next_cursor": "<opaque string>"}`. On the last page the `next_cursor` key is absent, and an empty listing is `{"events":[]}`. `game_id` listings carry no `next_cursor`. Treat absent, `null` and `""` as "no more pages".
- Legacy endpoints use `limit` + `offset`.

### CLOB token IDs and outcomes
Market fields (strings holding JSON, so they need a second `json.loads`):
- `clobTokenIds`: `"[\"<yesTokenId>\", \"<noTokenId>\"]"`
- `outcomes`: `"[\"Yes\", \"No\"]"` (for sports moneyline, outcome names are expected to be team names; not confirmed in a captured sample)
- `outcomePrices`: `"[\"0.0115\", \"0.9885\"]"`
- Index i of `outcomes`, `outcomePrices` and `clobTokenIds` line up (per the data-model docs: each outcome has its own ID).
- `conditionId` (0x hex) is the `market` field in WebSocket messages and the `condition_id` in the Data API.

### Time, volume, liquidity, status fields
Market (OpenAPI + live sample): `gameStartTime` (string, nullable), `startDate`, `endDate` (date-time), `endDateIso`, `startDateIso`, `liquidity` (string), `liquidityNum`, `liquidityClob`, `volume` (string), `volumeNum`, `volumeClob`, `volume24hr`, `volume1wk`, `volume1mo`, `volume1yr`, `active`, `closed`, `archived`, `acceptingOrders`, `acceptingOrdersTimestamp`, `enableOrderBook`, `umaResolutionStatus` / `umaResolutionStatuses`, `gameId`, `sportsMarketType`, `orderPriceMinTickSize`, `orderMinSize`, `negRisk`, `bestBid`, `bestAsk`, `lastTradePrice`, `spread`, `clearBookOnStart`, `feesEnabled`, `feeType`, `feeSchedule`, `version`.
Event: `startDate`, `endDate`, `liquidity` and `volume` (numbers), `closed`, `active`, `liquidityClob`, `openInterest`, `markets[]`, `tags[]`.
- Kickoff: the field intended for it is Market `gameStartTime`. Event objects do not define it in the schema. Do NOT use Event `startDate` as kickoff: in the live NBA game sample, `startDate` was 2026-11-13 (listing creation) while `endDate` was 2026-11-28T01:30Z.
- `sportsMarketType` is Market-level. **Correction 2026-11-29 (from the spike capture `data/spike/20261129T201328Z/`):** `gameId` is in practice on the **Event**, as a JSON integer (161 events), and is shared by a game's main and companion events. Market-level `gameId` was null on 14,362 of 14,365 markets. 46 events had none, mostly `-total-corners` props. Use the event's `gameId`, not the market's.
- Resolution: `closed=true`, `umaResolutionStatus`, or `resolution_status` filter (`inactive|active|resolved`, v2 markets only). `outcomePrices` collapsing to 0/1 is a common signal but not documented here.
- WebSocket `market_resolved` (needs `custom_feature_enabled`) also announces resolution.

### Rate limits (official rate-limits page, IP-based via Cloudflare; excess requests are delayed, not rejected)
Gamma: general 4,000 / 10s; `/events` 500 / 10s; `/markets` 300 / 10s; `/markets`+`/events` listing combined 900 / 10s; `/tags` 200 / 10s; `/public-search` 350 / 10s; `/comments` 200 / 10s.
Not stated whether keyset endpoints share the `/events` and `/markets` buckets.
A discovery poll every 30 to 60 s is far below these.

## Example payloads

`/sports` row (real, 2026-11-27):
```json
{"id":630,"sport":"ufl","name":"UFL","image":"https://polymarket-upload.s3.us-east-2.amazonaws.com/league-icons/ufl.png","resolution":"https://www.theufl.com/","ordering":"away","tags":"1,100639,1186,105925","primaryTagId":105925,"series":"12553","createdAt":"2026-08-07T21:41:19.879539Z"}
```

Event, from `GET /events/keyset?tag_id=745&closed=false&limit=1` (real, 2026-11-27; description truncated by fetcher; a futures market, not a game; markets trimmed to key fields):
```json
{
  "events": [{
    "id": "478277", "slug": "nba-2027-champion", "title": "NBA: 2027 Champion",
    "startDate": "2026-05-13T20:07:53.605766Z", "endDate": "2027-07-01T03:59:00Z",
    "active": true, "closed": false, "archived": false,
    "liquidity": 10082118.46299, "volume": 42739098.460361, "openInterest": 1223255.02,
    "enableOrderBook": true, "negRisk": true,
    "markets": [{
      "id": "2243296",
      "question": "Will Atlanta Hawks win the 2027 NBA Finals?",
      "conditionId": "0x6a9ac156f2eee27c3c36e94c88c7384ed4201f58f2c9d1686df3012cfb97f9cc",
      "slug": "will-atlanta-hawks-win-the-2027-nba-finals",
      "outcomes": "[\"Yes\", \"No\"]",
      "outcomePrices": "[\"0.0115\", \"0.9885\"]",
      "clobTokenIds": "[\"66978283296201729156011778181685232128845704002364165961550702560777069065938\", \"53740243536528684702793012157848138286775243712655602201758957636071953867495\"]",
      "liquidity": "186869.14618", "liquidityNum": 186869.14618,
      "volume": "1529243.2270379995", "volumeNum": 1529243.2270379995,
      "active": true, "closed": false, "acceptingOrders": true,
      "orderPriceMinTickSize": 0.001, "orderMinSize": 5,
      "bestBid": 0.011, "bestAsk": 0.012, "lastTradePrice": 0.011,
      "clearBookOnStart": true, "feesEnabled": true, "feeType": "sports_fees_v3",
      "feeSchedule": {"exponent": 1, "rate": 0.05, "takerOnly": true, "rebateRate": 0.15},
      "umaResolutionStatuses": "[]", "version": "v1"
    }]
  }]
}
```

Event for an NBA game (real, 2026-11-27, top-level only; the fetcher dropped `description` and `markets`):
```json
{"id":"1377580","ticker":"nba-mem-min-2026-11-27","slug":"nba-mem-min-2026-11-27","title":"Grizzlies vs. Timberwolves","startDate":"2026-11-13T06:59:34Z","endDate":"2026-11-28T01:30:00Z","active":true,"closed":false,"liquidity":1190095.16305,"volume":1981593.9934589998,"enableOrderBook":true,"negRisk":false}
```
Game slug pattern seen: `nba-<away>-<home>-YYYY-MM-DD` (one sample only; the sports WebSocket also keys on slug per its AsyncAPI spec).

## Unknowns
- ~~No captured sample of a game market~~: settled 2026-11-29 (see `tests/fixtures/gamma/README.md`). `gameStartTime` is `"YYYY-MM-DD HH:MM:SS+00"` (UTC, space separator, `+00` offset) on every game market. `gameId` is on the event (see Fields above).
- ~~Exact keyset response envelope and `next_cursor` format~~: settled 2026-11-29 (see Pagination).
- Whether `order` accepts `start_time`; a guessed `order=start_time` request returned 422. Valid `order` values are undocumented in what I read.
- Whether `live=true` on events/keyset really means in-play (an `live=true` call returned a game ending next day, so it may just mean a live-tradable listing; unconfirmed).
- ~~Event-level `gameId` / `startTime` fields~~: settled 2026-11-29. The capture shows event-level `gameId` (integer) and `startTime`, plus live state fields `live`, `ended`, `period`, `elapsed` and `score`.
- Full `/sports` list (NBA/NFL/EPL rows read from a second page of a truncated response). La Liga's code was `lal`, not `laliga`.
- Meaning of tags `1`, `100639`, `100350`.
- Whether moneyline `outcomes` are team names.

## Sources (all checked 2026-11-27)
- https://docs.polymarket.com/market-data/discover-markets.md
- https://docs.polymarket.com/api-spec/gamma-openapi.yaml
- https://docs.polymarket.com/api-reference/rate-limits.md
- https://docs.polymarket.com/market-data/overview
- https://docs.polymarket.com/llms.txt
- https://gamma-api.polymarket.com/sports (live)
- https://gamma-api.polymarket.com/events/keyset?tag_id=745&closed=false&limit=1 (live)
- https://gamma-api.polymarket.com/events/keyset?tag_id=745&closed=false&limit=1&live=true (live)
