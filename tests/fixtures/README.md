# Recorded API responses and event streams for offline tests. Note the source of each fixture.

## events/golden/ (phase 1 foundation, S6)
Synthetic, one canonical event per file (no recorded API data). Shapes follow
`docs/polymarket/lifecycle-and-ws-sequencing.md` (epoch-ms timestamps, bids ascending and asks
descending) and `docs/polymarket/clob-market-websocket.md`. Each file is the exact output of
`dump_event` (sorted keys, compact separators, nulls kept, fixed-width ISO UTC datetimes) plus a trailing
newline. Datetimes always carry six-digit microseconds and a `+00:00` suffix, e.g.
`2026-11-27T12:00:00.000000+00:00`, never `12:00:00+00:00`. Fixed `event_id = UUID(int=n)` and
`ts = 2026-11-27T12:00:00.000000+00:00`. (Verbatim `raw` strings are API payloads and are left as recorded.)

## events/golden/feed.status.*.json and book.tick_size_changed.json (market-data plan S1)
Synthetic, same canonical format as above (`dump_event` output plus trailing newline), `event_id = UUID(int=11..15)`,
`ts = 2026-11-27T12:00:00.000000+00:00`. `feed.status` files cover started, connected (`tokA`, `tokB`),
resync_requested (`backpressure`) and disconnected (`server_close`, detail `1006`), all with `run_id = UUID(int=100)`.
The tick-size `raw` follows the `tick_size_change` message seen in the spike capture (W-TYPES); field names are
from `docs/polymarket/clob-market-websocket.md`, values are invented.

## events/phase1_sample_stream.jsonl (phase 1 foundation, S16 criterion 6)
Synthetic (no recorded API data): 33 events for one made-up soccer market (`m1`, tokens `tokA` and
`tokB`), one canonical `dump_event` line per event, in publish order. `event_id = UUID(int=n)` by publish
position, except one deliberate swap: the two equal-`ts` trades at lines 18 and 28 carry the ids of
each other, so their ids are in reverse of publish order and a store that tie-breaks by `event_id`
fails the replay tests.
Shapes follow `docs/polymarket/lifecycle-and-ws-sequencing.md`. Each `raw` is a minimal realistic payload
built from the doc examples in `docs/polymarket/clob-market-websocket.md` and
`docs/polymarket/gamma-sports-markets.md`, with values matching the parsed fields of the same event:
- trades: `event_type:"last_trade_price"` with `market`, `asset_id`, `price`, `size`, `fee_rate_bps`, `side`
  (omitted for a side-less trade) and `timestamp` (equal to `source_ts` in ms). No `transaction_hash`,
  because the parsed `tx_hash` is `null`.
- `market.discovered`: Gamma-like market JSON with stringified `clobTokenIds` and `outcomes`, and
  `gameStartTime` as `2026-11-27 20:00:00+00`. Lifecycle `raw` strings remain invented stand-ins.
Trade `source_ts` is `ts` minus 250 ms.
Sequence: discovered, lifecycle discovered, watching, kickoff moved (watching to watching),
entry_window, then 8 trades, two pairs of events with equal `ts`, one deliberately out-of-order `ts` (a trade
stamped earlier than its predecessors), in_play just after the moved kickoff (20:30:05), and a
resolved-normal lifecycle event with winner `tokA`. The 18 legacy book lines were removed in book-storage E2 (15 events remain). Every line round-trips:
`dump_event(parse_event(line)) == line`.

## events/golden/market.lifecycle_changed.kickoff_unknown.json (discovery plan S1, OD8)
Synthetic. `entry_window` to `watching` with `previous_game_start_at` set and `new_game_start_at` null
(kickoff became unknown). Same canonical format and fixed `ts` as the other golden files; `event_id = UUID(int=10)` (ids 1 to 9 are taken by the other golden files).
Note: the `MarketInfo` fields added in S1 (`league`, `game_id`, `sports_market_type`, `protocol_version`) are dumped
as `null`, so `market.discovered.json` and the `market.discovered` line of `phase1_sample_stream.jsonl` were
regenerated in S1 with `dump_event`. The lifecycle golden files are unaffected.

## gamma/ (phase 1 discovery, S2)
Real Gamma responses curated from spike run `20261129T201328Z`. See `gamma/README.md` for provenance, trims and the settled-facts table.

## clob_ws/ (market-data plan S2)
Real CLOB WebSocket frames curated from the operator's spike captures (`data/spike/`, git-ignored). Provenance, slices,
measurements and the facts table are in `clob_ws/README.md`, which `tests/marketdata/test_clob_ws_fixtures.py` checks.

## events/golden/book.band_snapshot.json, book.band_delta.json (book-storage plan E1)
Hand-built from `docs/plans/phase1-book-storage.md` section 2.2 and the section 4 worked example (snapshot: the
"before" book at `local_seq` 41; delta: frame 2, `local_seq` 43, with one entered level). Same canonical format and
fixed `ts` as the other golden files. Unlike the other goldens, `event_id` is **derived**
(`uuid5(BAND_NS, "tokA:<run_id>:<local_seq>")`, BS5) with `BAND_NS = uuid5(NAMESPACE_DNS, "band.polymake")`, pinned by
`tests/events/test_book_band.py`; `run_id = UUID(int=100)`. `market.discovered.json` gained `"neg_risk":true` and the
`market.discovered` line of `phase1_sample_stream.jsonl` gained `"neg_risk":null` (BS24).

## Synthetic NEX-shaped frames (book-storage plan M4, exception to the fixture rule)
`nex_session.jsonl` (plan step F1, the operator's post-cutover capture) now exists in `clob_ws/` (see its README). `nex_resync.jsonl` is deferred to the first live run. The M4 tests
(`tests/marketdata/test_nex_frames.py`, `test_map_inputs.py`) build NEX-shaped frames in test code: a real old-engine frame
from `clob_ws/` (the two-entry `price_change` of `tick_size_change.jsonl` line 1, the `game_nfl_car_tb_initial_dump.jsonl`
book array, `session_nba_ml.jsonl`) with `epoch` (string UUID) and `seq` (int) added to the `book` and to each
`price_changes[]` entry. One counter per market is shared by both tokens (a change and its mirror carry the same `seq`), and
subscribe-reply books carry neither key. The shape comes from `docs/polymarket/clob-ws-book-storage-rq.md` (F11, NEX sequencing
page). These tests switch to F1's frames before I1.

## events/golden/wallet.trade_seen.json, signal.smart_flow.json, strategy.order_intent.json, execution.order_filled.json, execution.order_rejected.json (phase 3 plan C1)
Synthetic, built with `dump_event` (same canonical format, trailing newline). The two fills are copies of the
`wallet.trades_fetched.json` row with price and size overridden (`1000 @ 0.46`, `1000 @ 0.48`); `ts = seen_at` is the
trade's `at` plus 170 s. `event_id = UUID(int=0x20..0x24)` in that file order, each chained to the previous by
`causation_id` (the fill and the rejection both point at the intent). Values follow the rules: the signal is
`follow@1` (`strength = size × vwap = 2000 × 0.47 = 940.00`), the intent is `fixed@1` (limit 0.50, size 200.00,
`exit_at` = kickoff 04:00 − 2 min), and the fill's `requested_size` is the intent's size.

## prices/ (strategies-explorer plan step L1)
Recorded 2026-12-24 with public, unauthenticated requests (generic User-Agent `polymake/0`).
- `gamma_markets.json`: `GET https://gamma-api.polymarket.com/markets` with repeated `condition_ids` (one resolved EPL
  moneyline from `gamma/closed_epl.json` and the open Paul vs. Doumbé market) and `closed=any`, plus the open
  "Liberty vs. New Mexico" market from a `closed=false` listing. Each market is trimmed to its price and status fields.
  Verified: repeated `condition_ids` returns both open and closed markets; the resolved market has no
  `resolutionStatus` but `umaResolutionStatus: "resolved"`, keeps `active: true` and a frozen `bestBid` 0.999; the
  Liberty market has no `bestBid`.
- `clob_midpoints.json`: `POST https://clob.polymarket.com/midpoints` for both Paul tokens and the resolved EPL token
  0. Verified: HTTP 200, and the resolved token is left out of the reply (not an error).
