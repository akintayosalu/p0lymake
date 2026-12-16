# CLOB WebSocket fixtures

Curated for market-data plan step S2 (`docs/plans/phase1-marketdata.md`, sections 4.1 and 4.2) from the operator's spike captures.
They are real frames from the public CLOB market channel (no auth, W-AUTH; no headers or credentials are in the source or here).
**Every file except `nex_session.jsonl` is "old engine"**: captured before the NEX cutover (2026-12-14), with no `epoch`/`seq` on any frame. `nex_session.jsonl` is post-cutover (plan step F1, `docs/plans/phase1-book-storage.md`); see the W-NEX section at the end.
`tests/marketdata/test_clob_ws_fixtures.py` checks these files and this README. The README is the fixture manifest: its files table and facts table are parsed by
that test, so keep the column layout.

## Provenance

| Capture id | What | Run (UTC) | Notes |
|---|---|---|---|
| `20261129T201328Z` | 15-minute capture, 120 tokens (60 markets, 2 tokens each, 21 games). `ws.jsonl` has 365,967 lines: 365,870 `recv`, 90 `sent`, 7 `event` | 2026-11-29T20:13:28Z to 2026-11-29T20:28:49Z (manifest `started_at` and `finished_at`) | Conn 1 opened 20:13:40.322Z and was closed by the client at 20:21:19.905Z (source line 189848). Then `reconnect_test`, conn 2 opened 20:21:20.375Z and closed 20:28:49.933Z (source line 365967). Conn 1 sent the opening subscribe (60 tokens, line 3) and a mid-stream `operation: subscribe` for 60 more (line 9484). Conn 2 re-subscribed all 120 (line 189852). `custom_feature_enabled` was `true` on every opening frame. |
| `game-nfl-car-tb-2026-12-01-20261130T023953Z` | single-game capture of the operator's NFL game (Panthers vs. Buccaneers, 2026-12-01), 2 lines | 2026-11-30T02:39:54Z | One `sent` subscribe (2 tokens, no `custom_feature_enabled`) and its initial-dump array. The source lines have no `conn` key; it is set to 1 here. |
| `20261215T133157Z` | NEX (post-cutover) spike capture by `scripts/spike_capture.py`: 24 minutes pre-game, 47 markets (94 tokens) subscribed, 43 of them with `price_change` frames. `ws.jsonl` has 6,462 lines: 1 `connecting`, 1 `open`, 76 `sent` (2 subscribes and 74 `PING`), 6,384 `recv` (74 `PONG`, 2 subscribe-reply arrays of 47 books, 60 `book`, 34 `last_trade_price`, 6,214 `price_change`). One connection, no reconnect | 2026-12-15T13:31:57Z to 2026-12-15T13:56:09Z (manifest `started_at` and `finished_at`) | The opening subscribe (47 tokens, `custom_feature_enabled` true, line 3) was followed by a mid-stream `operation: subscribe` for the other 47 tokens (line 62). `recv_ns` is the receive time, but the client was repeatedly behind the exchange: receive minus exchange timestamp is 44 ms at best and up to 625 s in the kept lines, and source lines 3,631 to 6,448 were all received inside one second (13:55:59). Treat `recv_ns` as ordering, not as latency. |

Also used read-only for the W-NEX measurements (no lines kept): the operator's F1 recorder store at `/Volumes/poly/polymake-nex/events.sqlite` (store format 1, raw on; 2026-12-14T23:36Z to 2026-12-15T01:54Z).

Not used: `20261129T200357Z` (failed run, SSL errors only), `samples.json`, `report.md` (read only for cross-checks), and every line of the two
`ws.jsonl` files that is not listed in the files table below. The captures live in `data/spike/<capture id>/`, which is git-ignored. Tests never read it.

Source line numbers are 1-based line numbers of the source `ws.jsonl`.

## Curation rules (as applied)

- Every kept line is one source line. For `20261129T201328Z` the source wrapper is already compact JSON with keys in the order `recv_ns, conn, dir, data`,
  so lines are copied byte for byte. `recv_ns` and order are unchanged. `data` is never edited, except for the array trim below.
- Choosing lines. A curated file is one or more windows of source lines, filtered to the chosen markets. Every `sent` line, every `event` line and every
  `PONG` frame in a window is kept. Other frames are kept only when their `market` is a chosen market. Where a file has several windows (`snapshot_check`),
  the kept lines are merged in source order.
- Trimming array frames (W-ARRAY). An array frame is cut to the elements of the chosen markets. Each element is a verbatim substring of the source `data`.
  The new `data` is `"[" + ",".join(elements) + "]"`. Two consequences: the frame no longer matches the wire, and it has **no trailing newline**, while the real
  array frames end with `]` followed by a newline character (see W-ARRAYSHAPE). An array frame with no element of a chosen market is dropped. Where a trim happened, the
  trimming column says so. Tests that need exact bytes use the untrimmed file and the single-object frames only.
- The game capture's two lines were re-written with the keys `recv_ns, conn, dir, data` (`conn` = 1). The `data` strings are the source strings.
- Size. Each file is at most 1.5 MB (the test enforces 1,500,000 bytes).
- No script is kept in the repo. The files were cut by a one-off read-only script outside the repo.
- `nex_session.jsonl` follows the same rules (its source wrapper is already compact, so lines are copied byte for byte). Reproduce: from `20261215T133157Z/ws.jsonl`, take source lines 1 to 3700; keep every `sent` and `event` line, every `PONG`, and every other frame whose `market` is `0xcfaa352a…` (below); trim an array frame to the elements of that market and drop it if it has none (line 4: 47 to 2 elements; the reply at line 64 has none and is dropped); re-write nothing else. Kept: 1,068 lines, source lines 1 to 3685.

## Files

Columns: source window is the list of source line ranges the selection came from; kept lines is the first and last source line actually kept; lines and
bytes describe the curated file; conns are the connection numbers in it; first and last recv are `recv_ns` as ISO UTC (microseconds; `recv_ns` is in nanoseconds).

| file | source run | source window | kept lines | lines | bytes | conns | first recv (UTC) | last recv (UTC) | trimming |
|---|---|---|---|---|---|---|---|---|---|
| `session_nba_ml.jsonl` | 20261129T201328Z | 3-189847 | 3-189379 | 1497 | 1217471 | 1 | 2026-11-29T20:13:40.322762Z | 2026-11-29T20:21:09.069921Z | array frame at source line 4 trimmed from 60 to 2 elements |
| `reconnect.jsonl` | 20261129T201328Z | 189700-195100 | 189848-195098 | 28 | 32815 | 1,2 | 2026-11-29T20:21:19.905923Z | 2026-11-29T20:21:30.777671Z | array frame at source line 189853 trimmed from 120 to 2 elements |
| `midstream_subscribe.jsonl` | 20261129T201328Z | 9480-9700 | 9482-9697 | 40 | 42561 | 1 | 2026-11-29T20:14:10.327108Z | 2026-11-29T20:14:11.278302Z | array frame at source line 9495 trimmed from 60 to 2 elements |
| `tick_size_change.jsonl` | 20261129T201328Z | 159735-160300, 159780 | 159780-160220 | 11 | 6666 | 1 | 2026-11-29T20:20:03.329211Z | 2026-11-29T20:20:03.925873Z | none (no array frames in the window); source line 159780 is kept as an extra line of another market |
| `snapshot_check.jsonl` | 20261129T201328Z | 56195-57020, 149628-149849 | 56195-149849 | 19 | 28806 | 1 | 2026-11-29T20:15:41.332450Z | 2026-11-29T20:19:49.470657Z | none (no array frames in the windows) |
| `custom_feature.jsonl` | 20261129T201328Z | 64, 71, 160, 211445, 301091 | 64-301091 | 5 | 4231 | 1,2 | 2026-11-29T20:13:41.336100Z | 2026-11-29T20:25:37.941422Z | none (single lines, no windows) |
| `game_nfl_car_tb_initial_dump.jsonl` | game-nfl-car-tb-2026-12-01-20261130T023953Z | 1-2 | 1-2 | 2 | 6411 | 1 | 2026-11-30T02:39:54.496824Z | 2026-11-30T02:39:54.596471Z | none (untrimmed); `conn` added as 1 and the wrapper re-written compactly, `data` strings are the source strings |
| `nex_session.jsonl` | 20261215T133157Z | 1-3700 | 1-3685 | 1068 | 897688 | 1 | 2026-12-15T13:32:05.316281Z | 2026-12-15T13:55:59.457781Z | array frame at source line 4 trimmed from 47 to 2 elements; the array at line 64 dropped (no element of this market) |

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
- `snapshot_check.jsonl`: two segments, each from a snapshot of one token to the next snapshot of the same token, with every frame of the market in between (the other token's frames included). Segment 1 is an exact reconstruction, segment 2 a non-exact one. See below.
- `custom_feature.jsonl`: five single lines, no windows. Line 71 is the `last_trade_price` of the same market as line 64 (`0x7a58bf72…`; price 0.65, size 10002, timestamp 1795983221375, a BUY), kept verbatim for S4 and S5 trade decoding. Line 301,091 is the shortest `new_market` frame in the capture (2,416 characters) and is a global frame for a crypto up/down market (`bnb-updown-5m-1796070300`), not one of the subscribed markets.
  Lines 64, 160 and 211,445 are `best_bid_ask`; line 71 is the trade. Line 64 is an ordinary one (0.64/0.65), 160 has a spread of 0.02, 211,445 is the empty-bid case, reported as `best_bid` `"0"` (see W-SENTINEL).
- `game_nfl_car_tb_initial_dump.jsonl`: both lines, untrimmed. The sent frame has `assets_ids` and `type: market` and no `custom_feature_enabled`. The array has 2 elements (the two tokens of the Panthers vs. Buccaneers moneyline) and ends with `]` and a newline.
- `nex_session.jsonl` (post-cutover, NEX): the whole connection (window 1 to 3700) for the Spurs vs. Cavaliers moneyline, `negRisk` false. It holds 1 `connecting`, 1 `open`, the opening `sent` frame (line 3, 47 tokens, `custom_feature_enabled` true) and the mid-stream `operation: subscribe` frame (line 62, 47 other tokens), 73 `PING` and 57 `PONG`, the unsequenced subscribe reply (one array, 2 books), 918 `price_change` frames (1,960 entries, every entry with `epoch` and `seq`), 5 `last_trade_price` frames (`transaction_hash` is `""`) and 10 sequenced unprompted `book` objects (a pair of books after each trade). No `best_bid_ask`, `tick_size_change` or `new_market` frame is in it. Its receive times are bunched and lag the exchange (see Provenance), so the exchange-lag check of the old files does not apply to it. It was not cut from the recorder store because the store has only processing times (`ts`), no `PING`/`PONG`/`sent`/`event` lines, and no array frames.

## Chosen markets

Condition ids, token ids and questions are from `manifest.json` of `20261129T201328Z` (`tokens`). For the game capture they are from the dump (token ids, condition id) and the game's `event.json` (question). The markets of the three
`best_bid_ask` frames in `custom_feature.jsonl` are `0x7a58bf72…`, `0x8a1abf74…` and `0x2bdf0878…`. The `new_market` frame is a global one. Line 71 (`last_trade_price`) is for `0x7a58bf72…`.

| file | condition id | tokens | question |
|---|---|---|---|
| `session_nba_ml.jsonl` | `0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184` | `59490342765540652472651479540315795977047738195355152963363673935979337300804` (Heat); `63086340633867374166296916716767345159121388286341018941116828465599669741959` (Cavaliers) | Heat vs. Cavaliers (moneyline, nba-mia-cle-2026-11-29) |
| `reconnect.jsonl` | `0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184` | `59490342765540652472651479540315795977047738195355152963363673935979337300804` (Heat); `63086340633867374166296916716767345159121388286341018941116828465599669741959` (Cavaliers) | Heat vs. Cavaliers (moneyline, nba-mia-cle-2026-11-29) |
| `midstream_subscribe.jsonl` | `0xd6f11973e5bc6de4be0fb90aae54850d793e25b667b63e5464af8d0aa0ee7e89` | `51983426328698738666383468967845600826067476360743667817514665393029842482379` (Yes); `20173525141554431822080450124559154979536915762509118268339391525175744776290` (No) | Will BV Borussia 09 Dortmund vs. Bayer 04 Leverkusen end in a draw? (moneyline, bun-dor-b04-2026-11-29) |
| `tick_size_change.jsonl` | `0xaf3d9867e1de4088651760babba08d4dc9a119dd9d3bdfec79538e56c303250d` | `6270573028079045942054954077592444362976286307206176856205152355119320230059` (Over); `95948528752652559674013055290035455600465120034590562505246042926051993810166` (Under) | Toulouse FC vs. Stade Rennais FC 1901: 1st Half O/U 3.5 Total Corners (soccer_first_half_total_corners, fl1-tou-ren-2026-11-29-total-corners) |
| `snapshot_check.jsonl` | `0x44af95c871127be21c2a6879c7887001f43b8d6789a6a884ab91f0b4c172493a` | `85707502932316665257926047250475908015436839213639451335445166874059567321653` (Giants); `81972559078194208950810491300720422751495506986567898502959343590525311563496` (Colts) | Giants vs. Colts (moneyline, nfl-nyg-ind-2026-11-29) |
| `snapshot_check.jsonl` | `0xab439ee176ba20c4223847b1652e163e706c2b27e41a0e7910bf048e31b3e110` | `28905955248207361532527910514886409095587733021941745027636953076679914830607` (Yes); `33094349853348993259332609223222512314493170095321944309858273055190695722062` (No) | Will Bayer 04 Leverkusen win on 2026-11-29? (moneyline, bun-dor-b04-2026-11-29) |
| `game_nfl_car_tb_initial_dump.jsonl` | `0xe5b053ad780524af3cb1789a70e5269db7cd9ecbe1f25b4d4f02bce3ed896bbc` | `85340161720019873838486164968554865535415648825540419709314361747889257815275` (Panthers); `62492720046684371288489378906002882649295479089399528005869449296940175108432` (Buccaneers) | Panthers vs. Buccaneers moneyline (moneyline, game nfl-car-tb-2026-12-01) |
| `nex_session.jsonl` | `0xcfaa352a2fa15a51ba8f6cbe3b08d1ba5f520cec395b18c3836ca650cb60b303` | `39573345916856861604839133489592666737360226874878187609588315388190075903383` (Spurs); `17577591869547368391896610621568921850445705281657944094886770383352712588058` (Cavaliers) | Spurs vs. Cavaliers (moneyline, nba-sas-cle-2026-12-15), negRisk false |

## Snapshot reconstruction cases in `snapshot_check.jsonl` (W-SNAPCHECK)

Both are two consecutive unprompted `book` snapshots of one token with no reconnect between them. Deltas are applied under W-ABS to the first snapshot and the result is compared level by level (price and size) with the second.

| case | token | first snapshot line | second snapshot line | gap | result |
|---|---|---|---|---|---|
| exact | `857075…1653` (Giants, Giants vs. Colts moneyline) | 56195 | 57019 | 1,630 ms | identical (0 levels differ) |
| non-exact | `289059…0607` (Yes, Will Bayer 04 Leverkusen win on 2026-11-29?) | 149628 | 149849 | 204 ms | 1 level differs |

In the non-exact case, bid level 0.85 is 647.64 locally and 760.14 in the snapshot. The frames between are 2 `price_change` and 2 `last_trade_price` frames, none of them for bid 0.85.

## Measurements over the full capture

All counts are over the 365,870 `recv` lines of `20261129T201328Z` (both connections), by a read-only one-off script. The capture has 909.1 s of open connection (conn 1 459.6 s, conn 2 449.6 s).

### W-DRIFT and MD7 (the drift backstop setting)

**Historical:** the drift backstop (MD7) and its setting were deleted by BS20 in book-storage step M5b. The sequence gate replaced them; these measurements are kept as a record.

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
| resyncs in 15 min at drift backstop values of 15 s / 30 s / 60 s / 120 s | 0 / 0 / 0 / 0 (no episode lasted longer than 13.2 ms, so any value above that gives 0) |

**Result for MD7: the capture supports the default drift backstop of 60 s, with no change.** No episode came anywhere near it. The longest mismatch was 13.1 ms.
The mismatches are updates in flight: one exchange event is split across two consecutive frames, and the best bid/ask reported on the first frame is already the state after the second (the report's `BUY 0.24x60` is the first frame of such a pair, and the next frame removes the 0.25 level).

Caveats.
1. It holds only if the check reads the exchange's empty-side values as empty (W-SENTINEL). With the plan's literal rule (a reported empty side compared as "no level"), the same data shows 750 episodes, 45,888 mismatching entries (45,180 sentinel-false, 734 real; 6.5% of all entries), and
   68 / 54 / 46 / 34 episodes longer than 15 / 30 / 60 / 120 s (28 / 28 / 28 / 24 tokens). Those 750 ended by a snapshot (122), by a match (602) or at the end of the capture (26). All the long ones are artefacts of empty sides, and they would cause repeated resyncs (46 at 60 s, subject to `the minimum resync interval`) with no real drift behind them.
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
| W-DRIFT | S2 | Historical: the drift backstop was deleted by BS20 (book-storage M5b). 572 mismatch episodes over 36 tokens (734 entries, 0.103%). Duration median 0.230 ms, p95 1.634 ms, p99 8.249 ms, max 13.124 ms. 100% ended by a `Match` delta and 0% by a snapshot. 0 episodes longer than 15, 30, 60 or 120 s, so 0 resyncs in 15 minutes for any `drift-backstop`. **Supports the default drift backstop of 60 s (no change).** Valid only with W-SENTINEL: with the literal "None is no level" rule there are 46 false episodes beyond 60 s. See the measurements section above. |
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

## W-NEX facts (post-cutover re-verification, plan F1 and BS22)

Every fact in the Facts table above is from the **old engine** (no `epoch`/`seq`). This section re-measures the ones BS22 names on post-cutover data, on the **full** sources (not on `nex_session.jsonl`, which is a one-market cut). All counts come from one-off read-only scripts outside the repo.

Sources:
1. **Spike capture `20261215T133157Z`** (`ws.jsonl`, 6,462 lines, 24 minutes, one connection): 47 markets, 94 tokens, 43 markets with `price_change` frames. Unfiltered, so seq contiguity is meaningful.
2. **The F1 recorder run at `/Volumes/poly/polymake-nex/events.sqlite`** (store format 1, raw on; `ts` is processing time, `recv_ns` below is taken from it). Frames rebuilt from the events' `raw`: a `price_change` frame is stored once per token, so the 1,834,032 `book.delta` events are de-duplicated by text to 917,016 frames; each `book.snapshot` raw is one book (array replies are stored as their elements); 8,540 `trade.observed` raw frames. 2026-12-14T23:36Z to 2026-12-15T01:54Z (2.31 h), 26 markets (52 tokens), 10 connections (9 `server_close` disconnects and 44 `backpressure` resync requests in `feed.status`). The old pipeline stored only part of the stream (see the contiguity row).
3. `nex_session.jsonl` is cut from source 1; the recorder store is not a source of any kept line.

Method for W-MIRROR: a delta is the group of `price_changes` entries with one `seq` (a change and its mirror share it, F11). It mirrors when the two entries are for two different tokens, the sides are opposite, the prices add to exactly 1 and the sizes are equal (`Decimal`). `best_bid`/`best_ask` mirroring is not part of this check.

| Id | Status | Fact |
|---|---|---|
| W-PAIR (NEX) | measured | Spike: 6,214 `price_change` frames, 5,793 with 2 entries and 421 with 4 to 24 entries (always an even count). Every `seq` group has exactly 2 entries, for the market's two distinct tokens (7,188 groups, 0 of any other size, 0 repeats, 0 foreign tokens). Store: 917,016 frames, 890,023 with 2 entries and 26,993 with 4 to 118 entries; 976,632 `seq` groups, all with exactly 2 entries of the two tokens (86,609 pairs sit in multi-entry frames). |
| W-MIRROR (NEX), per delta by `negRisk` | measured | Spike, `negRisk` false (32 markets): 5,768 of 5,768 deltas mirror. Spike, `negRisk` true (15 markets): 1,420 of 1,420 mirror. Store, `negRisk` false: 976,632 of 976,632 mirror; the store's 26 markets are all `negRisk` false, so it has no `negRisk` true delta. Violations: 0 in 983,820 deltas (7,188 + 976,632). `negRisk` per market is in the tables below. |
| W-TRADEPAIR (NEX) | measured | `transaction_hash` is `""` on every trade (34 of 34 in the spike, 8,540 of 8,540 in the store), so the old per-hash check is impossible; the identities used are (market, `timestamp`, `size`) and (market, `timestamp`), with no `side` (a mirrored print could flip it). Spike: 34 trades; 34 distinct (market, `timestamp`, `size`) keys and 30 distinct (market, `timestamp`) keys, every key on one token; 7 markets traded, 4 on both tokens and 3 on one. Store: 8,540 trades; 7,971 distinct (market, `timestamp`, `size`) keys, every one on one token (repeats are separate fills in the same millisecond on the same token); 4,559 distinct (market, `timestamp`) keys, 4,555 on one token and 4 on both (different trades in the same millisecond, with different sizes); 15 markets traded, 14 on both tokens and 1 on one. So no trade prints on both tokens. Same conclusion as the old engine: a trade prints on one token. |
| W-BOOKRATE (NEX): books per token-hour | measured | Spike: 60 sequenced unprompted `book` objects over 94 tokens and 0.400 h of receive time = 1.59 per token-hour (all 60 are in the 7 markets that traded; the other 40 markets had none). Store: 9,167 sequenced unprompted books over 52 tokens and 2.308 h = 76.4 per token-hour, plus 2,498 unsequenced subscribe-reply books (one per token per connection). The old engine had 1,704 books in 15 minutes over 120 tokens = 56.2 per token-hour (W-BOOK). |
| W-BOOKTRADE (NEX): books after a trade | measured | A trade is followed by a sequenced `book` of the same market within 2 s (receive time) for 34 of 34 spike trades (median 0.17 ms, max 4.2 ms after) and for 8,513 of 8,540 store trades (99.7%; median 0.39 ms, max 1,566 ms; processing time). Conversely every sequenced book follows a trade of its market within 2 s in the spike (60 of 60) and 9,149 of 9,167 (99.8%) in the store. The books come as a pair, one per token: spike 30 (market, `seq`) groups of 2 tokens, store 4,583 groups of 2 and 1 group of 1. A sequenced book carries the `seq` of a change entry of its market in 60 of 60 (spike) and 9,165 of 9,167 (store) cases, the same value on both tokens. So a book after a trade is the normal case, not a drift correction. |
| W-SEQ (NEX): contiguity per market | measured | One `epoch` (`bfb120a8-6004-4742-a6d2-578541efa1a2`) in both sources, so no epoch change was seen. Spike, all 43 markets, one counter shared by both tokens: **0 gaps, 0 duplicates, 0 out-of-order** over 7,188 `seq` values. Store: 3,347 gaps covering 522,188 missing `seq` values, 0 duplicates, 0 out-of-order, over 976,632 stored values. The store gaps are an artefact of the old pipeline, which did not record the whole stream; the unfiltered spike capture is the evidence for the exchange. |
| W-REPLYSEQ (NEX): subscribe replies | measured | Replies are unsequenced: 0 of 94 spike reply elements and 0 of 2,498 store reply elements have `seq` or `epoch`. Reply element keys in order: `market, asset_id, timestamp, hash, bids, asks, tick_size, event_type, last_trade_price` plus `version` (`"v2"`), which is on 80 of the 94 spike reply elements (33 of 47 in the reply at source line 4, 47 of 47 at line 64) and absent on 14: 7 hash-style-id markets, both tokens each, in the line-4 reply, including both elements kept in `nex_session.jsonl`. All 60 elements of zero-padded-style market ids (`0x…0000`) have it, and 20 of 34 hash-style ones do, so the split does not follow the id style exactly. It is absent on the store's 2,498 elements (recorded the day before). Sequenced unprompted `book` keys in order: `market, asset_id, bids, asks, hash, timestamp, event_type, epoch, seq`. The `hash` of books and change entries is non-empty (it is `""` only from 2026-12-29). |
| W-RESYNC1 (NEX): single-token reply shape | UNSETTLED | No source has a single-token unsubscribe plus subscribe. The store keeps only each element of a reply, so it cannot say whether a one-token reply is an array of one or a bare object. `nex_resync.jsonl` (F1 criterion 3) is **deferred**: it is not created. It is to be captured on the first live run on the new code and added then. |
| W-PRESEQ (NEX): frames without `seq` | measured | 0 of 917,016 store `price_change` frames (0 of 1,953,264 entries) and 0 of 6,214 spike frames lack `epoch`/`seq`: both sources are entirely post-cutover. The only frames without `seq` in this directory are the old-engine files and the subscribe replies. |

### `negRisk` per market (source 1: spike capture markets)

`negRisk` comes from the `negRisk` key of the stored `market.discovered` raw (24 of the 47 markets are in the store). The other 23 are not in the store, so their value comes from the spike's own on-disk Gamma capture (`gamma/`, recorded 2026-12-15) and not from the network. Counts: 32 false and 15 true. The 4 markets with 0 `price_change` frames are `0x02f087eb10bd9840da1a8fb8a6b5aa20ef007e00000000000000000000000100`, `0x014acc8fbd0264e801960156a4d060c4bd000000000000000000000000000000`, `0x0188bb63faa25d97c6d5be93e6b1683f2a000000000000000000000000000000` and `0x0184de9222c0e35e5dd82a416ba789d17a000000000000000000000000000000`.

| condition id | question (type) | negRisk | source | price_change frames |
|---|---|---|---|---|
| `0xcfaa352a2fa15a51ba8f6cbe3b08d1ba5f520cec395b18c3836ca650cb60b303` | Spurs vs. Cavaliers (moneyline) | false | store | 1383 |
| `0x9b200cce45e6e9b7cb1548ad7cd7642f7b50d3304f9c245e5c538c29a76f03de` | Spread: Spurs (-4.5) (spreads) | false | gamma | 458 |
| `0x979a28efecfc608df6a349001d71d59cdb3aceb6abcd211d2f4df152617402c8` | Spread: Spurs (-5.5) (spreads) | false | gamma | 381 |
| `0x6c4147a4e23b69b1e16b246950eb02a86d9fd5ae90fc7631b1f39768287d2517` | Nuggets vs. Trail Blazers (moneyline) | false | store | 734 |
| `0x370940b7aed2ba1ee759293fffda662785bf4b003464bbe529c76df66c2ffec6` | Spread: Nuggets (-2.5) (spreads) | false | gamma | 358 |
| `0x0c221e2c9b6f4ff8b6307cf5eb30404decbb98b189936affd4591266d10834ad` | Spread: Nuggets (-3.5) (spreads) | false | gamma | 400 |
| `0xe6fc14e568c05a00cffd3ecdc505d0128a65420df66f078368b7d51a5b0bc784` | Wizards vs. Celtics (moneyline) | false | store | 187 |
| `0x01558270408a8adc34cadb8e10b2f059ea000000000000000000000000000000` | 49ers vs. Chargers (moneyline) | false | store | 138 |
| `0x013c095f41373b6d0b60aca3e041d4f717000000000000000000000000000000` | Spread: 49ers (-1.5) (spreads) | false | store | 27 |
| `0x010c143ae4a6b08903a354541949920c3c000000000000000000000000000000` | Spread: 49ers (-2.5) (spreads) | false | store | 26 |
| `0x02f087eb10bd9840da1a8fb8a6b5aa20ef007e00000000000000000000000000` | Will Charlie Kolar score the first touchdown? (first_touchdowns) | true | gamma | 367 |
| `0x02f087eb10bd9840da1a8fb8a6b5aa20ef007e00000000000000000000000100` | Will Derius Davis score the first touchdown? (first_touchdowns) | true | gamma | 0 |
| `0x02f087eb10bd9840da1a8fb8a6b5aa20ef007e00000000000000000000000200` | Will Justin Herbert score the first touchdown? (first_touchdowns) | true | gamma | 4 |
| `0x014acc8fbd0264e801960156a4d060c4bd000000000000000000000000000000` | Brock Purdy: Passing Yards O/U 149.5 (passing_yards) | false | gamma | 0 |
| `0x0188bb63faa25d97c6d5be93e6b1683f2a000000000000000000000000000000` | Brock Purdy: Passing Yards O/U 174.5 (passing_yards) | false | gamma | 0 |
| `0x010a94d02e2dcf7476afe5e94a29974142000000000000000000000000000000` | Brock Purdy: Passing Yards O/U 199.5 (passing_yards) | false | gamma | 9 |
| `0x02ca0a07eebd576bd7a47a366e275770eb000300000000000000000000000000` | Will Brentford FC win on 2026-12-19? (moneyline) | true | store | 63 |
| `0x02ca0a07eebd576bd7a47a366e275770eb000300000000000000000000000100` | Will Brentford FC vs. Newcastle United FC end in a draw? (moneyline) | true | store | 155 |
| `0x02ca0a07eebd576bd7a47a366e275770eb000300000000000000000000000200` | Will Newcastle United FC win on 2026-12-19? (moneyline) | true | store | 44 |
| `0x010411a34bc5875ac55c0e2cf0b476a727000000000000000000000000000000` | Spread: Brentford FC (-1.5) (spreads) | false | store | 32 |
| `0x016d795398f7318bfb470375afb688c150000000000000000000000000000000` | Spread: Newcastle United FC (-1.5) (spreads) | false | store | 26 |
| `0x01222e5aa6f8f6cad1687f512cad2d6c80000000000000000000000000000000` | Spread: Brentford FC (-2.5) (spreads) | false | store | 21 |
| `0x011aad774854d91fa06e4301ddc14314d7000000000000000000000000000000` | Brentford FC vs. Newcastle United FC: O/U 7.5 Total Corners (total_corners) | false | gamma | 22 |
| `0x01059747abf958d45410cc154178dfffa6000000000000000000000000000000` | Brentford FC vs. Newcastle United FC: O/U 8.5 Total Corners (total_corners) | false | gamma | 23 |
| `0x014175453c6f157a49a501c8cca5533a09000000000000000000000000000000` | Brentford FC vs. Newcastle United FC: O/U 9.5 Total Corners (total_corners) | false | gamma | 31 |
| `0x021916dbf7bc55cc41dc44bff715588c05000300000000000000000000000000` | Will Sevilla FC win on 2026-12-19? (moneyline) | true | store | 84 |
| `0x021916dbf7bc55cc41dc44bff715588c05000300000000000000000000000100` | Will Sevilla FC vs. Real Racing Club end in a draw? (moneyline) | true | store | 50 |
| `0x021916dbf7bc55cc41dc44bff715588c05000300000000000000000000000200` | Will Real Racing Club win on 2026-12-19? (moneyline) | true | store | 39 |
| `0x011f0f6cc5af863db801d2e02b0b99848c000000000000000000000000000000` | Spread: Sevilla FC (-1.5) (spreads) | false | store | 102 |
| `0x015ecb0dedfa16328fb442a21655274196000000000000000000000000000000` | Spread: Real Racing Club (-1.5) (spreads) | false | store | 42 |
| `0x01f8319a61564e821fdb2c777546f27628000000000000000000000000000000` | Spread: Sevilla FC (-2.5) (spreads) | false | store | 32 |
| `0x01119633cdbc66d67b4ff5fa5a5fa57d81000000000000000000000000000000` | Sevilla FC vs. Real Racing Club: O/U 7.5 Total Corners (total_corners) | false | gamma | 84 |
| `0x01e7544a244574c3261c5427076ee191f8000000000000000000000000000000` | Sevilla FC vs. Real Racing Club: O/U 8.5 Total Corners (total_corners) | false | gamma | 36 |
| `0x0125b7f3fb8e3e502a6e299f07979347e2000000000000000000000000000000` | Sevilla FC vs. Real Racing Club: O/U 9.5 Total Corners (total_corners) | false | gamma | 57 |
| `0x0293a12ffcbab19a51be24edbe7e01f916000300000000000000000000000000` | Will FC Bayern München win on 2026-12-18? (moneyline) | true | store | 113 |
| `0x0293a12ffcbab19a51be24edbe7e01f916000300000000000000000000000100` | Will FC Bayern München vs. SV Werder Bremen end in a draw? (moneyline) | true | store | 70 |
| `0x0293a12ffcbab19a51be24edbe7e01f916000300000000000000000000000200` | Will SV Werder Bremen win on 2026-12-18? (moneyline) | true | store | 97 |
| `0x01d7b69dd853facd42afc19c0432221d4d000000000000000000000000000000` | Spread: FC Bayern München (-1.5) (spreads) | false | store | 118 |
| `0x01d51fd57f7a7f3b0385c623c251ecebe1000000000000000000000000000000` | Spread: SV Werder Bremen (-1.5) (spreads) | false | store | 92 |
| `0x01c3151fb43d5bba85e3b3d0c1d4768f6f000000000000000000000000000000` | Spread: FC Bayern München (-2.5) (spreads) | false | store | 89 |
| `0x0184de9222c0e35e5dd82a416ba789d17a000000000000000000000000000000` | FC Bayern München vs. SV Werder Bremen: O/U 7.5 Total Corners (total_corners) | false | gamma | 0 |
| `0x01363d3111edd55375078a394f7fd43cb6000000000000000000000000000000` | FC Bayern München vs. SV Werder Bremen: O/U 8.5 Total Corners (total_corners) | false | gamma | 15 |
| `0x019c7e5f13f68113298ab9a834b3471052000000000000000000000000000000` | FC Bayern München vs. SV Werder Bremen: O/U 9.5 Total Corners (total_corners) | false | gamma | 9 |
| `0x028ee014304e879d0845dab90e11ed408e000300000000000000000000000000` | Will Vancouver Whitecaps FC win on 2026-12-18? (moneyline) | true | gamma | 55 |
| `0x028ee014304e879d0845dab90e11ed408e000300000000000000000000000100` | Will Vancouver Whitecaps FC vs. New England Revolution end in a draw? (moneyline) | true | gamma | 47 |
| `0x028ee014304e879d0845dab90e11ed408e000300000000000000000000000200` | Will New England Revolution win on 2026-12-18? (moneyline) | true | gamma | 46 |
| `0x013d66449a097ebebfffc663549c3f7a06000000000000000000000000000000` | Vancouver Whitecaps FC vs. New England Revolution: Team to Advance (soccer_team_to_advance) | false | gamma | 48 |

### `negRisk` per market (source 2: recorder store, markets with book events)

All 26 are false, from the stored `market.discovered` raw.

| condition id | question (type) | negRisk | source |
|---|---|---|---|
| `0x1951d258087bdaf00e0c25407ade527d5698d7aa2e890fb9623198367081ffa9` | Warriors vs. Pacers (moneyline) | false | store `market.discovered` raw |
| `0x2e7bc3724f3c7903db97cc3824c8d8ff6666b63d1071f185c5500613d675ffbc` | Heat vs. Bulls (moneyline) | false | store `market.discovered` raw |
| `0x3f3db8a9ecb6443de9aa10f91573b19badeccb3d8f286e82b3f4720633c6226d` | Bucks vs. Mavericks (moneyline) | false | store `market.discovered` raw |
| `0x40d297935a7458cb8c0517e9c50436a1ccf09e3a7f7fa56b73077fc15a6e642b` | Hawks vs. Suns (moneyline) | false | store `market.discovered` raw |
| `0x49168bd0c3145638acec523f2c88d10e5ea64b6b07fcabb03ad75aa21da2632a` | Steelers vs. Jaguars (moneyline) | false | store `market.discovered` raw |
| `0x56600d2cc3bbf07828af97d29a46b02a12edf2044edb16a4464103134e591259` | Nets vs. Pistons (moneyline) | false | store `market.discovered` raw |
| `0x56c5f19d62034ac066611d5df04632540c8039a09954ab6568f99a034544dd0c` | Knicks vs. Pelicans (moneyline) | false | store `market.discovered` raw |
| `0x57dd9ccd07ac811dda9851ff9c50d78098b00c1cfce0a02b65ac8ecdc8133fc1` | Bucks vs. Rockets (moneyline) | false | store `market.discovered` raw |
| `0x65fc5733d1b7b41a249a7e17dd6a35e6007182ace5530424ce58324f33675928` | Timberwolves vs. Jazz (moneyline) | false | store `market.discovered` raw |
| `0x6c4147a4e23b69b1e16b246950eb02a86d9fd5ae90fc7631b1f39768287d2517` | Nuggets vs. Trail Blazers (moneyline) | false | store `market.discovered` raw |
| `0x707560d7f159dca9b12aaa9d60ed20923a9c72c331f09ee197a9ddb9b10c51e9` | Knicks vs. Rockets (moneyline) | false | store `market.discovered` raw |
| `0x7fb9e8ec739ac0fdfabb812fc2cc6ae13d0f6ee8573144e77db2377f72fe3e81` | Mavericks vs. Nets (moneyline) | false | store `market.discovered` raw |
| `0x96e5cafb5e1111f3ab229f98ebac5ed814a68199e472622093f9196d80cd0d87` | Raptors vs. Hornets (moneyline) | false | store `market.discovered` raw |
| `0x974a38b4f93084db370f509e0ffb80d2cf254fad9d16ad92a00b658f16f037a4` | Suns vs. Pistons (moneyline) | false | store `market.discovered` raw |
| `0x9f4b6dbb77e70634d5f16539c3616d642e665102823c4c3d9a5ac0c77b32f2e9` | 76ers vs. Magic (moneyline) | false | store `market.discovered` raw |
| `0xa8ccead4371bd83e5c76f65868dc97689db36029c2d34e3cd9c1bb5fcf25ddb2` | Clippers vs. Hornets (moneyline) | false | store `market.discovered` raw |
| `0xa8da8addd1d2564e9922daeeef0da78a354cecc7cd03822fedf2679fe12b58cc` | Heat vs. Grizzlies (moneyline) | false | store `market.discovered` raw |
| `0xb26cc9693faa4bebf40aa1385399084d30ad1373858ce3babb0aafa7d9afd701` | Spurs vs. Raptors (moneyline) | false | store `market.discovered` raw |
| `0xc7119e15b9496d7f3f8ab47d73c09325e5328d7fb30ca22f48e5970a44232248` | Jazz vs. Bulls (moneyline) | false | store `market.discovered` raw |
| `0xca22ae3262f0e66d1414c14cd31a633528adbde6afb89816e0317c16b8b194dd` | Warriors vs. Grizzlies (moneyline) | false | store `market.discovered` raw |
| `0xcfaa352a2fa15a51ba8f6cbe3b08d1ba5f520cec395b18c3836ca650cb60b303` | Spurs vs. Cavaliers (moneyline) | false | store `market.discovered` raw |
| `0xd7585749e8fc3c682f4cd172a26ca640538a9ea5b5d7a0eb871310edb5f0b0f7` | Kings vs. Thunder (moneyline) | false | store `market.discovered` raw |
| `0xde2e252764f469ce662352721277f3a993822aa61412d4841b769ee7f43f1804` | Pelicans vs. Lakers (moneyline) | false | store `market.discovered` raw |
| `0xe1ee6ce5990b21a804fac4cb5af747c7ba3d1c1180eed0352fa16523ffa0c187` | Wizards vs. Celtics (moneyline) | false | store `market.discovered` raw |
| `0xe6fc14e568c05a00cffd3ecdc505d0128a65420df66f078368b7d51a5b0bc784` | Wizards vs. Celtics (moneyline) | false | store `market.discovered` raw |
| `0xf9f6d8a0f8aeb6ae6b18501ff3da039b07f1c7b9c41a3c8c68233b6cc2d06fce` | Cavaliers vs. Magic (moneyline) | false | store `market.discovered` raw |
