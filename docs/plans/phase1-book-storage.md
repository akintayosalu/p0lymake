# Plan: Phase 1 book storage (band recording, compact tables, retention)

Status: **Approved by the operator for implementation** (2026-12-13).
- The direction ("option (a)") is OA1 to OA6.
- The operator's review on 2026-12-13 added the removal decisions RA1 to RA6 and picked every open question (OQ1 to OQ12, 0.2).
- The research note `docs/polymarket/clob-ws-book-storage-rq.md` (2026-12-13) is folded in; it covers the NEX cutover on **2026-12-14**, which adds an exchange `(epoch, seq)`.
- Remaining non-blocking items: RQ-B6 (research) and the operator's choice of a fresh `data_dir` at R1.

Author: planner, 2026-12-13 (written against `main` at `d9574a7`; revised three times the same day).
Architecture refs: `docs/architecture.md` (components 1, 3 and 9; Build phases 1 and 3), `CLAUDE.md` hard rules 1 to 6.
Plan refs: `phase1-foundation.md` (O4, O6, O7, O9, O12, CF2, CF3, CF4, CF7), `phase1-discovery.md` (OD2), `phase1-marketdata.md` (MD1, MD2, MD3b, MD7, MD8, MD9, MD9b, MD10, MD12, CF13, CF15, CF16, CF17, CF20, S2, S4, S5, S6, S8, S10, S11, S13, S14), `phase1-runner.md` (RN1, RN3, RN5, RN6, RN7, ST2).
Research refs: `docs/polymarket/clob-ws-book-storage-rq.md`, `docs/polymarket/clob-market-websocket.md`, `docs/polymarket/gamma-sports-markets.md` (`negRisk`), `tests/fixtures/clob_ws/README.md`.

---

## What it does (plain language)

The first real run wrote about 2.5 GB an hour, 99% of it order-book data in wide JSON rows. The recorder could not keep up and triggered about 1,260 whole-connection resyncs in 3 hours. This plan **replaces** the book path rather than adding a second one.

**Recorded from now on:**
- **Every trade, from both tokens of each market, forever,** stored as printed.
- **For books:** the best bid and ask on every recorded change, plus the depth within 5¢ of the best price on each side.
  - For ordinary two-outcome markets (NFL, NBA) only the first outcome's book is recorded; the other is its exact mirror and is derived.
  - For negRisk markets (soccer three-way moneylines) both books are recorded until a mirror check proves them.
  - When the best price moves and an old level comes into the band, market data writes it from its live book, so a rebuilt book is exact within 5¢.
- **Moneylines only**, in discovery and market data.

**Uses Polymarket's new sequence numbers.** From 2026-12-14 (NEX), every book change carries an exchange `(epoch, seq)`. Market data checks them live, so a lost message is detected exactly and only that token is resynced. They are also stored on each band row.

**How it is stored:** three small tables with integer columns.
- Token, run and epoch become small numbers held in lookup tables.
- Prices and sizes are exact integers in millionths.
- There are no per-row UUIDs and no extra indexes.
- A change costs about 75 bytes instead of about 2,000.
- Writes are batched. An overflow resyncs only the tokens that lost data.
- Book rows older than 30 days are deleted. Discovery, lifecycle, trades and feed status are kept forever.

**Removed (deleted, not kept beside the new path):**
- the old book events `book.snapshot`/`book.delta`, with their goldens, factories and tests
- all raw book text recording (raw retention, and no raw-frame option; `scripts/spike_capture.py` remains the tool for raw WS captures)
- store format 1 (the new store opens format 2 only and points to a git tag for reading old files)
- spread and total line selection (ranking, liquidity floor, sticky picks)
- the "subscribe one token" option
- spreads and totals from discovery's defaults
- the whole-connection overflow resync
- the unused book `hash` parsing
- **the guess-based drift detector (MD7)**, made redundant by the exchange sequence numbers, with its settings, counters, reasons, fixture and tests

**Not touched:** the 3-hour test store at `/Volumes/poly/polymake-3h` stays as an archive, and the operator tags `d9574a7` as `store-format-1`.

**Also:** a post-cutover capture (the operator's current run at `/Volumes/poly/polymake-nex`) re-checks the earlier WS findings before the tests depend on them.

**Size:** my estimate is roughly 0.25 to 0.4 GB per realistic Sunday (section 5); the next run measures it.

---

## 0. Decisions

### 0.1 Facts

| Id | Fact | Source |
|---|---|---|
| F1 | Store 7.3 GB, 3.51M events in 3h04m; growth 2.1 to 2.8 GB/hour. `book.delta` 1.0 to 1.3M/hour over 280 to 380 tokens. Book events are 98.7% of bytes. | live run 2026-12-13 |
| F2 | About 2,080 B on disk per event; `raw` about 597 B, stored twice per two-token frame; plus text ids, JSON keys, duplicated envelope fields, a random-UUID UNIQUE index, `hash`, `is_snapshot` and 3 indexes not led by the token. | live run |
| F3 | Needed per change: token, price, side, new size, exchange ts, receive ts, a sequence, best bid/ask, about 40 to 60 B. | live run |
| F4 | 17 bus stalls on `store.recorder`; 1,260 whole-connection `RESYNC_REQUESTED(backpressure)` (about 216 tokens each, about 17 KB rows); about 42k snapshots in hour 1; one delta written 12.5 s after its exchange time. | live run |
| F5 | Distance of changes from the best price: at best 13%, within 2¢ 30%, 2 to 5¢ 21%, 5 to 10¢ 11%, over 10¢ 25%. **About 64% are within 5¢.** | live run, 26,230 samples |
| F6 | Trades: 1,000 to 1,350/hour at about 1 KB. | live run |
| F7 | No wallets on the WS. Book data serves Phase 3 and watchers. Depth history cannot be fetched later. | W-NOWALLET |
| F8 | Old engine: every `price_change` frame has 2 entries, one per token (W-PAIR). The books mirror (W-MIRROR, on opening dumps). Each trade prints on one token, which varies (W-TRADEPAIR 483/383). | spike S2 |
| F9 | `local_seq` (market data's `SeqCounter`) restarts at 1 every process run. | code, CF2 |
| F10 | Discovery has no spread- or total-specific code (only the filter at `discovery/mapping.py:117` and `MarketInfo.sports_market_type`). Gamma events carry `negRisk`, which is not parsed today. | grep, gamma note |
| F11 | **NEX cutover 2026-12-14:** `book` and every `price_changes[]` entry gain `epoch` (string) and `seq` (int). One counter per market, shared by both tokens, so a change and its mirror share a `seq`. Official sync rule: apply iff `seq == cursor + 1`; `seq ≤ cursor` is a duplicate; a gap or epoch change means resync (unsubscribe + subscribe for the asset) and dropping its entries until its `book`. The subscribe snapshot is unsequenced (from a cache): the cursor resets to `("", 0)` and the first sequenced entry is adopted. NEX may send a full `book` per outcome after trades. `hash` becomes `""` on 2026-12-29. The current parser ignores unknown keys. | research (verified, docs) |
| F12 | Precision: documented ticks are 0.1, 0.01, 0.005, 0.0025, 0.001 and 0.0001, so prices have at most 4 dp. Sizes are 1e6 base units, so at most 6 dp. The 3 h store had prices of at most 3 dp, sizes of at most 6 dp, and ticks 0.01/0.001. 753 `book` messages had `last_trade_price` `""`. Prices are **not** necessarily multiples of 0.001. | research (verified docs + 3.5M-event scan) |
| F13 | The mirror is likely structural (CTF mint/merge; NEX's shared seq per pair). Verified on opening dumps, not on every delta, and not for negRisk. | research (likely) |
| F14 | RQ-B3: unknown whether a one-token subscription receives the sibling's trades. RQ-B4: `last_trade_price.side` is **the taker's side** (verified); which token a trade prints on is undocumented. | research |
| F15 | RQ-B5: unsubscribe + subscribe per asset is the documented resync. A single-token reply may be an array or an object. | research (verified) |
| F16 | The operator's local (uncommitted) `config/phase1.toml` currently points at `/Volumes/poly/polymake-nex`, with moneylines-only scope, raw on and `min_free_disk_gb = "5"`. That is the **F1 capture run on the current code** (format 1, with legacy events and raw), spanning the cutover. | operator 2026-12-13 |

### 0.2 Operator decisions

**Direction, "option (a)", 2026-12-13:**

| # | Decision | Where |
|---|---|---|
| OA1 | Keep every trade, always. | unchanged path |
| OA2 | Best bid/ask on every recorded change, plus depth within a band (default 5¢ per side, config). | E1, M3, M5 |
| OA3 | Moneylines only by default. *(Amended by RA3 and RA5.)* | M1, M2, D1 |
| OA4 | Compact tables, a token lookup, no per-row UUID or unique index, token-and-time keys, no duplicated fields. *(Raw: deleted entirely by OQ10.)* | section 3, T1 |
| OA5 | Batched writes; targeted resyncs; no full token list per resync if CF13 survives without it. | M5, M6, T1, T4 |
| OA6 | Delete book data older than N days. Keep discovery, lifecycle, trades and `feed.status` forever. | T3, R1, R3 |

**Revision, "replace, don't add", 2026-12-13:**

| # | Decision | Where |
|---|---|---|
| RA1 | Delete the legacy book event types and everything that exists only for them (raw retention, `strip_book_raw`, legacy mapping, goldens, factories, fixtures, tests). | E2 (final), M4, M5, T4, R2, I1 |
| RA2 | Delete store format-1 support. Format 2 only; others are refused with the file, the format and how to read it (plain SQL or tag `store-format-1`). The 3 h store is untouched. The operator tags `d9574a7`; agents never push tags. | T1, O1, R4 |
| RA3 | Delete spread and total line selection from market data (ranking, `min_liquidity`, `_top_lines`, sticky, their tests and config). | M1, M2 |
| RA4 | Delete `tokens_per_market` (option C). | M1, M2 |
| RA5 | Discovery's default `market_types` is `{"moneyline"}`; no spread- or total-only code exists (F10). | D1 |
| RA6 | Delete the whole-connection overflow resync and its tests. | M5, M6 |

**Open questions, all decided 2026-12-13:**

| # | Decision |
|---|---|
| OQ1 | **B:** subscribe both tokens, record `outcomes[0]`'s band book, record all trades from both. |
| OQ1b | **Yes:** `both_books = "neg_risk"` is the default. |
| OQ2 | `book_retention = 30 days`. |
| OQ3 | `synchronous=NORMAL`. |
| OQ4 | No converter; a fresh `data_dir`. |
| OQ5 | The snapshot rule (skip snapshots unchanged within the band; 10 min refresh). |
| OQ6 | Receive-time `ts` for frame-derived events. |
| OQ7 | Keep the `feed.status` shape. |
| OQ8 | The band is an absolute 5¢ at every price. |
| OQ9 | Spread and total trades are no longer recorded from the WS. |
| OQ10 | **Delete** optional raw-frame recording: no `record_raw_frames`, no `book.raw_frame` event, no raw-frame measurement key. `scripts/spike_capture.py` remains the raw-capture tool. |
| OQ11 | **Delete** the MD7 drift backstop and everything that exists only for it. |
| OQ12 | **Confirmed:** a missing `seq` is applied as unsequenced while no cursor is set, and is a gap once one is set. |

### 0.3 Design decisions

| # | Decision | Why |
|---|---|---|
| BS1 | **What is on the bus is what is stored.** Market data publishes band events only. The store writes them to dedicated tables in the same `append_many` transaction. Everything else stays JSON in `events`. | Replay parity; rule 4. |
| BS2 | Band semantics follow P1 to P5 and BR1 to BR4 (2.5). The replay fold `BandBook` lives in `events/book.py`. | One shared definition. |
| BS3 | **Store key and loss check: `local_seq` per (token, run).** Band payloads carry `run_id`, mapped to a DB-assigned `run_no`. Not the exchange `seq`, because subscribe snapshots are unsequenced (F11) and band filtering leaves holes in a token's recorded exchange seqs. | Keys never collide across restarts (F9). The loss check is exact over recorded rows. |
| BS4 | Exact integers in millionths for prices, sizes, best bid/ask and band width. More than 6 dp gives `invalid_level`, and MD12 if it persists. | F12 |
| BS5 | Derived `event_id` = `uuid5(BAND_NS, f"{token_id}:{run_id}:{local_seq}")`; `source` `marketdata`; no correlation or causation id. | No UUID per row. |
| BS6 | The `ts` of frame-derived events is the receive time (OQ6). | F3, F4 |
| BS7 | **Snapshot rule:** record when the token is awaiting, when its band differs, or when the last recorded snapshot is at least 10 min old; otherwise count `snapshot_unchanged` (OQ5). | NEX may send a book after every trade (F11). |
| BS8 | Entries for awaiting tokens are dropped (as in the NEX rule). | F11 |
| BS9 | **Targeted backpressure:** drop the newest frame, scan its book asset ids, and resync only the affected tokens that are not awaiting. The `feed.status` shape is unchanged (OQ7). | OA5 |
| BS10 | `synchronous=NORMAL`, cache 64 MiB (OQ3). | USB flash |
| BS11 | `book_retention = 30 days`, run hourly in bounded steps (OQ2). | OA6 |
| BS12 | No converter; a fresh `data_dir`. Old data is read with plain SQL or tag `store-format-1` (OQ4). The next run on the new code uses a fresh `data_dir` chosen by the operator at R1: **neither** `/Volumes/poly/polymake-3h` nor `/Volumes/poly/polymake-nex` (the F1 capture). | RA2, F16 |
| BS13 | **No raw book text is recorded in any form** (OQ10). Raw WS captures use `scripts/spike_capture.py`. | OA4, RA1 |
| BS14 | Moneylines only in market data and discovery (OQ9, RA3, RA5). | OA3 |
| BS15 | **Book tokens (OQ1 = B, OQ1b = `"neg_risk"`).** Subscribe both tokens, record all trades, and record `outcomes[0]`'s band book. `both_books`:<br>• `"never"`: one book per market<br>• `"neg_risk"` (default): both books where `neg_risk` is true or unknown<br>• `"always"`: fallback A<br>The code path is the same; only the per-token `records_book` flag changes. | W-TRADEPAIR, RQ-B3, F13 |
| BS16 | Measurement: `record_bytes`, `level_rows`, book rows/h, book bytes/day, book share, resyncs/h, drops/h, overflow counters, rows deleted and mirror counters. | Size and mirror check. |
| BS17 | The band is an absolute 5¢ at every price (OQ8). | OA2 |
| BS18 | **Exchange sequencing.** A per-asset cursor `(epoch, seq)` is reset to `("", 0)` on connect, resync and unsequenced snapshot. Per entry:<br>• `seq == cursor+1`, or the cursor is unset: apply and advance.<br>• `seq ≤ cursor`, same epoch: duplicate, ignored (`duplicate_entry`).<br>• `seq > cursor+1`, or another epoch while the cursor is set: `RESYNC_REQUESTED(SEQ_GAP, detail "gap"/"epoch")` for that asset.<br>• A `book` with `(epoch, seq)` replaces the book and sets the cursor.<br>Band events carry `exchange_epoch`/`exchange_seq`; the store keeps them (epoch via a lookup table). | Exact gap detection (F11). |
| BS19 | **Missing `seq` (OQ12):** an entry without `seq` is applied as unsequenced while the token has no cursor (`unsequenced_entry`), and is `SEQ_GAP` with detail `"unsequenced"` once it has one. | Pre-cutover frames or a regression never crash. |
| BS20 | **Drift backstop deleted (OQ11):**<br>• `check`, `Match`, `Mismatch`, `Crossed`, `DriftBackstop`, `_reported` and `_is_crossed` in `book.py`<br>• the drift path of `on_tick`<br>• the config `drift_backstop` and `min_resync_interval`<br>• the stats `bbo_mismatch_*` and `crossed_*`<br>• `FeedReason.BBO_MISMATCH`/`CROSSED_BOOK`<br>• `drift_cases.jsonl` and its tests<br>The exchange best bid/ask stays on every band delta row for offline checks. | BS18 replaces it. |
| BS21 | **Mirror check:**<br>• **Live:** market data checks every two-entry frame (entry B equals entry A with 1 − p, the same size, the opposite side and the best prices mirrored; the sentinels 0 and 1 mirror arithmetically) and counts `mirror_ok`/`mirror_violation` per `neg_risk` class.<br>• **Offline:** `scripts/check_mirror.py` runs the research checks (a) to (c) over a `ws.jsonl` capture from `scripts/spike_capture.py`.<br>The results decide whether `both_books` moves to `"never"` or `"always"`. | Settles RQ-B2 on real data. |
| BS22 | **Re-verify spike facts on post-cutover data (F1):** W-PAIR, W-MIRROR, W-TRADEPAIR, the rate of books after trades, seq contiguity, unsequenced subscribe snapshots and the single-token reply shape. | Every spike fact is from the old engine. |
| BS23 | Delete the unused `hash` parsing. | Replace, don't add. |
| BS24 | `MarketInfo.neg_risk: bool \| None = None`, parsed by discovery from the Gamma event's `negRisk`. | Needed by BS15. |

### 0.4 What this supersedes, amends or deletes

| Earlier item | Change |
|---|---|
| O6, CF3, MD9, MD10 (book raw), CF14 raw bullet, RN7, foundation S17 | **Deleted**; no raw book text at all (RA1, OQ10). Discovery and trades keep `raw`. |
| O12 book fields; foundation S5 book types and goldens | **Deleted** (RA1); band events (E1). O12's "no exchange sequence field" is **superseded** by BS18. |
| MD1, MD3b, CF17, S8 ranking criteria | **Deleted** (RA3). |
| MD2, `tokens_per_market` | **Deleted** (RA4); BS15. |
| MD7, CF15's BBO comparison, S6 criteria 6 and 11 to 17, S10 criteria 6 to 11, S2 criterion 9 (`drift_cases`) | **Deleted** (OQ11, BS20); replaced by BS18. |
| MD8, S10 criterion 16, S11 criterion 8 | **Deleted** (RA6); BS9. |
| Foundation S14 (format 1), ADR 0001 schema | **Replaced** by format 2 (RA2, ADR 0002). |
| Discovery OD2 default | **Amended** (RA5). |
| MD9b, CF20 | Realised. |
| CF2, CF13, CF16 | Restated as CF21 and CF22. |

### 0.5 Carry-forward notes

- **CF21 (band replay and gaps):** see 2.5.
- **CF22 (mirror).** For a token with `records_book = false`, the book equals its sibling's with every bid (p, s) becoming an ask (1 − p, s) and every ask becoming a bid. Its best bid is 1 − the sibling's best ask and its best ask is 1 − the sibling's best bid. **Trades are never mirrored or deduplicated:** they are stored as printed, with `side` meaning the taker's side relative to the printed `asset_id`.
- **CF23 (receive time):** frame-derived events carry the receive time in `ts`.
- **CF24 (format-1 data):** read with plain SQL or by checking out tag `store-format-1`.

---

## 1. Goal

**Adds:**
- **`events/`:** micros, band events with run and exchange sequence fields, `BandBook`, `MarketInfo.neg_risk`, `FeedReason.SEQ_GAP`.
- **`contracts/`:** `BookStore`.
- **`discovery/`:** a moneyline default and `negRisk` parsing.
- **`marketdata/`:** band computation, per-run `local_seq`, the exchange cursor, the snapshot rule, receive-time `ts`, targeted backpressure, per-token book recording and the live mirror counters.
- **`store/`:** format 2 tables, `read_book`, retention, counters and ADR 0002.
- **runner:** retention, report keys and the runbook.
- **`scripts/`:** a mirror check and a store benchmark.
- **post-cutover WS fixtures.**

**Deletes:** RA1 to RA6, BS20 (drift), BS13 (all raw book text) and BS23 (hash).

---

## 2. Contracts (define and merge these first)

**Merge gate:** E1 and C1 must be merged before batch 1. The legacy types and the deleted `FeedReason` members still have importers until batch 2 ends, so **E2 deletes them last**, with a removal guard.

### 2.1 Micros (`events/primitives.py`)
- `MICROS = 10**6`.
- `to_micros(d) -> int`: exact, or `ValueError` for more than 6 dp or a non-finite value.
- `from_micros(n) -> Decimal`: the shortest plain form; negative input raises.
- `MicroPrice`/`MicroSize`: at most 6 dp, Decimal or str only (O9).
- Prices are not assumed to sit on any tick (F12).

### 2.2 Band events (`events/book.py`, new)

| Model | Fields |
|---|---|
| `PriceLevel` | `price: MicroPrice`, `size: MicroSize`. Moved here; E2 deletes the old one. |
| `SideLevel` | `side`, `price`, `size`. Replaces `LevelChange`. |
| `BandDeltaPayload` | `token_id`, `condition_id`, `run_id: UUID`, `local_seq ≥ 1`, `exchange_timestamp_ms: int ≥ 0 \| None`, `exchange_epoch: str \| None`, `exchange_seq: int ≥ 0 \| None` (the last applied entry's; both set or both None), `best_bid`/`best_ask: MicroPrice \| None` (exchange-reported, sentinels passed through), `changes: tuple[SideLevel, ...]` (at least 1; size 0 removes), `entered: tuple[SideLevel, ...] = ()` (size > 0). `(side, price)` is unique. |
| `BandSnapshotPayload` | `token_id`, `condition_id`, `run_id`, `local_seq`, `exchange_timestamp_ms`, `exchange_epoch`, `exchange_seq` (None if unsequenced), `band_width: MicroPrice > 0`, `bids` (strictly ascending), `asks` (strictly descending). Sizes > 0. Every level is within `band_width` of its side's best (inclusive). Either side may be empty. |
| `BandDelta` / `BandSnapshot` | `type` `"book.band_delta"` / `"book.band_snapshot"`, `schema_version` 1, `source` `marketdata`, no correlation or causation id, `event_id == band_event_id(token_id, run_id, local_seq)`, `create(ts, payload)`. |
| `BandEvent`, `BandBook` | The alias, and the pure replay fold (BR1 to BR4): `apply`, `has_base`, `run_id`, `bids()`, `asks()`, `best_bid()`, `best_ask()`. |

**Also in E1:** `MarketInfo.neg_risk: bool | None = None` (`events/market.py`), and `FeedReason.SEQ_GAP` in the `RESYNC_REQUESTED` group (`events/feed.py`).

### 2.3 Registry
E1 adds 2 types (9 in total). E2 removes `book.snapshot` and `book.delta` (**7 in total**: `market.discovered`, `market.lifecycle_changed`, `trade.observed`, `feed.status`, `book.tick_size_changed`, `book.band_snapshot`, `book.band_delta`).

### 2.4 Store contracts (`contracts/store.py`, C1)
- **`EventStore` docstring.** Band events go to the book tables in the same transaction and get a `0` entry. `replay` never yields them; `replay(types=[<band type>])` raises `ValueError`. Any other format is refused.
- **`BookStore`:**
  - `read_book(token_id, *, start=None, end=None, batch_size=1000) -> AsyncIterator[BandEvent]`, ordered by (`ts`, `run_no`, `local_seq`)
  - `async delete_book_before(cutoff, *, max_rows_per_step=20_000) -> int`
  - `book_duplicates`
- **`WrittenStats`:** `events`, `body_chars`, `record_bytes` and `level_rows`.

### 2.5 Band and sequence semantics (normative; in the `BandDelta` docstring)

W is the band width and F the full book. On a non-empty side, **band(F)** keeps bids `p ≥ best_bid − W` and asks `p ≤ best_ask + W`, inclusive and exact. **On an empty side, the band holds every price.** `restrict(F)` is F limited to band(F).

**Sequence gate (BS18, BS19, before the producer rule).** Per asset, entries are checked against the cursor in frame order. Only applied entries reach P1. A gap, an epoch change or a missing `seq` with the cursor set resyncs the asset, and its remaining entries are dropped.

**Producer rule** (per book-recorded token, per frame, token based and not awaiting):
- **P1.** Collapse applied changes per (side, price), last one wins. F′ = F with them applied (absolute sizes; 0 removes).
- **P2.** A change is recorded iff its price is in band(F′).
- **P3.** Entered = levels of F′ in band(F′) but not in band(F), excluding recorded changes, at their current size.
- **P4.** If nothing is recorded, nothing is published and no `local_seq` is used. Otherwise one `BandDelta` with the next `local_seq` and the last applied entry's `(epoch, seq)`.
- **P5.** A recorded `BandSnapshot` holds `restrict` of its book, `band_width = W`, and the book's `(epoch, seq)` or None.

A non-recorded token's full book and cursor are maintained the same way; only publishing differs (BS15).

**Replay rule** (`BandBook`):
- **BR1.** A snapshot replaces both sides and sets W, `run_id` and the base.
- **BR2.** A delta with another `run_id`, or with no base, clears the base and is ignored.
- **BR3.** Apply `changes`, set `entered`, then prune bids below `max(bids) − W` and asks above `min(asks) + W`.
- **BR4.** Inside a CF21-valid interval, the state equals `restrict(exchange book)`.

**CF21, gap rule.** For token T and run R, T is valid from a `BandSnapshot` of T in R until the first of:
- a `feed.status` of R naming T with `RESYNC_REQUESTED` (any reason, `SEQ_GAP` included), `UNSUBSCRIBED` or `DISCONNECTED`
- `STOPPED` or `STARTED`
- a band event of T with another `run_id`
- a `local_seq` discontinuity among T's recorded band events in R

Exchange gaps are detected live and recorded as `RESYNC_REQUESTED(SEQ_GAP)`. **Stored `exchange_seq` values have holes from out-of-band changes and must not be used as a gap test in replay.** Book rows and `feed.status` are merged by `ts`; at equal `ts`, `feed.status` sorts first.

---

## 3. Storage schema (store format `"2"`, the only format)

| Table | Columns | Key | Notes |
|---|---|---|---|
| `book_token` | `token_no`, `token_id` TEXT, `condition_id` TEXT | `token_no` INTEGER PRIMARY KEY; UNIQUE(`token_id`) | no UPDATE/DELETE |
| `book_run` | `run_no`, `run_id` TEXT | `run_no` INTEGER PRIMARY KEY; UNIQUE(`run_id`) | no UPDATE/DELETE |
| `book_epoch` | `epoch_no`, `epoch` TEXT | `epoch_no` INTEGER PRIMARY KEY; UNIQUE(`epoch`) | no UPDATE/DELETE |
| `book_event` | `token_no`, `ts_us`, `run_no`, `local_seq`, `is_snapshot` (0/1), `exch_ms`, `epoch_no` (NULL if unsequenced), `exch_seq` (NULL if unsequenced), `best_bid`, `best_ask` (micros; deltas only; sentinels 0 / 1000000), `band_width` (snapshots only) | PRIMARY KEY (`token_no`, `ts_us`, `run_no`, `local_seq`), WITHOUT ROWID | no UPDATE |
| `book_level` | `token_no`, `ts_us`, `run_no`, `local_seq`, `side` (0 bid, 1 ask), `price`, `size` (micros; 0 = removed), `kind` (0 change, 1 entered, 2 snapshot level) | PRIMARY KEY (`token_no`, `ts_us`, `run_no`, `local_seq`, `side`, `price`), WITHOUT ROWID | no UPDATE |
| `events` | unchanged | unchanged | trades, `feed.status`, discovery, tick sizes |
| `meta` | `store_format_version = "2"` | | |

There are no secondary indexes on book tables.

**Opening:** a new file is created as format 2. Any other `meta` value raises `StoreFormatError` naming the path and the format found, with the hint `read it with sqlite3 -readonly (plain SQL) or check out git tag store-format-1`. The file is left unchanged.

**Where each id comes from:**
- **`token_no`, `run_no`, `epoch_no`:** assigned by the database in their lookup tables the first time the store sees that token id, run UUID or exchange epoch. Permanent, never reused.
- **`run_id`:** market data's run UUID (as on `feed.status STARTED`).
- **`local_seq`:** market data's `SeqCounter`, per token per run, from 1, never rehydrated.
- **`exch_seq` / `epoch`:** **Polymarket's** per-market counter and epoch (NEX, F11). NULL when unsequenced. Shared by both tokens of a market, so a recorded token's values have holes.
- **Snapshot ids:** none separate. A snapshot is a `book_event` row with `is_snapshot = 1`, identified by its key. The DB-assigned ids are `token_no`, `run_no`, `epoch_no` and `events.seq`.
- **`event_id`:** derived (BS5).
- **`ts_us`:** receive time.
- **`exch_ms`:** the exchange `timestamp`.

**Queries:** `INSERT OR IGNORE` into `book_event`, then the levels if inserted, otherwise `book_duplicates` +1. Keyset reads per `token_no` on `(ts_us, run_no, local_seq)`. Retention in bounded steps per `token_no`.

---

## 4. Worked example (post-cutover frames; market `0xc0…` is **not negRisk**, so A = `outcomes[0]` is book-recorded and B is not)

Setup:
- W = 0.05. Run **R1** (`book_run (1, R1)`), `book_token (1, A, 0xc0…)`.
- The exchange epoch is **P** (`book_epoch (1, P)`).
- A's last `local_seq` is 41. The cursor for A and B is `(P, 1000)`.
- B keeps a full book and a cursor in memory and publishes no band events.

| | A full book (bids / asks) | A band |
|---|---|---|
| before | 0.40×500, 0.44×300, 0.48×200, 0.50×100 / 0.52×150, 0.55×100, 0.60×400 | bids ≥ 0.45: 0.48, 0.50; asks ≤ 0.57: 0.52, 0.55 |

Values are micros in the tables. `side` 0 bid, 1 ask. `kind` 0 change, 1 entered, 2 snapshot level.

**Frame 1:** E1, received T1. Two level changes, each a mirrored pair sharing a `seq`.
- A BUY 0.48 → 250 / B SELL 0.52 → 250 (seq 1001): in band, **recorded** for A.
- A BUY 0.40 → 650 / B SELL 0.60 → 650 (seq 1002): out of band.
- Cursor → `(P, 1002)`. Mirror: 2 `mirror_ok`.

| Table | Rows |
|---|---|
| `book_event` | `(1, T1, 1, 42, 0, E1, 1, 1002, 500000, 520000, NULL)` |
| `book_level` | `(1, T1, 1, 42, 0, 480000, 250000000, 0)` |

**Frame 2:** E2, received T2, seq 1003. A BUY 0.50 → 0 / B SELL 0.50 → 0. A's band moves to ≥ 0.43, so **0.44×300 enters**.

| Table | Rows |
|---|---|
| `book_event` | `(1, T2, 1, 43, 0, E2, 1, 1003, 480000, 520000, NULL)` |
| `book_level` | `(1, T2, 1, 43, 0, 440000, 300000000, 1)`, `(1, T2, 1, 43, 0, 500000, 0, 0)` |

Replaying A gives bids 0.44×300, 0.48×250, which equals restrict(F′). ✓ B is derived by CF22.

**Trade on B:** 0.50 × 100, taker side as printed, `tx 0xabc…`, received T3. One `trade.observed` row in `events` under token B. **No book rows**, and the trade is not mirrored.

**Duplicate:** a frame repeats seq 1003. It is ignored (`duplicate_entry` +2). **Nothing is written.**

**Frame 3:** seq 1004, A BUY 0.40 → 700 / B SELL 0.60 → 700. Out of band: **nothing is written**, and the cursor moves to `(P, 1004)`.

**Sequence gap:** the next frame has seq **1006**.
- `feed.status RESYNC_REQUESTED("s0.c1", (A, B), SEQ_GAP, "gap", R1)` goes to `events`. Unsubscribe and subscribe are sent for A and B, and their entries are dropped until the books arrive.
- The unsequenced reply is received at T6 and the cursors reset to `("", 0)`.
- A's snapshot is recorded; B's is applied without being recorded.

| Table | Rows |
|---|---|
| `book_event` | `(1, T6, 1, 44, 1, E6, NULL, NULL, NULL, NULL, 50000)` |
| `book_level` | `(1,T6,1,44,0,440000,320000000,2)`, `(1,T6,1,44,0,480000,250000000,2)`, `(1,T6,1,44,1,520000,150000000,2)`, `(1,T6,1,44,1,550000,100000000,2)` |

The next entry, seq 1020, is adopted (F11).

**Backpressure:** if instead the reader had dropped a frame because the queue was full, the same rows would follow, with reason `BACKPRESSURE`.

**Restart:** run **R2** gives `book_run (2, R2)`. A's first R2 snapshot has key `(1, T8, 2, 1)`, which does not collide with R1's `(1, T0, 1, 1)`. CF21 and BR2 treat the change of run as a boundary.

**negRisk market** (default `"neg_risk"`): both tokens of a soccer moneyline pair get `book_token` rows and band rows like A's. **`"always"`** does the same for every market.

---

## 5. Size estimate

**Per band delta:** `book_event` about 41 B plus `book_level` about 34 B, so about **75 B logical**, about **100 B on disk**, and about 110 B with entered levels. No raw text is stored (OQ10).

| Step | Low | Mid | High |
|---|---|---|---|
| Token deltas/hour at Sunday load | 1.15M | 1.15M | 1.15M |
| × moneyline share (**assumption**) | 0.30 | 0.40 | 0.50 |
| × in-band share (F5) | 0.64 | 0.64 | 0.64 |
| × book factor (**assumption**: half of moneyline deltas are negRisk soccer pairs with both books, half binary with one) | 0.75 | 0.75 | 0.75 |
| = band deltas/hour | 166k | 221k | 276k |
| × about 110 B, plus about 1.5 MB/h of trades, `feed.status` and snapshots | 20 MB/h | 26 MB/h | 32 MB/h |
| If a whole day ran at the Sunday peak | 0.47 GB | 0.62 GB | 0.77 GB |
| **Realistic Sunday** (about 12 busy hours) | **~0.25 GB** | **~0.3 GB** | **~0.4 GB** |

With `"never"` this is about 0.15 to 0.25 GB; with `"always"` about 0.3 to 0.5 GB. The old store needed about 2,080 B per token delta; the new one needs about 21 B, roughly 100× smaller. 30 days of retention is about 7 to 12 GB. R2's keys measure all of this on the next run.

---

## 6. Steps

Conventions: `FixedClock`/`StepClock`/`T0`, no sleeps, `asyncio.wait_for(..., 1)` only as a hang guard, and `tmp_path` stores. Done means `uv run ruff check . && uv run pyright && uv run pytest` passes. **Every step lists Adds/Changes and Deletes, and every Delete has a checking criterion.**

**Order:**
- **Operator:** O1 (before T1 merges), and the F1 capture (running now, F16).
- **Batch 0 (gate):** E1 → C1. F1's curation runs in parallel once enough post-cutover data exists.
- **Batch 1 (parallel worktrees):**
  - discovery: D1
  - market data: M1 → M2 → M3 → M4 → M5 → M6 → M7
  - store: T1 → T2 → T3 → T4
  - runner: R1 → R2
- **Batch 2:** R3, R4, M8, I1.
- **Batch 3:** E2.

**Fixture rule for sequencing.** Criteria that need post-cutover frames use F1's files. If F1 is not merged when M4 to M6 start, they use synthetic variants that add `epoch`/`seq` to real frames in test code, following the documented NEX shape (F11), and are switched to F1 frames before batch 2. The exception is recorded in the fixtures README.

### O1. operator: tag the format-1 reader (agents never create or push tags)
The operator runs `git tag store-format-1 d9574a7` and `git push origin store-format-1`.

Criterion: `git rev-parse store-format-1` equals `d9574a7…` (the operator checks).

### F1. fixtures: post-cutover WS data and re-verified facts (tests only; capture by the operator)
Files: `tests/fixtures/clob_ws/nex_session.jsonl`, `tests/fixtures/clob_ws/nex_resync.jsonl`, `tests/fixtures/clob_ws/README.md`, `tests/marketdata/test_clob_ws_fixtures.py`

**Sources:**
1. **The operator's current-code run at `/Volumes/poly/polymake-nex`** (F16: format 1, raw on, spanning the cutover). The tester reads it read-only with plain SQL and rebuilds frame lines from the events' `raw`:
   - a `price_change` frame is stored once per token, so it is de-duplicated by its text
   - array books are element substrings (MD10)
   - `recv_ns` is taken from the event `ts`, documented as processing time
2. **A short `scripts/spike_capture.py` capture after 2026-12-14**, run by the operator, for `nex_resync.jsonl` (a single-token unsubscribe + subscribe, F15) and exact receive times.

Any cutting helper stays outside the repo, as in S2, and the README records how to reproduce it.

**Re-measured on the full sources (BS22):**
- W-PAIR, W-MIRROR per delta (research check (a), by `negRisk`), W-TRADEPAIR
- books per token-hour and within 2 s after a trade
- seq contiguity per market across both tokens
- whether subscribe-reply books carry `seq`
- the single-token reply shape
- the count of pre-cutover frames without `seq` (for BS19)

**Adds:** the two files and a W-NEX facts block.
**Deletes:** nothing. Old-engine fixtures stay, labelled "old engine".

Acceptance criteria:
1. The S2 criteria 1 to 3 and 11 apply to the new files.
2. `nex_session.jsonl` has at least 200 `price_change` frames with `epoch`/`seq` on every entry, at least one trade, one unprompted `book` and one subscribe reply.
3. `nex_resync.jsonl` has an unsubscribe and a subscribe for one token, followed by exactly one `book` for it.
4. The README states each re-verified fact with numbers or `UNSETTLED`, plus each market's `negRisk` (from the stored `market.discovered` raw, not the network) and each file's source (run path or capture id).

### E1. events: band events, micros, `BandBook`, `neg_risk`, `SEQ_GAP`
Files:
- `src/polymake/events/{primitives,book,market,feed,registry,__init__}.py`
- `tests/conftest.py` (adds `make_band_snapshot`/`make_band_delta`, and `neg_risk` in `make_discovered`)
- `tests/events/{test_micros,test_book_band,test_registry,test_market_discovered,test_feed_status}.py`
- goldens: new `book.band_snapshot.json`, `book.band_delta.json`; `market.discovered.json` updated

**Adds:** 2.1 to 2.3, 2.5 in docstrings, `MarketInfo.neg_risk`, `FeedReason.SEQ_GAP`.
**Deletes:** nothing yet; E2 deletes.

Acceptance criteria:
1. Micros: `"0.48"` and `"0.480"` give 480000, `"0.0025"` gives 2500, `"219.217767"` gives 219217767; `"0.0000001"` and NaN raise. `from_micros`: 480000 gives `"0.48"` and 100000000 gives `"100"`; −1 raises; 10,000 seeded values round-trip without an exponent.
2. `MicroPrice` accepts `"0.0001"`, `"0.0025"`, `"0.005"`, `"0.000001"` and `"1"`, and rejects `"0.0000005"`, a float and an int. `MicroSize` rejects `"0.0000001"` and `"-1"`.
3. `BandDelta.create` sets `event_id == band_event_id(A, R1, 42)`. Another id, a correlation or causation id, or `source=discovery` raises.
4. Delta payload: `changes=()`, a duplicate `(side, price)`, an `entered` level of size 0, `exchange_epoch` without `exchange_seq` (or the reverse), and `exchange_seq=-1` each raise. Sentinel best prices build.
5. Snapshot payload: section 4's T6 snapshot builds. Unsorted sides, a level outside the band, a level of size 0, and `band_width` `"0"` or `"1.5"` raise. Empty sides build.
6. `BandBook` reproduces section 4 for A. It ignores deltas without a base, prunes on a new best bid of 0.60, and clears the base on another `run_id`.
7. `MarketInfo.neg_risk` defaults to `None`, and the updated golden round-trips.
8. `RESYNC_REQUESTED(SEQ_GAP)` builds, and `UNSUBSCRIBED(SEQ_GAP)` raises (FS5).
9. `EVENT_TYPES` has 9 types, and every golden round-trips byte-identically.
10. The `FeedStatus` and `BandDelta` docstrings contain CF21, the sequence gate, and the statement that stored `exchange_seq` is not a gap test.

### C1. contracts: `BookStore`, `EventStore` docstring
Files: `src/polymake/contracts/store.py`, `tests/contracts/test_store_contract_shape.py`

**Adds:** 2.4.
**Deletes:** the docstring promise that every stored event is replayable, and the `book.delta` use in S8 criterion 2 (now `trade.observed`).

Acceptance criteria:
1. A fake is pyright-assignable to both Protocols.
2. The docstring states the routing, the `0` entry, the `ValueError` and the format refusal.
3. The test file has no `BookDelta`.

**MERGE GATE.**

### D1. discovery: moneyline default and `negRisk`
Files: `src/polymake/discovery/{config,mapping}.py`, `tests/discovery/{test_config,test_gamma_fixtures,test_mapping,test_service_tick}.py`, `tests/fixtures/gamma/README.md`

**Changes:** `market_types` defaults to `{"moneyline"}`, and `map_market` sets `neg_risk` from the event's `negRisk` (`True`/`False`, otherwise `None`).
**Deletes:** spreads and totals from the default, and the test expectations that depend on them (tests of the filter itself pass an explicit config). No code (F10).

Acceptance criteria:
1. `DiscoveryConfig().market_types == {"moneyline"}`.
2. Under defaults, a real fixture spread is `market_type_excluded` and a moneyline maps.
3. The NBA fixture event (`negRisk: false`) gives `neg_risk is False`; soccer fixtures give their file's value; a missing field gives `None`.
4. Discovery S15 criterion 1's count is recomputed for moneylines.
5. An explicit `{"moneyline","spreads"}` config loads.
6. `src/polymake/discovery/` has no `"spreads"` or `"totals"`.

### M1. marketdata: config
Files: `src/polymake/marketdata/config.py`, `tests/marketdata/test_config.py`

**Adds/Changes:** `market_types = {"moneyline"}` (non-empty), `band_width = 0.05`, `snapshot_record_interval = 10 min`, `both_books: Literal["never","neg_risk","always"] = "neg_risk"`.
**Deletes:** `ScopeConfig` (`moneyline_types`, `top_n_per_game`, `min_liquidity`), `tokens_per_market`, `drift_backstop`, `min_resync_interval`, the MD9 docstring sentence, and their tests (S3 criteria 6 and 7, and the scope and drift parts of criterion 1).

Acceptance criteria:
1. The defaults are as listed, and `model_fields` has no `scope`, `tokens_per_market`, `drift_backstop`, `min_resync_interval` or `record_raw_frames`.
2. Those keys raise as unknown in `model_validate`.
3. An empty `market_types`, `band_width` `"0"` or `"0.0000001"`, `snapshot_record_interval` 0, and `both_books="sometimes"` raise.

### M2. marketdata: scope (moneylines, both tokens, `records_book`)
Files: `src/polymake/marketdata/scope.py`, `src/polymake/marketdata/service.py` (call site), `tests/marketdata/test_scope.py`

**Changes:**
- `select_markets(universe, cfg)`: eligible markets whose type is in `market_types`.
- `tokens_for` gives every outcome token. `TokenRef.records_book` is true for `outcomes[0]`, and for the other outcomes when `both_books == "always"`, or `"neg_risk"` and `info.neg_risk is not False`.

**Deletes:** `_top_lines`, `_rank_key`, game grouping, the `sticky` parameter and its call-site argument, the `tokens_per_market` branch, and S8 criteria 1 to 6 and 10.

Acceptance criteria:
1. A game with 1 moneyline, 30 spreads and 25 totals selects the moneyline only.
2. `records_book` per market:

   | `both_books` | `neg_risk=False` | `True` | `None` |
   |---|---|---|---|
   | `"never"` | (T, F) | (T, F) | (T, F) |
   | `"neg_risk"` | (T, F) | (T, T) | (T, T) |
   | `"always"` | (T, T) | (T, T) | (T, T) |

3. Non-eligible markets are never selected; the result is deterministic.
4. `scope.py` has no `liquidity`, `top_n`, `sticky` or `tokens_per_market`, and `select_markets` has no `sticky` parameter.

### M3. marketdata: band functions (pure)
Files: `src/polymake/marketdata/book.py`, `tests/marketdata/test_band.py`, `tests/marketdata/test_book.py`

**Adds:** `restrict` and `band_step` (P1 to P3). `TokenBook` uses `SideLevel`/`PriceLevel` from `events/book.py`.
**Deletes:** `TokenBook`'s use of `LevelChange` and the legacy `PriceLevel`; `check`, `Match`, `Mismatch`, `Crossed`, `NoBase` where only drift used it, `DriftBackstop`, `_reported`, `_is_crossed`; S6 criteria 6 and 11 to 17 with their tests.

Acceptance criteria:
1. Section 4 frames 1 to 3 give exactly the recorded change and entered level for A. Out-of-band changes reach `side_sizes` but are not returned.
2. The boundary (0.45 recorded, 0.4499 not), the inward move, the empty-side cases and duplicate collapsing all hold.
3. Property test (seeded, 20,000 frames; ticks 0.01, 0.005, 0.0025, 0.001 and 0.0001; W in {0.01, 0.05, 0.10}): `BandBook` over the emitted events equals `restrict(full)` after every frame, all-out-of-band frames never move the best price, and CF22 holds.
4. The same holds over `session_nba_ml.jsonl` and `nex_session.jsonl` for book-recorded tokens.
5. `book.py` has no `LevelChange`, `DriftBackstop`, `Mismatch` or `Crossed`.

### M4. marketdata: frames and mapping (book inputs, exchange sequence, receive time)
Files: `src/polymake/marketdata/{frames,mapping}.py`, `tests/marketdata/{test_frames,test_parse_frame,test_mapping}.py`

**Adds/Changes:**
- `BookMsg` and `PriceChangeEntry` gain optional `epoch: str | None` and `seq: int | None`. A non-integer `seq` or a non-string `epoch` is `Malformed`.
- `map_message(msg, *, subscribed, received_at)` gives a `BookInput` (with `epoch`/`seq`) or a `ChangeInput` per token (entries in order, with `seq`).
- Trades and tick sizes get `ts = received_at`.
- Levels must be `MicroPrice`/`MicroSize`, otherwise `invalid_level`.

**Deletes:** `BookMsg.hash` and `PriceChangeEntry.hash`; the legacy `BookSnapshot`/`BookDelta` mapping, `_delta_payload`, `_numbered`, the legacy `_price_level(s)` and the `seq` parameter; S5 criteria 1 to 5, 7 and 13 to 15; S4's hash assertions.

Acceptance criteria:
1. A `nex_session.jsonl` `price_change` gives per-token inputs carrying `seq`/`epoch`. A book with `seq` keeps it; a subscribe-reply book has `seq is None`.
2. An old-engine frame maps with `seq is None` and no error.
3. `"seq": "x"` gives `Malformed` with the asset ids, and `"hash": ""` parses.
4. Trades and tick sizes get `ts == received_at`.
5. `"0.4800001"` gives `invalid_level` and puts the token in `resync_tokens`.
6. Drops are as in S5 criteria 6, 9 and 11; the function is pure.
7. `frames.py`/`mapping.py` have no `hash=`, `BookSnapshot`, `BookDelta` or `seq.next(`.

### M5. marketdata: session core (sequence gate, band events, targeted overflow, mirror counter)
Files: `src/polymake/marketdata/{session,stats}.py`, `tests/marketdata/test_session.py`

**Adds/Changes:**
- `on_frame(msgs, *, received_at)` and a per-token cursor (BS18, BS19).
- `BookInput` replaces the full book, sets or resets the cursor, and is recorded by BS7 if `records_book`.
- `ChangeInput` passes the sequence gate, then `band_step`, then a `BandDelta` if anything is recorded and `records_book`.
- `on_overflow(tokens | None)`.
- The live mirror check.
- Stats: `out_of_band`, `awaiting_delta`, `snapshot_unchanged`, `book_not_recorded`, `duplicate_entry`, `unsequenced_entry`, `mirror_ok`/`mirror_violation` by `neg_risk` class, and `resyncs_by_reason["seq_gap"]`.

**Deletes:** the legacy `_apply` branches; the no-argument `on_overflow()` and S10 criterion 16; the drift path of `on_tick`; the stats `bbo_mismatch_*`/`crossed_*`; S10 criteria 6 to 11; the `drift_cases.jsonl` tests in `test_session.py`.

Acceptance criteria:
1. The unsequenced subscribe reply gives `BandSnapshot`s with `exchange_seq is None` for book-recorded tokens, the cursors are `("", 0)`, and the first sequenced entry is adopted.
2. Over `nex_session.jsonl`: `local_seq` is contiguous per recorded token, there are no `SEQ_GAP` resyncs, and `mirror_violation == 0` for the binary market if F1 marks W-MIRROR settled for it.
3. Section 4 for A and B: the events and counts listed, the duplicate ignored, and the gap at 1006 giving `RESYNC_REQUESTED((A,B), SEQ_GAP, "gap")` with unsubscribe and subscribe for those tokens only. Their entries are dropped until their books arrive.
4. An epoch change with the cursor set gives `SEQ_GAP`, detail `"epoch"`.
5. BS19: an unsequenced entry without a cursor is applied (`unsequenced_entry` +1); with a cursor it gives `SEQ_GAP`, detail `"unsequenced"`.
6. BS7: unchanged at +5 min is not published, at +10 min it is, and a differing book is published at once. A sequenced book sets the cursor.
7. `records_book = False` tokens publish no band events, still clear awaiting, keep their cursor and publish their trades.
8. `on_overflow(frozenset({a}))` resyncs `a` only; `None` covers all non-awaiting tokens; awaiting tokens are skipped.
9. A reconnect resets the cursors and `local_seq` continues; a new run starts at 1.
10. Band events round-trip, and `feed.status` meets FS1 to FS5.
11. `on_overflow` requires `tokens`, and `session.py` has no `BookSnapshot`, `BookDelta`, `DriftBackstop`, `BBO_MISMATCH` or `CROSSED_BOOK`.

### M6. marketdata: connection receive time and drop-newest overflow
Files: `src/polymake/marketdata/{connection,frames}.py`, `tests/marketdata/{test_connection,test_frame_scan}.py`

**Adds:**
- The reader stamps `received_at`.
- On a full queue it drops the incoming frame and runs `frame_book_assets(text) -> FrameScan(assets | None, trades)`.
- The processor calls `on_overflow(pending)` first.
- Stats `overflow_frames_dropped` and `overflow_trades_lost`; `inbound_overflows` counts episodes.

**Deletes:** the reader's `_queue.clear()` overflow path and S11 criterion 8.

Acceptance criteria:
1. The scan over every curated `recv` line (old and F1) equals the `book`/`price_change` asset ids from `parse_frame`. `PONG` gives an empty set, a trade gives an empty set with `trades == 1`, and non-JSON gives `None`.
2. Event `ts` equals the receive time.
3. With queue max 5, 8 frames and a blocked publish: frames 6 to 8 are dropped, and the next `RESYNC_REQUESTED(BACKPRESSURE)` names exactly the dropped frames' non-awaiting tokens.
4. An unclassifiable dropped frame leads to `on_overflow(None)`.
5. A single-token resync reply as a one-element array or as a bare object (`nex_resync.jsonl` plus a synthetic variant of the other shape) clears awaiting.
6. The other S11 criteria pass, and the reader has no `_queue.clear()`.

### M7. marketdata: service wiring, docstring, rate log
Files: `src/polymake/marketdata/service.py`, `tests/marketdata/{test_service,test_live_smoke,test_stats}.py`

**Changes:** the service passes `records_book` and `run_id` to the cores (including mid-run additions). The rate line adds the M5 and M6 counters. The live smoke test expects band snapshots.
**Deletes:** the MD9 runbook note, the sticky set, S13 criterion 6, and the drift counters in the rate line and stats tests.

Acceptance criteria:
1. One binary and one negRisk moneyline under the defaults subscribe 4 tokens and record band events for 3.
2. Mid-run additions follow the same rule.
3. The rate line has the new counters and no `bbo_mismatch`.
4. S13 passes, and `service.py` has no `sticky`, `MD9` or `bbo_mismatch`.

### M8. tooling: offline mirror check
Files: `scripts/check_mirror.py` (new), `tests/marketdata/test_check_mirror_script.py`

**Behaviour:** reads a `ws.jsonl` capture (the `scripts/spike_capture.py` format, which the F1 fixtures also use), offline. It runs checks (a) per-frame entry mirror, (b) nearest `book` pair mirror and (c) independently rebuilt books mirrored at every frame. It prints counts per market, split by a `--neg-risk` mapping file (condition id → bool) supplied by the operator. No network.
**Deletes:** nothing.

Acceptance criteria:
1. Run on `game_nfl_car_tb_initial_dump.jsonl` (subprocess, `-I`): check (b) reports 0 violations.
2. Run on `nex_session.jsonl`: all three checks print per-market lines.
3. A copy with one entry's size changed reports exactly 1 violation in (a).

### T1. store: format 2 only, band append, counters, ADR 0002
Files: `src/polymake/store/{sqlite,_book}.py`, `docs/adr/0002-compact-book-storage.md`, `tests/store/{test_sqlite_book,test_record_size,test_sqlite_specific,test_sqlite_written}.py`

**Adds:** section 3, BS10, routing, the lookup caches, `WrittenStats` and `record_size`.
**Deletes:** acceptance of format `"1"`, and the `book.delta` use in `test_sqlite_written.py`.

Acceptance criteria:
1. A new file has the section 3 schema, with no non-PK index on `book_event`/`book_level`. `synchronous == 1` and `cache_size == -65536`.
2. **Refusal:** a format-`"1"` file built with raw SQL raises `StoreFormatError` with the path, `'1'`, `sqlite3 -readonly` and `store-format-1`, and its bytes are unchanged. `"99"` raises.
3. `append_many([trade, delta(A,R1,42,P,1002), feed_status, snapshot(A,R1,44,unsequenced)])` returns `[1, 0, 2, 0]`, adds `book_epoch (1, P)`, and is atomic.
4. Section 4's rows are written exactly. The R2 restart row does not conflict.
5. A duplicate band event adds no rows and increments `book_duplicates`.
6. 1,000 cached deltas run no `SELECT` and one transaction.
7. The lookups survive a reopen.
8. The counters and `record_size` match the SQLite format.
9. UPDATE is blocked on the book tables and DELETE on the lookups. `STORE_FORMAT_VERSION == "2"` with no other branch.

### T2. store: `read_book`, memory parity, legacy-free contract suite
Files: `src/polymake/store/{sqlite,memory}.py`, `tests/store/{test_book_contract,test_store_contract}.py`, `tests/store/conftest.py`

**Adds:** `read_book` in both stores.
**Deletes:** `make_snapshot`/`make_delta` uses in `test_store_contract.py`.

Acceptance criteria:
1. The events read back equal those appended (including `event_id`, `exchange_epoch` and `exchange_seq`) in key order.
2. Bounds, paging and an unknown token behave as specified.
3. `replay(types=[BandDelta])` raises, and `replay()` never yields band events.
4. `tests/store/` has no `make_snapshot(` or `make_delta(`.

### T3. store: retention
Files: `src/polymake/store/{sqlite,memory}.py`, `tests/store/test_book_retention.py`

**Adds:** `delete_book_before`.
**Deletes:** nothing.

Acceptance criteria:
1. Only `book_event`/`book_level` rows with `ts < cutoff` are deleted.
2. A repeat call returns 0, and a naive cutoff raises.
3. With a step of 10, appends interleave.
4. Pages are reused.
5. Memory parity.

### T4. store: recorder cleanup and benchmark
Files: `src/polymake/store/{recorder,__init__}.py`, `scripts/bench_book_store.py` (new), `tests/store/{test_recorder,test_bench_script}.py`, `tests/integration/test_record_replay.py`

**Changes:** `batch_max` defaults to 2,000. The benchmark writes synthetic Sunday-hour traffic (default 220k band deltas over 100 tokens, plus trades and `feed.status`).
**Deletes:** `retain_raw_book_events`, `strip_book_raw`, the recorder's legacy imports, **`tests/store/test_recorder_raw_retention.py`**, and the raw criteria in `test_record_replay.py`.

Acceptance criteria:
1. `batch_max == 2000`, and `retain_raw_book_events` is unknown. `strip_book_raw` and the raw-retention test file are gone.
2. Band events on the bus can be read back with `read_book`; CF7 is unchanged.
3. The script with `--deltas 2000` exits 0 and prints `rows_per_s=`. The operator target is at least 2,000 deltas/s on the drive.

### R1. runner: config
Files: `src/polymake/runner.py`, `config/phase1.toml`, `tests/runner/test_config.py`

**Adds:** `book_retention = 30 days` and `retention_interval = 1 h`. **`data_dir` for the next run on the new code is a fresh path chosen by the operator.** It must be neither `/Volumes/poly/polymake-3h` nor `/Volumes/poly/polymake-nex` (the F1 capture run, F16). The operator's other local values (for example `min_free_disk_gb`) are the operator's to set; R1 coordinates with the uncommitted local edit and does not overwrite it.
**Deletes:** `[recorder] retain_raw_book_events` and `[marketdata.scope]` in the TOML, and the scope and raw parts of RN1 criteria 3 and 9.

Acceptance criteria:
1. The defaults are as stated. `"P30D"` loads, and `retention_interval` `"PT30S"`/`"P2D"` raise.
2. An old TOML with `retain_raw_book_events` or `[marketdata.scope]` raises `ConfigError` naming the key.
3. `phase1.toml` loads, has no raw or scope keys, and its `data_dir` is neither of the two archive paths.

### R2. runner: measurement (pure)
Files: `src/polymake/runner.py`, `tests/runner/test_measure.py`

**Adds:**
- `Sample` fields for the market-data counters (resyncs by reason, drops by reason, overflow counters, mirror counters) and `book_rows_deleted`.
- `WrittenCounts` gains `record_bytes` and `level_rows`.
- `report_row` keys: `book_rows_per_hour`, `book_bytes_per_day`, `book_share` (band types' record bytes over all), `resyncs_per_hour` (including `seq_gap`), `md_dropped_per_hour` (including `out_of_band`, `duplicate_entry`, `unsequenced_entry`), the overflow counters, `mirror` (`{class: {ok, violation}}`) and `book_rows_deleted`.

**Deletes:** `book_body_share`, `raw_book_events` (the `Sample` field and the report key, with **no raw-frame replacement**), and the legacy types in `_BOOK_TYPES`.

Acceptance criteria:
1. Over 1 h, 0 → 150,000 band-delta events and 0 → 165,000 level rows give `book_rows_per_hour == {"book_event": 150000, "book_level": 165000}`.
2. Band record bytes +1 GB over 6 h gives `book_bytes_per_day == 4 GB`.
3. Record bytes of band 900, trade 50 and `feed.status` 50 give `book_share == "0.9000"`; with nothing written it is `None`.
4. A `seq_gap` count rising by 3 over 30 min gives `resyncs_per_hour["seq_gap"] == 6`, and a decreasing counter gives `None`. `mirror` passes through the cumulative counters.
5. The key set equals the docstring and contains no `book_body_share`, `raw_book_events` or `raw_frames`.

### R3. runner: session wiring and retention
Files: `src/polymake/runner.py`, `tests/runner/{test_session,test_session_faults,test_live_runner}.py`

**Adds:** retention at startup and then hourly (an ERROR on failure is not fatal), and `Sample` wiring.
**Deletes:** expectations of `book.snapshot` in `events`, and reads of `retain_raw_book_events`.

Acceptance criteria:
1. 40-day-old band rows are deleted at startup and counted.
2. `book_retention=None` never runs retention.
3. In a fresh run, `read_book` has the recorded tokens' events and `events` has no legacy book types.
4. RN4a and RN4b pass.

### R4. runbook
Files: `docs/runbook-phase1.md`

**Adds:**
- a fresh `data_dir` for the new code (not the 3 h or NEX capture paths)
- O1
- reading format-1 archives (`sqlite3 -readonly`, or `git checkout store-format-1`), which covers both `/Volumes/poly/polymake-3h` and `/Volumes/poly/polymake-nex`
- the report keys (size, `seq_gap`, `unsequenced_entry`, mirror counters)
- **after the next live run: read the mirror counters, take a 30-minute `scripts/spike_capture.py` capture, run `scripts/check_mirror.py` on it, then set `both_books`**
- retention
- the benchmark on the drive

**Deletes:** the MD9 raw section and the legacy share query.

Acceptance criterion: every item is present, no MD9 or raw-retention section remains, and no command sets the live flag.

### I1. integration: band recording end to end (tests only)
Files: `tests/integration/{test_band_record,test_marketdata_record,gaps}.py`

**Changes:** `gaps.py` implements CF21 over `read_book` merged with `replay(FeedStatus)`.
**Deletes:** all legacy branches in `gaps.py`, and the legacy and raw assertions in `test_marketdata_record.py`.

Acceptance criteria (run on `nex_session.jsonl`):
1. `events` has `STARTED`, `CONNECTED`, the trades of both tokens, `DISCONNECTED(SHUTDOWN)` and `STOPPED`. `read_book` has band events only for book-recorded tokens, with contiguous `local_seq`, one `run_id` and increasing `exchange_seq`.
2. Exactness: `BandBook` over `read_book` equals `restrict` of an independently rebuilt full book after every frame, and CF22 holds.
3. An injected `seq` jump gives a `SEQ_GAP` resync and one gap in `gaps.py`. A restart gives a run boundary with no key conflict.
4. A wrapper that drops one band event gives a `seq_break`.
5. Average `record_bytes` per band delta is at most 85.
6. `gaps.py` has no `BookSnapshot` or `BookDelta`.

### E2. events: delete the legacy types and drift reasons (last) and guard the removal
Files:
- `src/polymake/events/{marketdata,registry,feed,__init__}.py`
- `tests/conftest.py`, `tests/events/{test_marketdata,test_registry,test_feed_status}.py`, `tests/bus/test_fanout.py`
- `tests/fixtures/events/phase1_sample_stream.jsonl`, `tests/fixtures/README.md`
- `tests/integration/test_record_replay.py`, `tests/discovery/test_rehydrate.py`, `tests/marketdata/test_universe.py`
- `tests/fixtures/clob_ws/drift_cases.jsonl` (deleted) and its entries in `tests/fixtures/clob_ws/README.md`, `tests/marketdata/{test_clob_ws_fixtures,test_parse_frame}.py`
- `tests/test_removed_names.py` (new)

**Deletes:**
- `BookMeta`, `BookSnapshot(Payload)`, `BookDelta(Payload)`, `LevelChange` and the old `PriceLevel`, with their exports and registry entries
- `FeedReason.BBO_MISMATCH`/`CROSSED_BOOK`
- the goldens `book.snapshot.json` and `book.delta.json`
- the conftest `make_snapshot`/`make_delta`
- the 18 book lines of the sample stream
- the book sections of `test_marketdata.py`
- `BookDelta` in `test_fanout.py`
- `drift_cases.jsonl` and S2 criterion 9

**Adds:** the removal guard.

Acceptance criteria:
1. `set(EVENT_TYPES)` is the 7 types of 2.3. `parse_event` of a `"book.delta"` body raises `UnknownEventTypeError`.
2. `polymake.events` has none of the deleted names, and `FeedReason` has no `bbo_mismatch` or `crossed_book`.
3. **Guard:** no file under `src/`, `tests/` (except the guard), `config/`, `scripts/bench_book_store.py` or `scripts/check_mirror.py` contains any of:
   - `BookSnapshot`, `BookDelta`, `BookMeta`, `LevelChange`, `"book.snapshot"`, `"book.delta"`
   - `strip_book_raw`, `retain_raw_book_events`, `record_raw_frames`, `RawBookFrame`, `"book.raw_frame"`, `raw_frames`, `raw_book_events`
   - `ScopeConfig`, `top_n_per_game`, `min_liquidity`, `moneyline_types`, `tokens_per_market`, `_top_lines`, `_rank_key`
   - `book_body_share`
   - `DriftBackstop`, `drift_backstop`, `min_resync_interval`, `BBO_MISMATCH`, `CROSSED_BOOK`, `bbo_mismatch`, `drift_cases`
4. The deleted goldens and fixtures do not exist. Remaining goldens round-trip, and the sample stream round-trips through record and replay.
5. The full suite passes, with no skip or xfail mentioning deleted names.

**Files touched by the removals (grep of `src/` and `tests/`, 2026-12-13):**

| Step | Files |
|---|---|
| E2 | `src/polymake/events/{__init__,marketdata,registry,feed}.py`, `tests/conftest.py`, `tests/bus/test_fanout.py`, `tests/events/{test_marketdata,test_registry,test_feed_status}.py`, `tests/fixtures/events/golden/book.{delta,snapshot}.json`, `tests/fixtures/events/phase1_sample_stream.jsonl`, `tests/fixtures/README.md`, `tests/integration/test_record_replay.py`, `tests/discovery/test_rehydrate.py`, `tests/marketdata/test_universe.py`, `tests/fixtures/clob_ws/{drift_cases.jsonl,README.md}`, `tests/marketdata/{test_clob_ws_fixtures,test_parse_frame}.py` |
| C1 | `tests/contracts/test_store_contract_shape.py` |
| D1 | `src/polymake/discovery/{config,mapping}.py`, `tests/discovery/{test_config,test_gamma_fixtures,test_mapping,test_service_tick}.py`, `tests/fixtures/gamma/README.md` |
| M1 to M7 | `src/polymake/marketdata/{config,scope,book,frames,mapping,session,stats,connection,service}.py`, `tests/marketdata/{test_config,test_scope,test_book,test_frames,test_parse_frame,test_mapping,test_session,test_connection,test_stats,test_service,test_live_smoke}.py`; `tests/discovery/test_lifecycle_step.py` if it names a deleted drift setting |
| T1 to T4 | `src/polymake/store/{sqlite,memory,recorder,__init__}.py`, `tests/store/{test_sqlite_specific,test_sqlite_written,test_store_contract,test_recorder}.py`, **`tests/store/test_recorder_raw_retention.py` (deleted)** |
| R1 to R3 | `src/polymake/runner.py`, `config/phase1.toml`, `tests/runner/{test_config,test_measure,test_session,test_live_runner}.py` |
| I1 | `tests/integration/{gaps,test_marketdata_record}.py` |

`scripts/spike_capture.py` (operator-owned, the raw-capture tool) is not touched.

**Net line estimate** (rough, from current line counts; rewrites count as both removed and added; final decisions OQ10 = delete, OQ11 = delete):

| | Deleted | Added | Net |
|---|---|---|---|
| `src/` | ~540 | ~1,460 | **~+920** |
| tests | ~2,600 | ~2,940 | **~+340** |
| **Total** | **~3,140** | **~4,400** | **~+1,260** |

- **`src/` deleted:** drift machinery about 160, legacy mapping about 110, legacy event models about 90, scope ranking about 55, config about 35, raw retention about 15, overflow clear and hash about 20, runner and service about 55.
- **`src/` added:** store about 470, events about 240, band logic, sequence gate, scan and mirror counter about 330, runner about 70, two scripts about 270, discovery `neg_risk` about 10, contracts about 40, other wiring about 30.
- **Tests deleted:** drift tests and fixture about 650; legacy event, mapping, session and overflow about 1,300; scope and config about 250; raw retention 110; integration legacy about 300.
- **Tests added:** about 2,940.

---

## 7. Fixtures needed

- **New recorded fixtures (F1):**
  - `nex_session.jsonl`, rebuilt from the raw events of the operator's current-code run at `/Volumes/poly/polymake-nex`
  - `nex_resync.jsonl`, from a short `scripts/spike_capture.py` capture
  - a README block re-verifying the spike facts on the new engine
- **Existing CLOB WS fixtures:** kept for the parser, band and scan tests, labelled "old engine". **`drift_cases.jsonl` is deleted** (E2).
- **Gamma:** unchanged; D1 reads the existing `negRisk`.
- **Goldens:** add `book.band_snapshot.json` and `book.band_delta.json`; update `market.discovered.json`; delete `book.snapshot.json` and `book.delta.json`.
- **Sample stream:** delete its 18 book lines.
- **A format-1 file:** built in test code, only for the refusal test.
- **Synthetic data:** NEX-shaped variants only until F1 lands. Random books are seeded in code.

---

## 8. Risks and open questions

### 8.1 Research status
- **RQ-B1 answered (F12).** Micros hold.
- **RQ-B2 likely (F13).** Settled on real data by BS21 and F1.
- **RQ-B3 unknown;** avoided by subscribing both tokens.
- **RQ-B4 answered.** Taker side; the token rule is unknown; trades are stored as printed.
- **RQ-B5 answered.** The per-asset resync is documented; both reply shapes are parsed.
- **RQ-B6 (open, non-blocking, for `polymarket-researcher`).** What `(epoch, seq)` does an unprompted NEX `book` carry, and does it include that change? Can a cached, unsequenced subscribe snapshot be older than the first sequenced entry adopted after it? Is the per-market `seq` always emitted for both tokens of a subscribed pair? F1 measures what it can; BS18 follows the docs until then.

### 8.2 Operator decisions
**All decided 2026-12-13** (0.2): OQ1 to OQ12 and RA1 to RA6. **Remaining at R1:** the operator chooses the fresh `data_dir` for the next run on the new code.

### 8.3 Engineering risks
- **R1, out-of-band staleness:** mitigated by BS7 and BS18.
- **R2, size assumptions** (moneyline share, negRisk share): measured by R2's keys.
- **R3, CPU:** NEX books after trades increase BS7's comparisons.
- **R4, page fill:** about 100 B/delta assumes 75% fill; the file levels off.
- **R5, mirror:** wrong derivation for binary pairs if the mirror fails. Mitigated by the live counters and `both_books`.
- **R6, trades lost on overflow:** counted.
- **R7, NORMAL durability.**
- **R8, precision surprise → MD12 stop.**
- **R9, retention cutting a base:** rare.
- **R10, format-1 archives unreadable on `main`:** O1 mitigates.
- **R11, E2 must merge last.**
- **R12, NEX behaviour comes from docs (F11).** RQ-B6 is open. With the drift backstop deleted, an undetected desync would only show offline, through the stored exchange best prices against `BandBook`. I1 and the first live run's `seq_gap`/`unsequenced_entry`/mirror counters are the checks.
- **R13, timing:** until M4 to M6 land, the operator's current-code runs keep the old 2.5 GB/h format (the F1 run at `/Volumes/poly/polymake-nex` with `min_free_disk_gb = "5"` is such a run). The disk guard is the safety net.

---

## 9. Out of scope

- The Parquet archive, per-day files, `auto_vacuum`/`VACUUM`.
- Any format-1 reader or converter (archives: plain SQL or the tag).
- Raw WS text in the store (`scripts/spike_capture.py` covers captures).
- Spread and total recording.
- A backtest merge API.
- Synthetic checkpoint snapshots.
- Subscribing only to traded tokens.
- Non-moneyline trades and the Data API join (Phase 2).
- The sports WS, wallets, signals, and orders.

---

## 10. Hard-rule check

| Rule | Compliance |
|---|---|
| 1. Paper default | No execution code. No file or command sets the live flag (R4 criterion). O1 is a git tag only. |
| 2. No secrets | No credential fields. Scripts read local files only. F1 reads the operator's local store read-only and the public market WS capture. |
| 3. Offline tests | Fixtures, `tmp_path`, injected clocks. Both scripts run offline in tests. No new live tests; the existing ones are updated (M7, R3). |
| 4. Bus-only coupling | Market data publishes `events/` types. The store routes by `events/` types. `BandBook` and `neg_risk` live in `events/`. `neg_risk` travels in `market.discovered`. Deletions remove dependencies and add none. |
| 5. Execution-only orders | Untouched. |
| 6. Pluggable smart money | Untouched. Band width, market types and `both_books` are versioned config. |

---

## Appendix A. ADR text for `docs/adr/0002-compact-book-storage.md` (committed in T1)

> **ADR 0002: Compact band storage for order-book data; store format 2 only**
> Status: Accepted when the operator approves `docs/plans/phase1-book-storage.md` for implementation (decisions complete 2026-12-13). Supersedes ADR 0001's book schema and its format-1 compatibility.
>
> **Context.** The first live run grew the store by 2.1 to 2.8 GB/hour; 98.7% of that was JSON book events at about 2,080 B each, and the recorder fell behind on USB flash. From 2026-12-14 (NEX), the exchange sequences book changes per market with `(epoch, seq)`.
>
> **Decision.**
> - Market data checks the exchange sequence live and resyncs exactly the assets with gaps (the inferred drift backstop is deleted).
> - It publishes only band events (best bid/ask plus depth within W, with entered levels), for the first outcome of binary markets and for both outcomes of negRisk markets by default.
> - Store format 2 writes them to `book_token`, `book_run`, `book_epoch`, `book_event` and `book_level`: integer micros, primary keys `(token_no, ts_us, run_no, local_seq[, side, price])`, WITHOUT ROWID, no secondary indexes.
> - The exchange epoch and seq are stored for provenance. `local_seq` per (token, run) is the key and the loss check.
> - `event_id` is derived.
> - No raw book text is stored.
> - Everything else stays in `events`.
> - Book rows older than 30 days are deleted. `events` stays append-only.
> - The legacy book types are deleted, and the store opens format 2 only (old files: plain SQL or tag `store-format-1`).
>
> **Consequences.**
> - About 75 B logical per band delta, about 100× less data per original delta.
> - Reads and retention use the primary key only.
> - Book data is read with `read_book`.
> - Depth beyond W and raw text are not recorded.
> - The file levels off.
>
> **Revisit when** the band is too narrow for Phase 3 fills, values exceed 6 dp, the mirror check fails, NEX sequencing behaves unlike its docs, or the store moves to Parquet.
