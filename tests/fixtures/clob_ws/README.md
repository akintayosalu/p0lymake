# CLOB WebSocket fixtures

Curated for market-data plan step S2 (`docs/plans/phase1-marketdata.md`, sections 4.1 and 4.2) from the operator's spike captures.
They are real frames from the public CLOB market channel (no auth, W-AUTH; no headers or credentials are in the source or here).
`tests/marketdata/test_clob_ws_fixtures.py` checks these files and this README. The README is the fixture manifest: its files table and facts table are parsed by
that test, so keep the column layout.

## Provenance

| Capture id | What | Run (UTC) | Notes |
|---|---|---|---|
| `20261129T201328Z` | 15-minute capture, 120 tokens (60 markets, 2 tokens each, 21 games). `ws.jsonl` has 365,967 lines: 365,870 `recv`, 90 `sent`, 7 `event` | 2026-11-29T20:13:28Z to 2026-11-29T20:28:49Z (manifest `started_at` and `finished_at`) | Conn 1 opened 20:13:40.322Z and was closed by the client at 20:21:19.905Z (source line 189848). Then `reconnect_test`, conn 2 opened 20:21:20.375Z and closed 20:28:49.933Z (source line 365967). Conn 1 sent the opening subscribe (60 tokens, line 3) and a mid-stream `operation: subscribe` for 60 more (line 9484). Conn 2 re-subscribed all 120 (line 189852). `custom_feature_enabled` was `true` on every opening frame. |
| `game-nfl-car-tb-2026-12-01-20261130T023953Z` | single-game capture of the operator's NFL game (Panthers vs. Buccaneers, 2026-12-01), 2 lines | 2026-11-30T02:39:54Z | One `sent` subscribe (2 tokens, no `custom_feature_enabled`) and its initial-dump array. The source lines have no `conn` key; it is set to 1 here. |

Not used: `20261129T200357Z` (failed run, SSL errors only), `samples.json`, `report.md` (read only for cross-checks), and every line of the two
`ws.jsonl` files that is not listed in the files table below. The captures live in `data/spike/<capture id>/`, which is git-ignored. Tests never read it.

Source line numbers are 1-based line numbers of the source `ws.jsonl`.

## Curation rules (as applied)

- Every kept line is one source line. For `20261129T201328Z` the source wrapper is already compact JSON with keys in the order `recv_ns, conn, dir, data`,
  so lines are copied byte for byte. `recv_ns` and order are unchanged. `data` is never edited, except for the array trim below.
- Choosing lines. A curated file is one or more windows of source lines, filtered to the chosen markets. Every `sent` line, every `event` line and every
  `PONG` frame in a window is kept. Other frames are kept only when their `market` is a chosen market. Where a file has several windows (`drift_cases`, `snapshot_check`),
  the kept lines are merged in source order.
- Trimming array frames (W-ARRAY). An array frame is cut to the elements of the chosen markets. Each element is a verbatim substring of the source `data`.
  The new `data` is `"[" + ",".join(elements) + "]"`. Two consequences: the frame no longer matches the wire, and it has **no trailing newline**, while the real
  array frames end with `]` followed by a newline character (see W-ARRAYSHAPE). An array frame with no element of a chosen market is dropped. Where a trim happened, the
  trimming column says so. Tests that need exact bytes use the untrimmed file and the single-object frames only.
- The game capture's two lines were re-written with the keys `recv_ns, conn, dir, data` (`conn` = 1). The `data` strings are the source strings.
- Size. Each file is at most 1.5 MB (the test enforces 1,500,000 bytes).
- No script is kept in the repo. The files were cut by a one-off read-only script outside the repo.

## Files

Columns: source window is the list of source line ranges the selection came from; kept lines is the first and last source line actually kept; lines and
bytes describe the curated file; conns are the connection numbers in it; first and last recv are `recv_ns` as ISO UTC (microseconds; `recv_ns` is in nanoseconds).

| file | source run | source window | kept lines | lines | bytes | conns | first recv (UTC) | last recv (UTC) | trimming |
|---|---|---|---|---|---|---|---|---|---|
| `session_nba_ml.jsonl` | 20261129T201328Z | 3-189847 | 3-189379 | 1497 | 1217471 | 1 | 2026-11-29T20:13:40.322762Z | 2026-11-29T20:21:09.069921Z | array frame at source line 4 trimmed from 60 to 2 elements |
| `reconnect.jsonl` | 20261129T201328Z | 189700-195100 | 189848-195098 | 28 | 32815 | 1,2 | 2026-11-29T20:21:19.905923Z | 2026-11-29T20:21:30.777671Z | array frame at source line 189853 trimmed from 120 to 2 elements |
| `midstream_subscribe.jsonl` | 20261129T201328Z | 9480-9700 | 9482-9697 | 40 | 42561 | 1 | 2026-11-29T20:14:10.327108Z | 2026-11-29T20:14:11.278302Z | array frame at source line 9495 trimmed from 60 to 2 elements |
| `tick_size_change.jsonl` | 20261129T201328Z | 159735-160300, 159780 | 159780-160220 | 11 | 6666 | 1 | 2026-11-29T20:20:03.329211Z | 2026-11-29T20:20:03.925873Z | none (no array frames in the window); source line 159780 is kept as an extra line of another market |
| `drift_cases.jsonl` | 20261129T201328Z | 4-230, 4-297, 23444-23448, 108004-108016, 338748-338756, 242772-242873, 9495-189853 | 4-338756 | 241 | 163885 | 1,2 | 2026-11-29T20:13:40.788608Z | 2026-11-29T20:27:21.668493Z | array frames at source lines 4 (60 to 4 elements), 9495 (60 to 2) and 189853 (120 to 2) trimmed |
| `snapshot_check.jsonl` | 20261129T201328Z | 56195-57020, 149628-149849 | 56195-149849 | 19 | 28806 | 1 | 2026-11-29T20:15:41.332450Z | 2026-11-29T20:19:49.470657Z | none (no array frames in the windows) |
| `custom_feature.jsonl` | 20261129T201328Z | 64, 71, 160, 211445, 301091 | 64-301091 | 5 | 4231 | 1,2 | 2026-11-29T20:13:41.336100Z | 2026-11-29T20:25:37.941422Z | none (single lines, no windows) |
| `game_nfl_car_tb_initial_dump.jsonl` | game-nfl-car-tb-2026-12-01-20261130T023953Z | 1-2 | 1-2 | 2 | 6411 | 1 | 2026-11-30T02:39:54.496824Z | 2026-11-30T02:39:54.596471Z | none (untrimmed); `conn` added as 1 and the wrapper re-written compactly, `data` strings are the source strings |

Notes per file:

- `session_nba_ml.jsonl`: all of conn 1 from the opening frame (line 3) to the last line before `closed_by_client`, for the Heat vs. Cavaliers moneyline.
  The plan said about 2,000 lines. The whole of conn 1 is 1,497 lines (1,332 `price_change`, 48 `book` snapshots, 24 `last_trade_price`, 2 `best_bid_ask`, the trimmed opening
  array, the opening and mid-stream `sent` frames, and the `PING`/`PONG` pairs) and 1.2 MB, so it was kept whole.
  The mid-stream array reply (line 9495) is dropped, because it has no element for this market (it only adds other tokens). The `sent` line 9484 is kept.
- `reconnect.jsonl`: **`session_nba_ml.jsonl` (source 3-189379) followed by `reconnect.jsonl` is one contiguous conn-1 to conn-2 sequence** for this market (nothing of the market is missing between source line 189,379 and the conn-2 events). Replay attempt 1 as `session_nba_ml.jsonl` and attempt 2 as the conn-2 part of `reconnect.jsonl`. The plan said about lines 189,700 to 190,400. That window has only 1 `price_change` frame of this market on conn 2, and the plan asks for 20, so
  the window runs to line 195,100 (the 20th conn-2 `price_change` of the market is at 195,098). The market has no frame in lines 189,700 to 189,847, so the file starts at the
  `closed_by_client` event (189,848). Order: `closed_by_client` (189,848), `reconnect_test` (189,849), conn 2 `connecting` (189,850) and `open` (189,851), the opening `sent` frame (189,852, all 120 tokens),
  the array reply (189,853, trimmed to this market's 2 tokens), then conn 2 frames.
- `midstream_subscribe.jsonl`: source lines 9,480 to 9,700. The `sent` frame at 9,484 is `{"assets_ids": [...60 tokens...], "operation": "subscribe"}` (no `type`, no `custom_feature_enabled`) and is kept whole. Its reply is the array at 9,495 (60 elements, one per added token),
  trimmed to the two tokens of the Dortmund vs. Leverkusen draw market, which is among the added tokens. The frames of that market in the window follow (33 `price_change`, 2 unprompted `book`, 1 `last_trade_price`).
- `tick_size_change.jsonl`: the plan's window (159,735 to 159,836) holds only the four `tick_size_change` lines of this market (159,785 to 159,788: each of its two tokens twice) and none of its other frames, so the window was widened to 160,300 to take in
  all of the market's later `price_change` frames (6 of them, 159,848 to 160,220), which show the 0.001 prices that follow a tick change. The extra source line 159,780 is the `price_change` frame the plan asked for. It belongs to another market (`0x9e8167…`, which is not a ticked market) and is kept whole.
  The market's opening snapshot (inside the line-4 array) is not included.
- `drift_cases.jsonl`: segments, each from the last snapshot of the market's tokens before the episode to the episode's end (tables below). Each segment starts with a snapshot, so the base book is inside the file.
  The array at line 4 is trimmed to 4 elements (2 markets), line 9,495 to 2 (the Toulouse corners market), line 189,853 to 2 (same market). The segment 9495-189853 also keeps the `PING`/`PONG` pairs and the reconnect events in that range.
- `snapshot_check.jsonl`: two segments, each from a snapshot of one token to the next snapshot of the same token, with every frame of the market in between (the other token's frames included). Segment 1 is an exact reconstruction, segment 2 a non-exact one. See below.
- `custom_feature.jsonl`: five single lines, no windows. Line 71 is the `last_trade_price` of the same market as line 64 (`0x7a58bf72…`; price 0.65, size 10002, timestamp 1795983221375, a BUY), kept verbatim for S4 and S5 trade decoding. Line 301,091 is the shortest `new_market` frame in the capture (2,416 characters) and is a global frame for a crypto up/down market (`bnb-updown-5m-1796070300`), not one of the subscribed markets.
  Lines 64, 160 and 211,445 are `best_bid_ask`; line 71 is the trade. Line 64 is an ordinary one (0.64/0.65), 160 has a spread of 0.02, 211,445 is the empty-bid case, reported as `best_bid` `"0"` (see W-SENTINEL).
- `game_nfl_car_tb_initial_dump.jsonl`: both lines, untrimmed. The sent frame has `assets_ids` and `type: market` and no `custom_feature_enabled`. The array has 2 elements (the two tokens of the Panthers vs. Buccaneers moneyline) and ends with `]` and a newline.

## Chosen markets

Condition ids, token ids and questions are from `manifest.json` of `20261129T201328Z` (`tokens`). For the game capture they are from the dump (token ids, condition id) and the game's `event.json` (question). The markets of the three
`best_bid_ask` frames in `custom_feature.jsonl` are `0x7a58bf72…`, `0x8a1abf74…` and `0x2bdf0878…`. The `new_market` frame is a global one. Line 71 (`last_trade_price`) is for `0x7a58bf72…`.

| file | condition id | tokens | question |
|---|---|---|---|
| `session_nba_ml.jsonl` | `0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184` | `59490342765540652472651479540315795977047738195355152963363673935979337300804` (Heat); `63086340633867374166296916716767345159121388286341018941116828465599669741959` (Cavaliers) | Heat vs. Cavaliers (moneyline, nba-mia-cle-2026-11-29) |
| `reconnect.jsonl` | `0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184` | `59490342765540652472651479540315795977047738195355152963363673935979337300804` (Heat); `63086340633867374166296916716767345159121388286341018941116828465599669741959` (Cavaliers) | Heat vs. Cavaliers (moneyline, nba-mia-cle-2026-11-29) |
| `midstream_subscribe.jsonl` | `0xd6f11973e5bc6de4be0fb90aae54850d793e25b667b63e5464af8d0aa0ee7e89` | `51983426328698738666383468967845600826067476360743667817514665393029842482379` (Yes); `20173525141554431822080450124559154979536915762509118268339391525175744776290` (No) | Will BV Borussia 09 Dortmund vs. Bayer 04 Leverkusen end in a draw? (moneyline, bun-dor-b04-2026-11-29) |
| `tick_size_change.jsonl` | `0xaf3d9867e1de4088651760babba08d4dc9a119dd9d3bdfec79538e56c303250d` | `6270573028079045942054954077592444362976286307206176856205152355119320230059` (Over); `95948528752652559674013055290035455600465120034590562505246042926051993810166` (Under) | Toulouse FC vs. Stade Rennais FC 1901: 1st Half O/U 3.5 Total Corners (soccer_first_half_total_corners, fl1-tou-ren-2026-11-29-total-corners) |
| `drift_cases.jsonl` | `0x5c8475a259c49f5066c0ec17c007a13d59fccaa561081ecfc3eb070b11e85dba` | `14762264291608674249993279650189533798014555983955426766429732963584983548205` (Ravens); `98183207993075299737182540018638042710800649111854536341520948993430932399078` (Texans) | Spread: Ravens (-1.5) (spreads, nfl-bal-hou-2026-11-29) |
| `drift_cases.jsonl` | `0x8a1abf740692fc870bc5626c814494b0c2b44fa04a699010ceac85c4ffb33c22` | `18182767284196771961184897066597343158683889144250195459038993422770267818190` (Ravens); `98781524134567204324882281073151917363949382251400426771726420522806402996709` (Texans) | Spread: Ravens (-2.5) (spreads, nfl-bal-hou-2026-11-29) |
| `drift_cases.jsonl` | `0x44af95c871127be21c2a6879c7887001f43b8d6789a6a884ab91f0b4c172493a` | `85707502932316665257926047250475908015436839213639451335445166874059567321653` (Giants); `81972559078194208950810491300720422751495506986567898502959343590525311563496` (Colts) | Giants vs. Colts (moneyline, nfl-nyg-ind-2026-11-29) |
| `drift_cases.jsonl` | `0x2bdf08781c415b2cdb7b486588e42ed1ae26d63f1fb9982503bc142db5221d25` | `87465156766127693294388085696092648661561657336443802240085362293640919990992` (Yes); `62559931697790130440230183793193733391068101407628302349162708942419972055956` (No) | Will BV Borussia 09 Dortmund win on 2026-11-29? (moneyline, bun-dor-b04-2026-11-29) |
| `drift_cases.jsonl` | `0xe7cf13415873f774f03a52c1125d29bebe4023d750c145ac4f62b10af510b872` | `33678801969154878003190296564319238736095593651188085158434507652744413459026` (Saints); `57995913966064780356878694518345191679598979117506726544917397183999613331603` (Bengals) | Saints vs. Bengals (moneyline, nfl-no-cin-2026-11-29) |
| `drift_cases.jsonl` | `0xaf3d9867e1de4088651760babba08d4dc9a119dd9d3bdfec79538e56c303250d` | `6270573028079045942054954077592444362976286307206176856205152355119320230059` (Over); `95948528752652559674013055290035455600465120034590562505246042926051993810166` (Under) | Toulouse FC vs. Stade Rennais FC 1901: 1st Half O/U 3.5 Total Corners (soccer_first_half_total_corners, fl1-tou-ren-2026-11-29-total-corners) |
| `snapshot_check.jsonl` | `0x44af95c871127be21c2a6879c7887001f43b8d6789a6a884ab91f0b4c172493a` | `85707502932316665257926047250475908015436839213639451335445166874059567321653` (Giants); `81972559078194208950810491300720422751495506986567898502959343590525311563496` (Colts) | Giants vs. Colts (moneyline, nfl-nyg-ind-2026-11-29) |
| `snapshot_check.jsonl` | `0xab439ee176ba20c4223847b1652e163e706c2b27e41a0e7910bf048e31b3e110` | `28905955248207361532527910514886409095587733021941745027636953076679914830607` (Yes); `33094349853348993259332609223222512314493170095321944309858273055190695722062` (No) | Will Bayer 04 Leverkusen win on 2026-11-29? (moneyline, bun-dor-b04-2026-11-29) |
| `game_nfl_car_tb_initial_dump.jsonl` | `0xe5b053ad780524af3cb1789a70e5269db7cd9ecbe1f25b4d4f02bce3ed896bbc` | `85340161720019873838486164968554865535415648825540419709314361747889257815275` (Panthers); `62492720046684371288489378906002882649295479089399528005869449296940175108432` (Buccaneers) | Panthers vs. Buccaneers moneyline (moneyline, game nfl-car-tb-2026-12-01) |

## Drift episodes in `drift_cases.jsonl`

An episode is measured under the absolute reading (W-ABS) with the empty-side rule of W-SENTINEL. It starts at the first delta whose exchange `best_bid`/`best_ask` differ from the local book's best after the delta is applied
(a `Mismatch`, or a `Crossed` local book). It ends at the next delta that matches, or at the next snapshot of the token, whichever comes first. Durations are receive-time (`recv_ns`) differences in milliseconds. `ours` is the local best bid/ask after applying the trigger delta.

Real mismatches (sentinel-aware). All ended with a `Match` delta of the same token in the next frame. None ended with a snapshot.

| token (first 6 and last 4 digits) | start line | end line | end | duration ms | trigger | ours vs exchange | crossed |
|---|---|---|---|---|---|---|---|
| `981832…9078` | 229 | 230 | match | 0.177 | BUY 0.24 x 60 (the report's `BUY 0.24x60`) | 0.25/0.26 vs 0.24/0.26 | no |
| `147622…8205` | 229 | 230 | match | 0.177 | SELL 0.76 x 60 (the mirror token, same frame) | 0.74/0.75 vs 0.74/0.76 | no |
| `987815…6709` | 296 | 297 | match | 0.180 | BUY 0.25 x 70 (the report's `BUY 0.25x70`) | 0.26/0.28 vs 0.26/0.3 | no |
| `181827…8190` | 296 | 297 | match | 0.180 | SELL 0.75 x 70 (mirror) | 0.72/0.74 vs 0.7/0.74 | no |
| `857075…1653` | 23447 | 23448 | match | 0.207 | BUY 0.53 x 19559.83 | 0.54/0.55 vs 0.53/0.55 | no |
| `819725…3496` | 23447 | 23448 | match | 0.207 | SELL 0.47 x 19559.83 (mirror) | 0.45/0.46 vs 0.45/0.47 | no |
| `625599…5956` | 108015 | 108016 | match | 2.684 | BUY 0.981 x 0 | 0.991/0.997 vs 0.99/0.997 | no |
| `874651…0992` | 108015 | 108016 | match | 2.684 | SELL 0.019 x 0 (mirror) | 0.003/0.009 vs 0.003/0.01 | no |
| `336788…9026` | 338755 | 338756 | match | 0.407 | SELL 0.014 x 5 | 0.014/0.014 vs 0.013/0.014 | yes (local bid 0.014 at or above ask 0.014) |
| `579959…1603` | 338755 | 338756 | match | 0.407 | BUY 0.986 x 5 (mirror) | 0.986/0.986 vs 0.986/0.987 | yes |

Artefact cases. These are **not real drift**, and they are **negative cases**: a correct comparison must produce none of them. They appear only if a reported `best_bid` of `"0"` or `best_ask` of `"1"` is compared with "no level" (the plan's `check()` rule, "a reported `None` side is compared as no level") instead of
being read as an empty side (W-SENTINEL). They are kept so S10 can test that the rule is fixed. This is also where the file's snapshot-ended and longer-than-60-s cases come from: no real episode ended with a snapshot or lasted that long.

| token | start line | end line | end | duration | trigger | note |
|---|---|---|---|---|---|---|
| `627057…0059` | 114143 | 189853 | snapshot (reply to the reconnect) | 162,219 ms (more than 60 s with no snapshot) | BUY 0.02 x 1391.46 | local asks empty, exchange `best_ask` `"1"`; base snapshot is the array at source line 9,495 |
| `959485…0166` | 114143 | 189853 | snapshot (reply to the reconnect) | 162,219 ms (more than 60 s with no snapshot) | SELL 0.98 x 1391.46 | local bids empty, exchange `best_bid` `"0"` |
| `625599…5956` | 242871 | 242873 | snapshot (unprompted `book`) | 17.602 ms | BUY 0.999 x 57220.83 | asks empty, `best_ask` `"1"` |
| `874651…0992` | 242871 | 242872 | snapshot (unprompted `book`) | 17.333 ms | SELL 0.001 x 57220.83 | bids empty, `best_bid` `"0"` |


Expectations for replaying `drift_cases.jsonl` (S10):

- With the sentinel rule and `drift_backstop` = 60 s the replay gives **0** backstop resyncs. With the plan's literal rule it would give **2** (the Toulouse pair, `627057…0059` and `959485…0166`, 162 s, source segment 9495-189853). The other two artefact episodes last 17 ms. All four artefact episodes are negative cases.
- The file is segmented. Between segments the tokens receive no frames for minutes, so a core replay will emit `SNAPSHOT_TIMEOUT` resyncs for the tokens of the Giants, Dortmund-win and Saints markets. Those are not drift and S10 criterion 11 does not count them.
- Real entries where the exchange reports `"0"` or `"1"` while the local side does exist (full capture, in flight, all inside the 734 real mismatches): 12 entries in 6 frames (source lines 211447, 237540, 242728, 263019, 265269, 317888), each a pair for the two tokens. Examples: line 211447 `best_ask` `"1"` while the local ask is 0.999; line 317888 `best_bid` `"0"` with a local bid of 0.004. They must stay mismatches (a sentinel is not a wildcard).

## Snapshot reconstruction cases in `snapshot_check.jsonl` (W-SNAPCHECK)

Both are two consecutive unprompted `book` snapshots of one token with no reconnect between them. Deltas are applied under W-ABS to the first snapshot and the result is compared level by level (price and size) with the second.

| case | token | first snapshot line | second snapshot line | gap | result |
|---|---|---|---|---|---|
| exact | `857075…1653` (Giants, Giants vs. Colts moneyline) | 56195 | 57019 | 1,630 ms | identical (0 levels differ) |
| non-exact | `289059…0607` (Yes, Will Bayer 04 Leverkusen win on 2026-11-29?) | 149628 | 149849 | 204 ms | 1 level differs |

In the non-exact case, bid level 0.85 is 647.64 locally and 760.14 in the snapshot. The frames between are 2 `price_change` and 2 `last_trade_price` frames, none of them for bid 0.85.

## Measurements over the full capture

All counts are over the 365,870 `recv` lines of `20261129T201328Z` (both connections), by a read-only one-off script. The capture has 909.1 s of open connection (conn 1 459.6 s, conn 2 449.6 s).

### W-DRIFT and MD7 (`drift_backstop`)

Method: per token, a local book under W-ABS, replaced by every `book` snapshot and every array element. Each delta entry is compared with its own `best_bid` and `best_ask`. A side the local book does not have is compared with the
exchange's empty-side value (`"0"` bid, `"1"` ask; W-SENTINEL). Episodes are as defined above. Of 711,382 delta entries, 710,648 match and 734 (0.103%) do not, which is the spike report's figure.

| measure | value |
|---|---|
| mismatch episodes | 572 over 36 tokens (58 of them with a crossed local book) |
| ended by a `Match` delta | 572 (100%) |
| ended by a snapshot | 0 |
| still open at the end of the capture | 0 |
| duration, median / p95 / p99 / max | 0.230 ms / 1.634 ms / 8.249 ms / 13.124 ms (linear interpolation between ranks) |
| total mismatched time | 310 ms over 909 s on 120 tokens |
| episodes longer than 15 s / 30 s / 60 s / 120 s with no snapshot | 0 / 0 / 0 / 0 |
| resyncs in 15 min at `drift_backstop` 15 s / 30 s / 60 s / 120 s | 0 / 0 / 0 / 0 (no episode lasted longer than 13.2 ms, so any value above that gives 0) |

**Result for MD7: the capture supports the default `drift_backstop` of 60 s, with no change.** No episode came anywhere near it. The longest mismatch was 13.1 ms.
The mismatches are updates in flight: one exchange event is split across two consecutive frames, and the best bid/ask reported on the first frame is already the state after the second (the report's `BUY 0.24x60` is the first frame of such a pair, and the next frame removes the 0.25 level).

Caveats.
1. It holds only if the check reads the exchange's empty-side values as empty (W-SENTINEL). With the plan's literal rule (a reported empty side compared as "no level"), the same data shows 750 episodes, 45,888 mismatching entries (45,180 sentinel-false, 734 real; 6.5% of all entries), and
   68 / 54 / 46 / 34 episodes longer than 15 / 30 / 60 / 120 s (28 / 28 / 28 / 24 tokens). Those 750 ended by a snapshot (122), by a match (602) or at the end of the capture (26). All the long ones are artefacts of empty sides, and they would cause repeated resyncs (46 at 60 s, subject to `min_resync_interval`) with no real drift behind them.
2. The capture is 15 minutes of early and mid-game traffic. It has no kickoff book clear (W-CLEAR), no soccer in-play minutes, and no overload. R4 of the plan still stands.

### W-RATE hint: per-token message rate (15-minute capture, not by phase)

Over 909.1 s of open connection: 365,870 frames (402 frames/s) and 711,382 `price_change` entries (782 entries/s; the file is about 303 KB/s). 114 of the 120 tokens had a `price_change`.
`price_change` entries per second per token: 6 tokens at 0, median 0.243, p90 21.8, p95 31.4, p99 40.2, max 40.8. All frame types per token (`price_change` entries, `book`, `best_bid_ask`, `last_trade_price`, `tick_size_change`): median 0.246, p90 21.9, p95 31.7, p99 40.4, max 41.0 per second.
By bucket: 36 tokens under 0.1/s, 36 from 0.1 to 1, 18 from 1 to 10, 30 at 10/s or more. The top 10 tokens carry 44.7% of the entries and the top 20 carry 71.1%. The load is very uneven. The busy tokens are probably the in-play markets (several NFL games kicked off at 18:00Z), but that was not checked per token.

## Facts

Status: `settled` (copied from the plan, section 0.1), `S2` (measured here), `UNSETTLED` (not known; run 2 or the researcher).

| Id | Status | Fact |
|---|---|---|
| W-ABS | settled | `price_change.size` is the absolute new size of the level and `"0"` removes it. The local best bid/ask matched the exchange's 710,648 of 711,382 times (99.9%); the empty-side rule of W-SENTINEL is needed for that figure. |
| W-BOOK | settled | Unprompted mid-stream `book` snapshots are common: 1,704 in 15 minutes. Every `book` replaces the whole book of its token. |
| W-ORDER | settled | Levels arrive worst-first: bids ascending, asks descending. The best level is the last element. |
| W-ARRAY | settled | Replies to a subscribe frame arrive as one JSON array of `book` objects (median 60 elements, max 120). Every other message is a single JSON object. S2 detail: exactly 3 array frames, at source lines 4 (60 elements, 465.8 ms after the opening `sent` frame), 9,495 (60 elements, 173.6 ms after the mid-stream `operation: subscribe` at line 9,484) and 189,853 (120 elements, 433.4 ms after the conn-2 opening frame). So the mid-stream subscribe reply **is an array**. Each added token appears exactly once and all are subscribed tokens. Elements are separated by `,` with **no space**, and the elements are compact JSON. |
| W-ARRAYSHAPE | S2 | New in S2. Array elements carry more keys than the unprompted `book` objects. Element keys in order: `market, asset_id, timestamp, hash, bids, asks, tick_size, event_type, last_trade_price` (`event_type` is `"book"`, `tick_size` e.g. `"0.01"`, `last_trade_price` e.g. `"0.630"`). Unprompted `book` objects have `market, asset_id, bids, asks, hash, timestamp, event_type` and no `tick_size` and no `last_trade_price`, so the tick size is only known from the opening arrays and `tick_size_change`. Array `data` strings end with `]` and a newline character. Object frames have a space after the comma between keys (`"market":"0x..", "price_changes":[...]`) and none after the colon. |
| W-TSMONO | settled | Exchange timestamps never went backwards for any token. |
| W-SUBOP | settled | A mid-stream `{"assets_ids": [...], "operation": "subscribe"}` works and delivers snapshots for the added tokens. |
| W-RECON | settled | A deliberate reconnect gives a clean set of fresh snapshots. S2: it is one array with all 120 tokens. |
| W-TYPES | settled | Message types seen: `price_change` (355,691), `best_bid_ask` (7,346), `book` (1,972 = 1,732 objects + 240 array elements), `last_trade_price` (866), `new_market` (113), `tick_size_change` (32), plus 87 `PONG` frames. |
| W-PING | settled | The client sends the text `PING` every 10 s and the server answers `PONG`. |
| W-AUTH | settled | The endpoint is public and needs no auth. |
| W-MIRROR | settled | The two outcome books of a binary market mirror each other: a bid at p for size s on one token is an ask at 1 - p for size s on the other, at every level. S2 checked it again on the game dump and the Heat vs. Cavaliers opening array: 0 levels differ. |
| W-PAIR | settled | A `price_change` frame is for one market and carries one entry per token of that market. S2 confirmed per frame: all 355,691 frames have exactly 2 entries, the two tokens are distinct and are exactly the market's two tokens. 0 frames repeat a token and 0 entries have a token of another market. |
| W-FIRSTBOOK | settled | The first `book` per token after connecting came after a median of 450 ms and a maximum of 30.2 s. Every subscribed token got one. |
| W-LAG | settled | Receive time minus exchange timestamp: median 34 ms, p95 484 ms (clock skew included). |
| W-LIQ | settled | NFL game: 56 main-line markets, about 35 with $0 to $100 volume. Nearly all volume was in the moneyline and about 4 spreads near the line. |
| W-NOWALLET | settled | `last_trade_price` has no wallet address. Its only trade id is `transaction_hash`. |
| W-TRADEPAIR | S2 | A trade appears as `last_trade_price` on **one token only**. 866 trades have 866 distinct `transaction_hash` values, and each hash is on exactly 1 token (never 2, none repeated). Which token varies: in 21 of the 28 markets that traded, trades were printed on both tokens (at different times). 483 trades are on the first-listed token and 383 on the second. 3 markets traded only on the first, 4 only on the second. W-ONE hint: with only one token subscribed, trades printed on the other token may be missed unless the server also delivers them. Run 2 has to say. |
| W-TICK | S2 | 32 `tick_size_change` messages are for 16 tokens of 8 markets, all 16 in the subscribed 120. Each token gets two messages (identical apart from the timestamp, 0 to 20 ms apart). All are `old_tick_size` `"0.01"`, `new_tick_size` `"0.001"`. They come when a token's price reaches an extreme (best bid/ask 0/0.01, 0.99/1, or 0.03/0.04 and 0.96/0.97). **No `book` reliably follows.** After the first message of a token, in the same connection, a `book` arrived for 6 of 16 tokens (2,087 ms for 2, 2,582 ms for 2, 43.4 s for 2) and for none of the other 10 tokens in the 76.6 s (4 tokens, conn 1 then closed) or about 147 s (6 tokens) left. The books that did arrive are within the ordinary unprompted rate (about 1 per 63 s per token), and no trade came between. What follows the message is 3-decimal prices in `price_change`: 0 entries with more than 2 decimals before the tick, and 49% to 86% of the later entries of each of the 16 tokens have them. So the tick change takes effect at once and without a snapshot. |
| W-NEWMKT | S2 | The 113 `new_market` frames name no subscribed market: none has a `market`, `condition_id`, `assets_ids` or `clob_token_ids` among the 60 markets or 120 tokens. They are global (sports markets of other games, and non-sports markets). |
| W-DRIFT | S2 | 572 mismatch episodes over 36 tokens (734 entries, 0.103%). Duration median 0.230 ms, p95 1.634 ms, p99 8.249 ms, max 13.124 ms. 100% ended by a `Match` delta and 0% by a snapshot. 0 episodes longer than 15, 30, 60 or 120 s, so 0 resyncs in 15 minutes for any `drift_backstop`. **Supports the default `drift_backstop` of 60 s (no change).** Valid only with W-SENTINEL: with the literal "None is no level" rule there are 46 false episodes beyond 60 s. See the measurements section above. |
| W-SNAPCHECK | S2 | Of 1,852 consecutive snapshot pairs, 1,768 reconstruct exactly (95.5%, the spike figure). Split: 1,732 pairs on the same connection, 1,716 exact (99.1%), 16 non-exact (median 1 level differs, max 3); 120 pairs across the reconnect, 52 exact (43.3%, median 10 levels differ, max 56). One exact and one non-exact case are in `snapshot_check.jsonl`. |
| W-SENTINEL | S2 | New in S2. When a book side is empty, the exchange reports `best_bid` `"0"` (no bids) and `best_ask` `"1"` (no asks), in `price_change` entries and in `best_bid_ask`. It does not send null or an empty string. In `price_change`, 22,590 entries have `best_ask` `"1"` with no local ask and 22,590 have `best_bid` `"0"` with no local bid (the two sides of the same mirrored events). Under the plan's rule "a reported `None` side is compared as no level" these 45,180 entries count as mismatches. The comparison has to map an empty local side to `"0"` (bid) or `"1"` (ask). In `best_bid_ask`, 275 frames have `best_bid` `"0"` and 275 have `best_ask` `"1"`. |
| W-CUSTOM | UNSETTLED | Whether `tick_size_change` arrives without `custom_feature_enabled` (run 2). |
| W-ONE | UNSETTLED | Subscribing one token of a pair: are the other token's `price_change` entries and trades delivered? (run 2). Hint: see W-TRADEPAIR. |
| W-RESUB | UNSETTLED | Re-subscribe of an already-subscribed token, and `operation: unsubscribe` (run 2). |
| W-LIMIT | UNSETTLED | Maximum tokens per connection and per frame, connections per IP, rate limits (run 2 and the researcher). |
| W-IDLE | UNSETTLED | Server behaviour when `PING` is skipped, idle timeout, close codes (run 2). |
| W-SLOW | UNSETTLED | Server behaviour when the client stops reading (run 2). |
| W-RATE | UNSETTLED | `price_change` rate per token by phase (run 2 and the first live run). The 15-minute figures above are not by phase. |
| W-CLEAR | UNSETTLED | What the feed shows at the kickoff book clear (run 2). |
| W-RESOLVED | UNSETTLED | The shape and timing of `market_resolved`, and whether it fires for a 50-50 (run 2 and the researcher). It does not occur in this capture. |
| W-V2 | UNSETTLED | Whether v2 tokens use this same WebSocket (researcher). |
