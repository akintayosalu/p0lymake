# CLOB market WebSocket

Endpoint: `wss://ws-subscriptions-clob.polymarket.com/ws/market` (public, no auth). Checked 2026-11-27. All content below comes from official docs; the connection itself was not opened.

## Answer (verified from official docs)

### Subscribe
First frame after connecting, with token IDs (the `clobTokenIds` from Gamma):
```json
{"assets_ids": ["<asset_id>"], "type": "market"}
```
Optional flags on this frame:
- `"initial_dump": false` skips the initial `book` snapshots.
- `"custom_feature_enabled": true` adds `best_bid_ask`, `new_market`, `market_resolved`.
Note the key is `assets_ids` (plural "assets"), a known quirk.

Change the set on an open connection:
```json
{"assets_ids": ["<new_asset_id>"], "operation": "subscribe"}
{"assets_ids": ["<old_asset_id>"], "operation": "unsubscribe"}
```
A `subscribe` operation always sends a `book` snapshot for each added ID, even if `initial_dump` was false.

### Heartbeat
Application-level. Client sends text frame `PING` every 10 seconds; server replies `PONG`.

### Message types
Every message has `event_type`. All numbers are strings; `timestamp` is a string of Unix milliseconds.
- `book`: full snapshot (`market`, `asset_id`, `timestamp`, `hash`, `bids[]`, `asks[]` with `{price,size}`). Sent on subscribe and (per general knowledge, unverified here) after trades.
- `price_change`: one message carries `price_changes[]`, each `{asset_id, price, size, side, hash, best_bid, best_ask}`. `size` is the new total size at that price level (inference from the example; docs read did not define it). Size 0 would mean level removed (unverified).
- `last_trade_price`: `{market, asset_id, price, size, fee_rate_bps, side, timestamp, transaction_hash}`.
- `tick_size_change`: `{market, asset_id, old_tick_size, new_tick_size, timestamp}`.
- With `custom_feature_enabled`: `best_bid_ask` (`best_bid, best_ask, spread`), `new_market` (`id, question, market, slug, assets_ids, outcomes`), `market_resolved` (`id, market, assets_ids, winning_asset_id, winning_outcome`).

### Wallet addresses in trades
`last_trade_price` has NO wallet address. Its only trade identifier is `transaction_hash`. `book` and `price_change` have none either.
Wallet-level trades come from the Data API: `GET https://data-api.polymarket.com/v2/trades?condition=<conditionId>&limit=N`, returning `data[]` rows with `proxy_wallet, side, token_id, condition_id, size, price, timestamp, transaction_hash, title, outcome` and `pagination {limit, offset, has_more, next_cursor}`, newest first. The docs show no wallet filter on the raw v2 endpoint (the Python SDK `list_trades(user=address, full_history=True)` does filter by user). `transaction_hash` is the join key between the WebSocket trade and the Data API row. Rate limit `/v2/trades` 300 / 10s (v1 `/trades` 200 / 10s). Details of the Data API belong in a separate note (not yet researched).
Alternative (unverified): on-chain OrderFilled events, which expose maker/taker addresses.

### Limits and reconnect
- Tokens per connection, connections per client, message rate: NOT stated in the docs read. The rate-limits page lists no WebSocket limits.
- Reconnect behaviour: not documented in what I read. A reconnect needs a new opening frame, which gives fresh `book` snapshots (unless `initial_dump:false`). Plan to resubscribe all IDs and rebuild books from snapshots (design inference).
- Separate Live Data channel mention: "64 active (channel, filter) subscriptions" per connection; that applies to a different feed, not this one.

### Related feed (for completeness)
Sports WebSocket `wss://sports-api.polymarket.com/ws` (AsyncAPI at https://docs.polymarket.com/asyncapi-sports.json): no subscribe frame, streams all games. Server sends text `ping` every 5 s; client must reply `pong` within 10 s. Messages have no envelope. Needs its own note.

## Example payloads (doc-sourced)

```json
{"event_type":"book","market":"0x747dc809fb79e1b05be09c42d6179459a58de2ef3e40f02484a4e1260f741f75","asset_id":"107505882767731489358349912513945399560393482969656700824895970500493757150417","timestamp":"1782753357257","hash":"0xabc123…","bids":[{"price":"0.08","size":"33343.4"},{"price":"0.09","size":"163939.58"}],"asks":[{"price":"0.99","size":"218442.27"},{"price":"0.98","size":"13229.55"}]}
```
```json
{"event_type":"price_change","market":"0x747d…1f75","price_changes":[{"asset_id":"1075…0417","price":"0.08","size":"33343.4","side":"BUY","hash":"56621a121a47ed9333273e21c83b660cff37ae50","best_bid":"0.08","best_ask":"0.09"}],"timestamp":"1782753357257"}
```
```json
{"event_type":"last_trade_price","market":"0x747d…1f75","asset_id":"1075…0417","price":"0.08","size":"219.217767","fee_rate_bps":"0","side":"SELL","timestamp":"1782753357257","transaction_hash":"0xeeefff…"}
```
```json
{"event_type":"tick_size_change","market":"0x747d…1f75","asset_id":"1075…0417","old_tick_size":"0.01","new_tick_size":"0.001","timestamp":"1782753357257"}
```
```json
{"event_type":"best_bid_ask","market":"0x747d…1f75","asset_id":"1075…0417","best_bid":"0.08","best_ask":"0.09","spread":"0.01","timestamp":"1782753357257"}
```
```json
{"event_type":"new_market","id":"123456","question":"Will the US confirm that aliens exist before 2027?","market":"0x747d…1f75","slug":"will-the-us-confirm-that-aliens-exist-before-2027","assets_ids":["1075…0417","7305…2392"],"outcomes":["Yes","No"],"timestamp":"1782753357257"}
```
```json
{"event_type":"market_resolved","id":"123456","market":"0x747d…1f75","assets_ids":["1075…0417","7305…2392"],"winning_asset_id":"1075…0417","winning_outcome":"Yes","timestamp":"1782753357257"}
```
IDs shortened with "…" here; the docs' payloads are full length. These are doc examples, not captured live frames.

## Unknowns
- Max asset IDs per connection / per subscribe frame, max connections per IP, and server-side rate limits.
- Reconnect/idle-timeout behaviour, close codes, and whether the server drops a client that skips PING.
- Whether the first reply to the subscribe frame is an array of `book` messages or separate messages (the docs show single objects; real feeds have been seen to batch arrays, unverified). Parse both.
- Whether `book` is re-sent mid-stream; semantics of `price_change.size` = 0.
- Whether a Data API `/v2/trades` wallet/user filter exists in the raw API.
- No live frames captured (would need opening a WebSocket; not done).

## Sources (checked 2026-11-27)
- https://docs.polymarket.com/market-data/websocket/market-channel
- https://docs.polymarket.com/market-data/websocket/sports.md
- https://docs.polymarket.com/asyncapi-sports.json
- https://docs.polymarket.com/api-reference/rate-limits.md
- https://docs.polymarket.com/market-data/public-analytics.md
- https://docs.polymarket.com/_llms/en/api-reference/predictions.txt

## Observed 2026-11-30 (operator's `spike_game.py` run, `data/spike/game-nfl-car-tb-2026-12-01-20261130T023953Z/`)
- **The two outcome books of a binary market mirror each other.** The Panthers bid at 0.36 x 96,578 equals the Buccaneers ask at 0.64 x 96,578, and the same holds at every level. Buying outcome A at p is selling outcome B at 1 - p. One token's book carries the whole market. Flow on the two tokens is the same bet seen from opposite sides, so signals must combine it.
- **Liquidity is concentrated.** Of the 56 open main-line markets for that NFL game, about 35 had $0 to $100 volume. Nearly all volume sat in the moneyline and about 4 spreads near the line. This bears on market-data subscription scope (discovery plan CF12).
- `secondsDelay` was 1 on every main-line market of that NFL game, before kickoff.
