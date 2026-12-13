# CLOB market WebSocket: answers to book-storage questions RQ-B1 to RQ-B5

Asked by `docs/plans/phase1-book-storage.md` section 8.1. Builds on `docs/polymarket/clob-market-websocket.md` and `tests/fixtures/clob_ws/README.md` (W-PAIR, W-MIRROR, W-TRADEPAIR, W-TICK, W-ONE, W-RESUB, W-SENTINEL). Nothing here was captured live; this is documentation, contract-source and SDK reading. All dates checked 2026-12-13.

Confidence key: verified (official doc/source states it, or settled by the spike), likely (inference from official material), unknown.

## Time-critical finding (affects the plan regardless of RQ answers)

The NEX matching engine and WebSocket stack cut over on **2026-12-14** (tomorrow relative to this note). Official: "Now: `book` and `price_changes[]` ... have no `epoch` or `seq`. December 14, 2026 (NEX cutover): both keys appear." On 2026-12-29 (15:00-16:00 UTC) the deprecated `hash` becomes an empty string (key stays). Consequences:
- Parsers/storage must tolerate new `epoch` (string UUID) and `seq` (int) keys on `book` and on each `price_changes[]` entry, and an empty `hash`.
- Every spike fact (W-MIRROR, W-PAIR, W-TRADEPAIR, W-TICK, W-DRIFT, book-after-trade rates) was measured on the OLD engine. Docs say NEX sends "a full `book` for each outcome after trades, and when a market is created, cleared, or closed", so book snapshot volume may rise. Docs say "NEX serves the same CLOB API routes and payloads" and the compatibility note says "If you only read `best_bid_ask`, `last_trade_price` or `tick_size_change`, nothing changes". Re-run the mirror/precision scan on post-cutover data before trusting it.
- NEX sync rules (official) are useful for the book store: per-asset cursor `(epoch, seq)`; a `price_changes[]` entry is applied only if `seq == cursor+1`; `seq <= cursor` is a duplicate; a gap or epoch change means resync; "Resync: send `unsubscribe` then `subscribe` for the asset, or reconnect. Drop that asset's entries until its `book` arrives." The subscribe snapshot is unsequenced (comes from a cache).

## RQ-B1 Precision

**Answer.**
- Price: at most **4 decimals** in orders. Official tick table (place-orders page):

| Tick | Price decimals | Size decimals | Amount decimals |
|---|---|---|---|
| 0.1 | 1 | 2 | 3 |
| 0.01 | 2 | 2 | 4 |
| 0.005 | 3 | 2 | 5 |
| 0.0025 | 4 | 2 | 6 |
| 0.001 | 3 | 2 | 5 |
| 0.0001 | 4 | 2 | 6 |

  So **0.0001 is a documented tick** (also 0.0025 and 0.005, which the old WS notes did not list; spike only saw 0.01 and 0.001). Max price decimals = 4. Verified (docs; "These six are the only tick sizes the page lists"). The docs do not say whether every listed tick is live on production markets; the spike saw only 0.01 -> 0.001.
- Order size is limited to 2 decimals at placement ("Round the share quantity down to Size decimals"), but **resting/book sizes and trade sizes can have up to 6 decimals**: the docs' own `last_trade_price` example has size `"219.217767"`, and the spike has a 6-decimal trade. Reason: the exchange contract works in integer base units; the official py-clob-client `to_token_decimals(x)` is `int(round(x * 10**6))`, i.e. shares and collateral are both 6-decimal (1e6) integers. Partial fills subtract base-unit amounts from a resting order, so remaining size is a whole number of millionths. Confidence: likely for "never more than 6" (contract/SDK evidence; no doc states the WS bound explicitly). The WS docs state only that price/size are `DecimalString` with no declared max.
- `best_bid` / `best_ask`: same grid as price (<= 4 decimals) plus the sentinels `"0"` and `"1"` (W-SENTINEL, spike-verified).
- Mirror prices: 1 - p of a 4-decimal price is still 4-decimal, and 1 - p stays on the same tick grid for every listed tick (0.0025 and 0.005 divide 1). So mirror derivation never needs more than 4 decimals.
- Internal contract price uses 1e18 fixed point (`CalculatorHelper.ONE = 10**18`), which is internal; the WS shows the human decimal.

**Empirical evidence (coordinator's read-only scan, 2026-12-13, raw WS text of 3,504,327 book/trade/tick events in the 3 h store; Sunday NFL/NBA/soccer, 280-380 tokens).** Max decimals: price 3 (histogram by decimals: 1 dp 1.12M, 2 dp 10.5M, 3 dp 1.18M); `best_bid`/`best_ask` 3; `last_trade_price` inside `book` messages 3; `tick_size` 3 (only 0.01 and 0.001 seen); size 6 (0 dp 6.76M, 1 dp 747k, 2 dp 5.30M, 3 dp 27, 4 dp 30, 5 dp 151, 6 dp 1,161; e.g. `1521.126758`). Nothing above 6. This matches the documentary bound: sizes reach 6 dp (partial-fill remainders), prices were at most 3 dp in this sample (the 4-dp ticks 0.0025/0.0001 did not occur in 3.5M events, so they are rare or unused on sports markets). Also 753 `book` messages had `last_trade_price` equal to the empty string `""`, so that field must be parsed as optional (empty string = no trade yet; consistent with the REST "0.5 placeholder with empty side" behaviour for never-traded tokens, likely). Status for RQ-B1: sizes <= 6 dp and prices <= 4 dp are now empirically (sample) and documentarily consistent; confidence verified for the sample, likely in general.

**Plan impact.** Integers in millionths (1e6) are sufficient for both price (4 dp needs 1e4) and size (6 dp). Keep R8's fatal stop on >6 decimals. No plan change expected, but note ticks 0.0025/0.005 exist on paper; do not assume prices are multiples of 0.001.

**Empirical check (settles it).** Read-only scan of every `price`, `size`, `best_bid`, `best_ask`, `old_tick_size`, `new_tick_size` string in the 3.5M events: max decimals per field and the set of distinct `tick_size` values (arrays carry `tick_size`, W-ARRAYSHAPE). Also check prices vs the market's current tick (price % tick == 0). Also scan for exponent notation (`e-`), leading `+`, or trailing-zero variants (`"0.630"` is seen in `last_trade_price` of array elements, so decimal strings are not canonical; parse with Decimal, never compare strings).

## RQ-B2 Mirror guarantee

**Answer.**
- Spike evidence (already settled, not repeated): W-MIRROR (opening dumps, 0 levels differ), W-PAIR (all 355,691 `price_change` frames carry exactly 2 entries, one per token, in the same frame), and the drift table in the fixtures README where every in-flight mismatch comes as a mirrored pair in one frame (e.g. BUY 0.24 x 60 on one token, SELL 0.76 x 60 on the other). Note W-PAIR is a structure check; W-MIRROR per-level equality was checked on dumps, not (as far as the README says) on every delta frame. The coordinator's 3.5M-event scan should check that.
- Mechanism (official + contract source). The exchange is one CTF Exchange with outcome token pairs. `Trading.sol::_deriveMatchType`: BUY vs BUY = MINT, SELL vs SELL = MERGE, otherwise COMPLEMENTARY. `CalculatorHelper._isCrossing`: BUY/BUY crosses when `priceA + priceB >= ONE`; SELL/SELL when `priceA + priceB <= ONE`. So a BUY of token A at p is economically a SELL of token B at 1-p and the matching engine treats them as crossing at that complement. Docs (prices-orderbook): "Since $0.60 + $0.40 = $1.00, the orders match"; "1 pUSD of collateral creates a complete set ... The reverse operation can merge a complete set back." The CLOB matching itself is off-chain and closed source, so the docs do not state that the *displayed* books are literally one shared structure. Official REST examples (trading/orderbook page) show Yes bid 0.01 x 2116131.59 vs No ask 0.99 x same size. Third-party (unverified): SDK docs say each BUY of outcome 1 at X is simultaneously visible as a SELL of outcome 2 at 1-X.
- NEX docs strengthen it: "Each market has one counter, shared by both outcome tokens ... A YES change and its mirrored NO change share the same `seq`", and the two entries of a level change appear in one `price_changes[]` message. That implies the engine emits the pair from one level change (structural), at least after cutover. Verified from NEX doc text; the same design is likely already true of the old engine given W-PAIR.
- negRisk: the exchange contract is the same logic with a different `verifyingContract` and a NegRiskAdapter for conversion (neg-risk page: "A No share in any market can be converted into 1 Yes share in every other market"). Each sub-market (e.g. one soccer outcome) is still its own Yes/No pair with its own `conditionId`; conversion links sub-markets, but the docs do not say the CLOB treats a pair differently, and they say nothing on the orderbook for neg risk. Likely the mirror holds per pair. Not verified by docs. Does not mean the three Yes books relate to each other; they do not mirror each other, only each Yes mirrors its own No. The spike's Dortmund-win and Leverkusen-win Yes/No markets (fixtures) are separate-market moneylines and may be negRisk; the fixtures README does not record the `negRisk` flag, so negRisk-specific evidence is not in the spike.
- Known cases where the two tokens' data are NOT identical (confirmed from spike, none break the mirror in principle):
  1. Unprompted `book` snapshots are per token, with separate `hash`/`timestamp`; a snapshot for A can arrive without one for B (W-BOOK: 1,704 unprompted). Mirror holds at equal time, not on arrival order between the two frames.
  2. W-SNAPCHECK: 16 of 1,732 same-connection snapshot pairs were non-exact against delta reconstruction (1 level, up to 3), so a delta-built book can diverge from the snapshot per token; whether the other token diverged identically is not recorded.
  3. Sentinels: empty-bid on A is `best_bid "0"`, and mirrors to `best_ask "1"` on B (W-SENTINEL, 22,590 pairs). Do not mirror `"0"` to `"1"`-p arithmetic blindly: treat as empty side.
  4. Crossed local books (58 episodes) are in-flight artefacts of splitting one event over two frames, on both tokens simultaneously.
  5. Tick change: `tick_size_change` is sent per token (two messages each, W-TICK); both tokens' ticks must be treated as equal.
- Unverified possible divergences: price on token B is exactly 1-p only if every order lives on the shared tick grid; with a tick change mid-book, an old 2-decimal level still mirrors fine. No known case of an order resting visible on only one token.

**Confidence.** Mirror of levels in a binary pair: verified for opening dumps, spike-consistent for deltas, mechanism likely; exactness in every frame (including negRisk and post-NEX): likely, not verified.

**Plan impact.** Recording one token's book and deriving the other is supported, with the derived book defined as price 1-p, same size, bid<->ask. Keep the negRisk exposure explicit: the plan should either test negRisk pairs in the scan or keep a flag to record both books for negRisk markets until confirmed. Because of the NEX cutover, plan a re-verification after 2026-12-14.

**Empirical check.** Offline, over the 3.5M events: (a) per `price_change` frame, entry B must equal entry A with `price -> 1-price`, same `size`, opposite `side`, and `best_bid_B == 1 - best_ask_A`, `best_ask_B == 1 - best_bid_A` (with sentinels `0`<->`1`); count violations by market type and by `negRisk` flag (Gamma `/markets` field `negRisk`, read-only, one call per market). (b) Per `book` pair of a market closest in time, compare level sets after mirroring. (c) Rebuild each token independently from deltas and compare mirrored books at every frame. Do the same on one post-2026-12-14 live-spike capture.

## RQ-B3 Single-token subscription

**Answer.**
- Docs: subscription takes "one or more outcome IDs", and per asset the server delivers `book`, `price_change`, `last_trade_price`, `tick_size_change` (+ `best_bid_ask` with the custom flag). There is no statement about sibling-token entries leaking in. Verified from docs that delivery is per subscribed asset; the sibling behaviour is not documented for the current engine.
- NEX sequencing page: "a one-token subscription still sees contiguous numbers" because YES and NEX mirror entries share a `seq`. Also the search summary of that page says a one-token subscriber receives just its own entry (the page text I read did not state it as plainly; treat as likely). This is for post-cutover behaviour.
- `last_trade_price` for the sibling: not documented. Spike W-TRADEPAIR shows each trade prints on exactly one token (483/383 split), so a one-token subscriber would miss trades that print on the sibling unless the server delivers them. Likely the server filters by `asset_id`, so the missing trades are real (about 45%).
- The spike has the answer if a one-token run exists: W-ONE is UNSETTLED in the README, so no.

**Confidence.** unknown for trades; likely that only the subscribed token's entries arrive.

**Empirical check.** Live-spike (read-only, outside tests, `@pytest.mark.live` pattern): subscribe to token A only of one liquid market, and in parallel a second connection with both tokens as control. Run 10 min. Count on the single connection: `price_change` entries with `asset_id == B`, `last_trade_price` with `asset_id == B`, `book` for B. Compare `transaction_hash` sets from `last_trade_price` between the two connections; any trade missing from the single connection printed on B. Repeat after 2026-12-14.

**Plan impact.** If B-entries are not delivered, strategy C loses about 45% of trades (OA1 breaks); keep strategy B.

## RQ-B4 Which token a trade prints on; meaning of `side`

**Answer.**
- `side` in `last_trade_price` is documented as **"From taker's perspective"** (enum BUY/SELL) in the official AsyncAPI-rendered market page (docs.polymarket.com/api-reference/wss/market). Verified (official). So side relative to `asset_id`: BUY means the taker bought that `asset_id`; SELL means the taker sold that `asset_id`. The market-channel prose page does not explain `side`; only the API reference page does. (`price_change.side` has no description; spike W-ABS shows it is the book side of the level: BUY = bid level, SELL = ask level.)
- What decides the token: not documented. Likely the token of the taker's order (the one whose order crossed the book, with the maker side being the complement or an actual order on that token), consistent with complementary/mint/merge matching where one trade can involve orders on either token. Hypothesis, unverified: a taker that buys Yes prints on Yes; a taker that buys No prints on No, so the printed token reveals which outcome the taker chose.
- `fee_rate_bps` on `last_trade_price` is "deprecated, not the fee charged" (always 0 per v2-migration page).
- Casing: the AsyncAPI JSON lists lowercase enum for `price_change.side` in one spec but real frames and examples are uppercase; normalise case.

**Confidence.** side = taker: verified (docs). Token selection rule: unknown.

**Empirical check.** For ~200 trades from the recorded capture, fetch the Data API `/v2/trades?condition=<id>` rows (public, read-only) and join on `transaction_hash`: compare `token_id`, `side`, `outcome` with WS `asset_id`/`side`. If Data API rows list the taker's token and side, they should equal the WS values. Where one tx has several fills, expect multiple rows. Also check at what price a MINT-type trade prints: if the trade on Yes at 0.65 was a taker buying No at 0.35 against a maker buying Yes at 0.65, the WS would print Yes BUY... (the test will show the rule).

**Plan impact.** The trade-equivalence argument for BS15 should use `side` as taker side and equate (token A, BUY, p) with (token B, SELL, 1-p) only after the empirical join confirms; economically they are the same exposure but a printed token is not guaranteed to be the same for both takers.

## RQ-B5 Unsubscribe + subscribe for one token

**Answer.**
- Documented operations on an open connection: `{"assets_ids":[...],"operation":"unsubscribe"}` and `... "operation":"subscribe"`; "These frames update only the outcome set for the current market-stream connection"; a later `subscribe` "always sends a `book` snapshot for each outcome ID it adds" (ignores `initial_dump`). Verified (docs; mid-stream subscribe also spike-settled, W-SUBOP/W-ARRAY: the reply is an array of `book` for exactly the added tokens).
- Unsubscribe followed by subscribe for a single token as the resync method is **officially documented** in the NEX sync rules ("Resync: Send `unsubscribe` then `subscribe` for the asset, or reconnect. Drop that asset's entries until its `book` arrives"). So the design is supported by Polymarket itself; this answers W-RESUB's unsubscribe half for post-cutover and strongly suggests it works on the old engine too.
- Open details (unknown): whether the reply to a single-token subscribe is an array with one element or a single object (parse both); whether in-flight `price_change` entries for that token arrive between unsubscribe and the new book (the NEX rule says to drop them until the `book`); whether the new book can come from a cache that is slightly stale (docs: the subscribe snapshot is "unsequenced ... comes from a cache"); behaviour of subscribing an already-subscribed token without unsubscribe (W-RESUB UNSETTLED).
- After NEX cutover the subscribe snapshot is unsequenced, so the cursor resets to `("", 0)` and the first sequenced entry adopts its `(epoch, seq)` without resync.

**Confidence.** verified (documented procedure); reliability and latency unverified.

**Empirical check.** Live-spike: with 2 subscribed tokens, unsubscribe A, wait 1 s, subscribe A; record whether exactly one `book` (for A only) arrives, its latency and shape, whether B's stream continues uninterrupted, and any B `book`. Repeat 20 times. Variant: subscribe A again without unsubscribe, to settle W-RESUB.

## Unknowns (consolidated)
- Whether WS price/size can exceed 6 decimals (not documented; contract and SDK say 1e6 base units).
- Which listed ticks (0.005, 0.0025, 0.0001) occur in live markets.
- Mirror exactness per frame, and for negRisk pairs; post-NEX behaviour.
- Sibling `price_change`/`last_trade_price` delivery on a one-token subscription (current engine).
- Rule for which token a trade prints on.
- Behaviour on repeated subscribe of an already-subscribed token.

## Sources (checked 2026-12-13)
- https://docs.polymarket.com/market-data/websocket/market-channel
- https://docs.polymarket.com/market-data/websocket/overview.md
- https://docs.polymarket.com/api-reference/wss/market.md (`side`: "From taker's perspective"; `price_change.size`: "New aggregate size (0 means level removed)")
- https://docs.polymarket.com/trading/place-orders.md (tick/precision table, rounding rules)
- https://docs.polymarket.com/trading/orderbook.md
- https://docs.polymarket.com/concepts/prices-orderbook.md
- https://docs.polymarket.com/advanced/neg-risk.md
- https://docs.polymarket.com/nex/market-feed-sequencing.md (and non-.md page)
- https://docs.polymarket.com/nex/overview.md
- https://docs.polymarket.com/nex/whats-different.md
- https://docs.polymarket.com/v2-migration.md
- https://docs.polymarket.com/developers/CLOB/websocket/market-channel-migration-guide
- https://raw.githubusercontent.com/Polymarket/ctf-exchange/main/src/exchange/mixins/Trading.sol (match type derivation)
- https://raw.githubusercontent.com/Polymarket/ctf-exchange/main/src/exchange/libraries/CalculatorHelper.sol (ONE = 10**18, crossing rules)
- https://raw.githubusercontent.com/Polymarket/py-clob-client/main/py_clob_client/order_builder/helpers.py (`to_token_decimals`, 1e6)
- Unverified leads: https://www.mintlify.com/Polymarket/ctf-exchange/how-it-works (HTTP 410 on fetch; only seen in search snippets), third-party SDK READMEs on mirrored books.
- Not fetched: `py_clob_client` constants file (did not contain `ROUNDING_CONFIG`); the 0.0001 etc. table is from the official docs only.
