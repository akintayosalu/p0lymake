# Plan: Phase 2 Wallet Intel (`wallets/`)

Status: **Approved 2026-12-16** (OP1 to OP10); **revision 2 approved 2026-12-16** (OP9 revised, OP10 refined, OP11, OP12, RQ10, RQ10b). It records OP9 (revised; re-revised 2026-12-17), OP10 (refined), OP11, OP12 and RQ10 as decided (section 7). It applies the research addendum and the facts found while recording the S3 fixtures. RQ8, RQ10b and RQ11 are settled (section 5); RQ12 remains open and blocks nothing.
Author: planner. Drafted 2026-12-16 against `main` at `758864c`. Rev 1 against `4c872a5`. Rev 2 against `4c872a5` plus the addendum and the S3 recordings.
Refs:
- `CLAUDE.md` hard rules 1 to 6
- `docs/architecture.md` (component 2, D1, D2, Concurrency)
- research note `docs/polymarket/data-api-wallets.md`: PR #69 is cited as **DA§n**. The "Addendum 2026-12-16" (phase2-s3-research worktree, pending merge) is cited as **DAA-RQn**.
- the S3 fixture README (same worktree), cited as **FX**
- `docs/plans/phase1-trim.md` (what not to build)
- `docs/plans/phase1-book-storage.md` (band books, BS7 snapshot rule)

## What it does (plain language)

The job is a command you run daily, or whenever you want: `polymake-wallets fetch`, then `polymake-wallets score`.
- **fetch** takes the Polymarket sports leaderboard as a list of candidate wallets. For each wallet it downloads:
  - its finished positions: closed, or resolved but not yet redeemed (won or lost). Each has its average price, size, PnL and current price.
  - its trades with timestamps (from S11 on)
  It stores the rows of the configured leagues (`store_leagues`, by default our 8; OP9 re-revised) in its own event store file. Later runs download only what changed and store only rows that changed. The fetch summary counts stored rows per league prefix, and dropped rows too. From S11 on, fetch also works out each traded market's price at kickoff from our recorded books, and saves it once.
- **score** works offline. It reads the saved history and runs each configured scorer. Each scorer saves one `SmartWalletSet`: its definition id and version, plus the chosen wallets with scores. Phase 3's signal engine reads these sets. There are two scorers:
  - `sports_pnl@1`: a profitable sports bettor. Needs at least 30 games in our leagues, at least 5% return net of fees, and a profit even after removing the single best game.
  - `pre_kickoff@1` (S11): its pre-kickoff buys beat the price at kickoff (closing-line value). Under D1 we exit before kickoff, so we profit from price movement after their entry, not from the game result.
- Both scorers drop wallets that behave like market makers. That means either both sides held in most markets, or small positions spread over many markets of each game (OP10). Wallets with very long histories are scored on their most recent history and flagged `capped`.
- You can re-score any past date (`--as-of`) without downloading anything (D2, RQ10).
- Not included: a long-running service, a scheduler, a new database engine, per-market trade crawling, or a live wallet join (that is Phase 3).

**Size (OP12).** The size target and the hard cap are no longer gates. The module table in 1.1 is an estimate only. Tests stay lean and check behaviour on recorded fixtures, with a handful of cases per step. There are no shape, docstring or absence tests (lesson from `phase1-trim.md` TR1/TR2).

---

## 1. Goal

Build component 2, **Wallet Intel** (`src/polymake/wallets/`), as a batch job. It has six parts:
- a small Data API v2 client: cursor paging, ≤ 10 req/s, retries
- seeding from `/v2/leaderboard?category=sports`
- incremental per-wallet history:
  - from `/v2/positions`, with one run per status: `CLOSED`, `REDEEMABLE`, `REDEEMABLE_LOST`
  - from `/v2/trades` for S11
  - rows in `store_leagues` are stored (OP9 re-revised), as append-only events
- kickoff prices ("closes") for traded tokens, worked out once from the recording store and stored (S11)
- a pure fold of that history, with a no-lookahead `as_of` cut
- the `WalletScorer` plugin framework with two scorers, `sports_pnl@1` and `pre_kickoff@1`. Each pins its league set, thresholds and market-maker rule.

It also finalises the provisional `WalletScorer` contract (`contracts/plugins.py`) and adds four event types (`events/wallet.py`). A top-level composition root, `src/polymake/wallets_cli.py`, wires the client, the existing `SqliteEventStore` (its own file, OP1) and the scorers. From S11d on it also reads the recording store. Scoring runs in its own process (architecture, Concurrency), because it is a separate command.

**Data paths.**
- `sports_pnl@1`: leaderboard → per-wallet positions (three status runs) → score.
  - `/v2/positions` rows carry PnL, average price, size, current price and entry fees (DA§2, DAA-RQ1, DAA-RQ3), so this path needs no trades and no `/v2/resolutions`.
  - Lost positions that were never redeemed never become CLOSED. They exist only in the unredeemed runs (DAA-RQ1). Skipping those runs would bias every PnL score upward.
- `pre_kickoff@1`: per-wallet `/v2/trades`, plus kickoff times and closes from the recording store. It needs no `/v2/resolutions` either.

### 1.1 Module estimate (not a gate, OP12)

| Module | ~Lines | Why it must exist |
|---|---|---|
| `events/wallet.py` (+ registry) | 170 | History must be stored to re-score (D2). The set is Phase 3's input. Closes must be stored because band books are deleted after 30 days. |
| `contracts/plugins.py` (change) | 30 | Today's `WalletScorer` takes WS `TradeObserved`, which has no wallet (DA§1). It must take positions, trades and closes. |
| `wallets/data_api.py` | 170 | The only network seam (hard rule 3 needs a mockable seam). Paging and pacing are required by DA§2 and DA§5. |
| `wallets/parse.py` | 150 | Data API numbers become exact `Decimal` (O9) and epoch seconds become UTC (O8). It also holds the league and game tags (used by scorers and the fetch summary). |
| `wallets/fetch.py` | 200 | Seeding plus incremental fetch of positions and trades: merging the runs and skipping unchanged rows. Without it there is no history. |
| `wallets/history.py` | 100 | The fold and the single no-lookahead cut, in one place so no scorer can leak. |
| `wallets/scorers/` (registry, `common` market-maker rule, `sports_pnl`) | 180 | Rule 6: definitions are plugins chosen by a versioned ref. |
| `wallets/scorers/pre_kickoff.py` (S11c) | 85 | OP7: the timing scorer. |
| `wallets/closes.py` (S11b) | 90 | Kickoff times and kickoff prices, as pure functions over recorded events. |
| `wallets/config.py` | 45 | Store paths, seed settings and scorer refs. Nothing else. |
| `wallets_cli.py` | 190 | The on-demand entry point (composition root; may import `store/`). |
| **Total** | **~1,410** | S11 accounts for about 385 lines. S12 would add about 120. |

Not built:
- an HTTP helper shared with discovery (rule 4; consolidate in the later trim)
- a new SQL schema, retention, a metrics file or a daemon
- a Gamma kickoff backfill
- config knobs for pacing, retries or page caps (these are module constants)

---

## 2. Contracts (merge first; gate for all `wallets/` steps)

S11's types are in the gate too, so S11 needs no contract change later.

### 2.1 `src/polymake/events/wallet.py` (S1)

All models are frozen with `extra="forbid"`. Inputs are Decimal or str only (O9), and datetimes are UTC only (O8). Wallet addresses are lower-case `0x…` (validated).

```python
PositionRun = Literal["CLOSED", "REDEEMABLE", "REDEEMABLE_LOST"]

class WalletPosition(BaseModel):            # one /v2/positions row, compact (no raw; book-storage lesson)
    token_id: str; condition_id: str; outcome_index: int
    run: PositionRun                          # the status RUN that returned the row (after the cross-run
                                              # dedupe), NOT the row's own "status" field. It is NOT a lost
                                              # flag: REDEEMABLE also returns lost rows (FX)
    current_price: Price                      # 0 on a lost position; this is the lost flag (FX, DAA-RQ1)
    avg_price: Price; total_size: Size
    realized_pnl: ExactDecimal; total_pnl: ExactDecimal
    entry_fees_usdc: ExactDecimal               # >= 0; already inside avg_price/total_pnl on CLOSED rows (C2)
    first_entry_at: UtcDatetime | None; last_event_at: UtcDatetime
    end_date: date | None                      # Data API "end_date"; the 1970-01-01 sentinel becomes None (DAA-RQ5)
    slug: str; event_slug: str; negative_risk: bool

class WalletPositionsPayload(BaseModel):
    wallet: str
    since: UtcDatetime | None                  # watermark behind the CLOSED run's `start`; None = full history
    capped: bool                               # True if a page cap was hit in any run (OP10)
    positions: tuple[WalletPosition, ...]      # unique token_id; only new or changed rows (may be empty)

class WalletPositionsFetched(EventBase):       # type "wallet.positions_fetched", schema_version 1
    payload: WalletPositionsPayload

class WalletTrade(BaseModel):                  # one /v2/trades row, compact (S11)
    token_id: str; condition_id: str; outcome_index: int
    side: Side; price: Price; size: PositiveSize
    at: UtcDatetime                            # Data API "timestamp" (epoch seconds)
    event_slug: str; tx_hash: str

class WalletTradesPayload(BaseModel):
    wallet: str; since: UtcDatetime | None; capped: bool
    trades: tuple[WalletTrade, ...]            # unique on (tx_hash, token_id, side, price, size, at)

class WalletTradesFetched(EventBase):          # type "wallet.trades_fetched", schema_version 1
    payload: WalletTradesPayload

class TokenClose(BaseModel):                   # the price at kickoff for one token (S11b)
    token_id: str; condition_id: str; kickoff_at: UtcDatetime
    price: Price | None                        # None if and only if source == "none"
    source: Literal["band_mid", "band_sibling", "data_api_trade", "none"]

class ClosesResolvedPayload(BaseModel):
    closes: tuple[TokenClose, ...]             # unique token_id, non-empty

class ClosesResolved(EventBase):               # type "wallet.closes_resolved", schema_version 1
    payload: ClosesResolvedPayload

class WalletScore(BaseModel):
    wallet: str; score: ExactDecimal; n_markets: int  # n_markets >= 0
    capped: bool                                # the wallet's history hit the page cap (OP10)

class SmartWalletSetPayload(BaseModel):
    definition_id: str; version: str
    as_of: UtcDatetime                          # history cut used
    candidates: int                             # wallets offered to the scorer
    wallets: tuple[WalletScore, ...]            # unique wallets, sorted score desc then wallet asc

class SmartWalletSet(EventBase):               # type "wallet.smart_set", schema_version 1
    payload: SmartWalletSetPayload
```

All four events are registered in `events/registry.py` (`AnyEvent`, `_EVENT_CLASSES`) and exported from `polymake.events`. `source` is `Component.WALLETS`, which already exists.

### 2.2 `WalletScorer` finalised in `src/polymake/contracts/plugins.py` (S2)

```python
@dataclass(frozen=True)
class ScoringInput:
    positions: Mapping[str, Sequence[WalletPosition]]   # by wallet
    trades: Mapping[str, Sequence[WalletTrade]]         # by wallet; empty before S11
    closes: Mapping[str, TokenClose]                    # by token_id; empty before S11

class WalletScorer(Protocol):
    @property
    def definition_id(self) -> str: ...
    @property
    def version(self) -> str: ...
    def score(self, data: ScoringInput, *, as_of: datetime) -> Sequence[WalletScore]:
        """Return only the selected wallets, with capped=False (the run sets it). Pure and
        deterministic. The input is already cut at ``as_of`` by the caller (history.py);
        ``as_of`` is given for lookback windows."""
```

`PluginRef`, `SignalRule` and `SignalProposal` are unchanged. The "provisional" header is removed from the scorer part.

### 2.3 Wallets-internal seam (`wallets/data_api.py`, created in S5)

```python
@dataclass(frozen=True)
class DataApiResponse: url: str; status: int; text: str
class DataApiError(RuntimeError): ...
class DataApiSource(Protocol):
    async def get(self, path: str, params: Mapping[str, str]) -> DataApiResponse: ...
```

Tests use a `ScriptedDataApi` or `httpx.MockTransport`. The `ScriptedDataApi` maps the path and the params the code actually sends to fixture texts.

---

## 3. Steps

Conventions are as in Phase 1: `tests/` mirrors `src/`, with `FixedClock` and `T0 = 2026-12-16T12:00:00Z`. "Done" means `uv run ruff check . && uv run pyright && uv run pytest` is green. Keep to about 4 to 8 behaviour tests per step.

**Terminal pages are synthetic.** Both recorded paged pairs are pages 1 and 2 of longer lists, so p2 still has `has_more: true` and a cursor (FX). Where a test needs a paging run to end, it serves a **synthetic terminal page** after p2. That page is p2's envelope with `data: []`, `has_more: false` and `next_cursor: null`. It is built in test code and marked synthetic. The same applies to any single recorded page that carries a cursor.

**Order and parallelism.** S1 and S2 come first, as one batch (the merge gate). S3 is tests only and can start at once. After the gate, three tracks run in parallel worktrees:
- A: S4 → S6, after S5 is merged
- B: S5
- C: S7 → S8 → S9

S10 follows. **S11 comes right after S10 (OP7).** S11a, S11b and S11c can run in parallel worktrees, then S11d. N1 comes after the first real fetch (OP8). S12 is deferred (OP2).

### S1. events: wallet events
Files:
- `src/polymake/events/wallet.py`, `events/registry.py`, `events/__init__.py`
- `tests/events/test_wallet_events.py`, `tests/events/test_registry.py` (golden list)
- golden files in `tests/fixtures/events/golden/`: `wallet.positions_fetched.json`, `wallet.trades_fetched.json`, `wallet.closes_resolved.json`, `wallet.smart_set.json`

Acceptance:
1. Each new golden file parses to its class, and `dump_event` reproduces it byte for byte.
2. These inputs raise:
   - `WalletPosition(avg_price=0.47, …)` given a float
   - `avg_price="1.01"`
   - `current_price="1.5"`
   - `run="OPEN"`
   - `entry_fees_usdc="-1"`
3. A wallet `"0xABC…"` (upper case) or one without `0x` raises.
4. A `WalletPositionsPayload` with two positions sharing a `token_id` raises. One with no positions builds. A `WalletTradesPayload` with two identical trades (same key) raises.
5. A `SmartWalletSetPayload` raises if it has a duplicate wallet, or wallets out of order (score `0.1` listed before `0.2`). Equal scores ordered by wallet ascending build.
6. These raise:
   - `TokenClose(source="none", price="0.5")`
   - `TokenClose(source="band_mid", price=None)`
   - a `ClosesResolvedPayload` with a duplicate `token_id`, or with no closes
7. An unknown `type` still raises `UnknownEventTypeError`.

### S2. contracts: finalise `WalletScorer`
Files: `src/polymake/contracts/plugins.py`, `tests/contracts/test_provisional_shapes.py` (rewrite the two scorer tests).
Acceptance:
1. A toy scorer in the test (select wallets with ≥ 1 position) type-checks as `WalletScorer` under strict pyright. `score(ScoringInput(positions={"0xa…": [p], "0xb…": []}, trades={}, closes={}), as_of=T0)` returns one `WalletScore`, for `0xa…`.
2. The `SignalRule` and `PluginRef` tests pass unchanged.

**MERGE GATE: S1 and S2 are merged before S4 and later steps start.**

### S3. fixtures: Data API recordings (tests only)
The orchestrator records the files with `curl`, using the request list in the DAA "Fixtures" section (≤ 5 req/s). The tester curates them. The positions and leaderboard files were recorded on 2026-12-16 (FX).
Files: `tests/fixtures/data_api/*.json` (section 4) and `tests/fixtures/data_api/README.md`.
Rules (as Phase 1 S2):
- Responses are recorded, not invented. Only whole rows may be removed.
- **Real `next_cursor` values are kept** wherever a fixture is used for paging.
- Display names, bios and images may be blanked.
- The README gives the request, its params and the UTC capture time for each file.
- Terminal pages are never saved as fixture files. They are synthetic, in test code (section 3 conventions).

Acceptance:
1. Every file listed in the README exists and parses, and every file present is listed.
2. In each paged pair, p1's `next_cursor` equals the `cursor` param of the p2 request. p2 need not be a last page.
3. No JSON key matches `authorization|cookie|api_key|secret|passphrase` (case-insensitive).
4. Every file is ≤ 300 KB.

### S4. wallets: parsing, league and game tags (pure)
Files: `src/polymake/wallets/parse.py`, `tests/wallets/test_parse.py`.
Behaviour:
- `parse_page(text) -> Page(rows, next_cursor)` uses `json.loads(text, parse_float=Decimal)`, so numbers stay exact. `next_cursor` is the raw cursor when it is a non-empty string and `has_more is not False`, else `None`; a missing or non-object `pagination` raises `DataApiParseError` (C1). **`parse_page` is the only owner of the cursor rule.**
- `parse_position(row, *, run: PositionRun) -> WalletPosition`:
  - `run` is the status that was requested. The row's own `status` field is ignored, because lost rows read `"REDEEMABLE"` (DAA-RQ1).
  - `current_price` is kept, since it is the lost flag.
  - Epoch seconds become aware UTC.
  - An `end_date` of `1970-01-01` becomes `None` (DAA-RQ5).
- `is_lost(p) -> bool` is `p.current_price == 0`. It is the only lost flag; `run` is not one (FX).
- `parse_trade(row) -> WalletTrade` (used from S11a). `transaction_hash` maps to `tx_hash`.
- `parse_leaderboard(text) -> (wallets, next_cursor)`, with lower-cased `user_id`s.
- Slug tags (DAA-RQ4) use the pattern `^([a-z0-9]+)-[a-z0-9]+-[a-z0-9]+-(\d{4}-)?\d{2}-\d{2}(-.*)?$`. The date may be `YYYY-MM-DD` or `MM-DD`.
  - `league_of(event_slug) -> str | None` returns the first token on a match, else `None`.
  - `game_of(event_slug) -> str | None` returns the slug up to and including the date. This groups companion events, such as `-more-markets` and `-player-props`, under one game.
  - Neither function chooses which leagues count. Each scorer pins its own set (rule 6).
- `DataApiParseError(ValueError)` is raised for bad envelopes and for rows missing required keys.

Acceptance:
1. The row in `v2_positions_closed_sample.json`, parsed with `run="CLOSED"`, gives these exact values:
   - `avg_price == Decimal("0.47")`, `total_size == Decimal("184204.98")`
   - `realized_pnl == Decimal("34998.8368")`
   - `last_event_at == datetime.fromtimestamp(1783372636, UTC)`, `end_date == date(2026, 7, 6)`
   - `event_slug == "fifwc-prt-esp-2026-07-06-more-markets"`
2. On CLOSED rows only. On the sample row, `realized_pnl / (avg_price × total_size) × 100` quantised to 4 dp equals `percent_realized_pnl`. The API truncates `avg_price` (and the percentage) to 4 dp, so on every row of `v2_positions_closed_p1.json` check in price space: `realized_pnl / (percent_realized_pnl / 100 × total_size)` is within 0.0001 of `avg_price` (C2: on CLOSED rows `avg_price` already includes the fee).
3. Unredeemed lost rows (FX):
   - The first row of `v2_positions_redeemable_lost.json`, parsed with `run="REDEEMABLE_LOST"`, gives `run == "REDEEMABLE_LOST"`, even though the raw row's `status` is `"REDEEMABLE"`. It also gives `current_price == 0` and `is_lost(p)`.
   - Its `total_pnl` is below 0 and equals the raw row's `-(entry_cost_usdc + entry_fees_usdc)` to the cent.
   - The same `token_id` is in `v2_positions_redeemable.json`. Parsed with `run="REDEEMABLE"`, it is also `is_lost`.
4. A row with `end_date: "1970-01-01"` gives `end_date is None`.
5. Paging and leaderboard:
   - The positions p1 and p2 fixtures together yield exactly the rows in both files.
   - p1's and p2's cursors are both returned (p2 is not a last page). A synthetic terminal page gives `None`.
   - Leaderboard p1 gives lower-case wallets in rank order.
6. These raise `DataApiParseError`:
   - `{"error": …}` without `data`
   - non-JSON input
   - a row without `token_id`
7. The first row of `v2_trades_sample.json` gives an exact `Decimal` price and size, `at` as aware UTC from its epoch seconds, and its `side`, `outcome_index`, `event_slug` and `tx_hash`.
8. `league_of` and `game_of`:
   - `nba-sas-cle-2026-12-15` gives `"nba"`.
   - `nfl-ne-sea-2026-12-14` gives `"nfl"` (the first token only; `sea` here is a team).
   - `bun-dor-b04-2026-11-29` gives `"bun"`, and `uslc-bro-bir-08-08` gives `"uslc"` (a year-less date).
   - `epl-ars-che-2026-09-06-player-props` gives league `"epl"` and game `"epl-ars-che-2026-09-06"`.
   - `la-liga-winner-114`, `will-x-win-2026`, and the `event_slug` of the `next-ceo-of-nvidia` row in `v2_positions_closed_nongame.json` give `None` for both.
   - Every game `event_slug` in `tests/fixtures/gamma/events_*_p1.json`, and every NBA row in `v2_positions_closed_nongame.json`, gives its league code.

### S5. wallets: Data API HTTP client
Files: `src/polymake/wallets/data_api.py`, `tests/wallets/test_data_api.py`.
Behaviour:
- `HttpDataApiClient(*, transport=None, sleep=asyncio.sleep, clock)` implements `DataApiSource` with `httpx.AsyncClient`.
- The base URL is `https://data-api.polymarket.com`. The timeout is 30 s (DA§5).
- It sends a generic `User-Agent: polymake/<version>`. No auth, no cookies, and no environment reads.
- Pacing: a token bucket at ≤ 10 req/s shared by all calls, with ≤ 4 in flight.
- Retries on transport errors, 429 and 5xx: up to 4 tries. The waits are 1 s, 2 s and 4 s, each raised to `Retry-After` when that header is larger.
- Other 4xx raise `DataApiError` at once. The message holds the status and ≤ 500 characters of body.
- It never sends `offset` (DA§2: that is HTTP 400).

`async iter_pages(source, path, params, *, max_pages) -> AsyncIterator[Page]` (in S5; as merged it yields `DataApiResponse` and has its own `next_cursor_of`, because S4 was built in parallel. **S6 switches it to call `parse_page` once per response and yield `Page`, and deletes `next_cursor_of`** (C1)) follows `next_cursor` by sending `cursor=`. A 400 whose body says `restart pagination` restarts once without a cursor; the caller dedupes.

Acceptance (MockTransport, fake `sleep`):
1. A request carries exactly the given params and nothing else. It never carries `offset`, `Authorization` or `Cookie`.
2. A 429 with `Retry-After: 3` and then a 200 returns the 200 body. `sleep` saw `3`.
3. Four 503s raise `DataApiError`, and the `sleep` calls are `[1, 2, 4]`.
4. A 422 raises after one request.
5. 25 back-to-back `get`s under a fake clock take ≥ 2.4 s of fake time (≤ 10 req/s). At most 4 are in flight at once.
6. Paging over positions p1, p2 and a synthetic terminal page:
   - `iter_pages` yields 3 pages.
   - The second request has `cursor=<p1 next_cursor>`, and the third has `cursor=<p2 next_cursor>`. All other params stay unchanged.
   - With `max_pages=2`, it stops after p2 without a third request.
7. `iter_pages` with a `restart pagination` 400 on page 2 starts again from page 1 once. A second 400 raises.
8. `@pytest.mark.live`: one leaderboard call parses with `parse_leaderboard` (excluded by default).

### S6. wallets: seed and incremental positions fetch
Files: `src/polymake/wallets/fetch.py`, `tests/wallets/test_fetch.py`.
Functions take explicit keyword arguments, not `WalletsConfig`, so track A does not wait on S9.

**`async seed(source, *, periods, top_n) -> list[str]`**
- Reads `/v2/leaderboard?category=sports&sort_by=PNL&time_period=<p>&limit=<min(top_n, 1000)>` for each `p` in `periods`.
- Follows the cursor until it has `top_n` wallets or the list ends (DAA-RQ7: pages go past 1,000).
- Returns the union, deduped, in first-seen order. The defaults come from config: `("all", "month")` and 500 (OP2).

**`async fetch_wallet(source, wallet, *, since, known) -> WalletPositionsFetched | None`**

It makes one `/v2/positions` paging run per status, in the order `REDEEMABLE`, `REDEEMABLE_LOST`, `CLOSED`. A CSV status is a 400, so the runs are separate (DAA-RQ2). Each row is parsed with the `run` that returned it.
- Params common to all runs: `user`, `status`, `sort_by=TIMESTAMP`, `sort_direction=DESC`, `limit=1000`.
- **`start` (CLOSED run only):** when `since` is set, the CLOSED run sends `start=<epoch s of since − 1 day>`. `start` is inclusive on `last_event_at` (DAA-RQ6).
- **No `start` on the two unredeemed runs.** On those rows `last_event_at` is the wallet's last trade, which comes before resolution (DAA-RQ5). A position entered more than a day before the last fetch, and resolved after it, would otherwise never be fetched. Both lists are read in full each time, under the page cap.
- **Dedupe across runs:** one row per `token_id`. In the recordings, `REDEEMABLE` and `REDEEMABLE_LOST` returned the same lost rows (FX), so overlap is normal.
  - The greater `last_event_at` wins.
  - On a tie, the later run in fetch order wins. So an overlapping lost row is tagged `REDEEMABLE_LOST`, and `CLOSED`, the final state, beats both.
  - The lost flag never depends on this choice, because it comes from `current_price`.
- **Skip unchanged rows:** a row equal to `known[token_id]` (the latest stored row for this wallet) is not stored again. This keeps the full re-reads of the unredeemed runs from growing the store.
- **League filter (OP9 re-revised):** rows whose `league_of` is not in `store_leagues` (untagged included, unless `"*"`) are dropped before the comparison with `known`, never stored, and counted in `dropped_by_league`.
- **Page cap (OP10):** at most `PAGE_CAP = 10` pages per run, to bound download cost. Hitting it sets `capped=True`. Rows come newest first, so a capped wallet keeps its most recent history.
- **Bad rows (C3):** a row that raises `DataApiParseError` (for example `last_event_at` 0, "no native state") is skipped and counted in `FetchReport.bad_rows`; the wallet's other rows are still stored. Errors caught per wallet: `(DataApiError, DataApiParseError)` from paging; per row: `DataApiParseError`.
- Returns `None` if the wallet failed after retries (logged and counted). The next run retries it from the same watermark.

**`latest_positions(events) -> dict[(wallet, token_id), WalletPosition]`** gives the latest stored row per key.

**`watermarks(events) -> dict[wallet, datetime]`** gives the max `last_event_at` per wallet over the stored rows of any run and the events' `scanned_through`. It is used only for the CLOSED run's `start`.

**`async run_fetch(source, store_events, *, periods, top_n, clock, store_leagues, full=False) -> (events, FetchReport)`**
- Wallets already in the store are re-fetched from their watermark; `full=True` (`fetch --full`) ignores it (no CLOSED `start`), still skipping unchanged rows.
- One event is stored per fetched wallet, even when it has no new rows.
- `FetchReport` holds seeded, fetched, failed, capped, requests, `rows_by_league`, `dropped_by_league` and `unchanged`. `rows_by_league` counts stored rows and `dropped_by_league` dropped rows, per `league_of` prefix, with `"untagged"` for `None`.

Acceptance (ScriptedDataApi over S3 fixtures, with synthetic terminal pages where a recorded page has a cursor):
1. `seed` with the two-page leaderboard fixture:
   - With `top_n` larger than p1 and at most p1 + p2, it reads both pages and stops.
   - With `top_n` equal to p1's length, it reads p1 only.
   - With `top_n` larger than p1 + p2, it stops at the synthetic terminal page and returns p1 + p2.
   - Two periods that share a wallet return it once.
2. `fetch_wallet` for wallet `W` with `since=None` and `known={}`:
   - It sends three status runs and no `start`.
   - The event holds the union of the three status fixtures, one row per `token_id`. The five lost rows shared by `REDEEMABLE` and `REDEEMABLE_LOST` appear once each, tagged `REDEEMABLE_LOST` and `is_lost`.
   - `capped=False` and `since=None`.
3. With `v2_positions_closed_nongame.json` served as the CLOSED run, the `next-ceo-of-nvidia` row is stored only under `["*"]` (counted `"untagged"` in `rows_by_league`); under the default it is dropped and counted in `dropped_by_league`. The NBA rows count under `"nba"`.
4. With `since=S`, the CLOSED requests carry `start=<S − 86400 s>`, the two unredeemed runs carry no `start`, and the event's `since == S`.
5. Synthetic cross-run case: one token returned by both the `REDEEMABLE_LOST` and the `CLOSED` run. The CLOSED row is kept, whether its `last_event_at` is later or equal.
6. A second `fetch_wallet` with `known` equal to the first event's rows, against the same fixtures, gives an event with no positions and counts them all as `unchanged`.
7. A scripted source with more than `PAGE_CAP` pages stops at the cap and gives `capped=True` with the rows it read.
8. A wallet whose source raises `DataApiError` gives `None`. The other wallets still produce events, and `report.failed == 1`.
9. `watermarks` over two events for one wallet returns the later `last_event_at`.

### S7. wallets: history fold and cut (pure)
Files: `src/polymake/wallets/history.py`, `tests/wallets/test_history.py`.
Behaviour:
- `fold(events) -> History` reads the three fetched or resolved event types in event order:
  - Positions: every stored version of a row is kept per (wallet, `token_id`), in fold order. `fold` takes events in store order (`ts`, then `seq`), so the last version is the latest fetch; the fetch `ts` itself is not kept, since RQ10b never reads it (C4).
  - Trades: the union per wallet, deduped on the S1 trade key.
  - Closes: the first close per `token_id` wins (S11b never re-resolves).
  - A wallet with any `capped=True` fetch is listed in `History.capped`.
- `known_at(p)` is when the outcome of a position was knowable:
  - `CLOSED`: `last_event_at`.
  - Unredeemed (`REDEEMABLE` and `REDEEMABLE_LOST`): `max(last_event_at, end_date 00:00 UTC + 2 days)`. When `end_date` is `None`, it is `last_event_at + 2 days`.
  - Why +2 days stays (DAA-RQ5): `end_date` is the UTC date of kickoff, and resolution comes 2 to 4 h after kickoff. A kickoff late in the UTC day, such as NFL 21:25Z, resolves after `end_date + 1 day 00:00`. So `+1 day` would let a few results leak. In every sample, resolution came before `end_date + 2 days`.
- **`cut(history, as_of) -> ScoringInput` (RQ10, decided):**
  - **Every row uses its own timestamps (RQ10 + RQ10b).** A version counts only if `known_at ≤ as_of`, whenever it was fetched, for CLOSED and unredeemed rows alike. No look-ahead: `known_at ≥ last_event_at`, so a counted version has no trades after `as_of`, and its outcome was fixed by then. A position redeemed after `as_of` (stored only as a later CLOSED row) drops out, which is pessimistic, never optimistic.
  - Per (wallet, `token_id`), the latest stored version that passes is used.
  - Trades count when `at ≤ as_of`, whenever they were fetched.
  - Closes count when `kickoff_at ≤ as_of`.
  - **Capped wallets are kept (OP10).**

Acceptance:
1. Two events for one wallet, where the same token has a later row in event 2 that passes the cut: `cut` uses event 2's row.
2. A `REDEEMABLE_LOST` row with `last_event_at=T0−5d` and `end_date=T0−1d`, from a fetch event at `T0−1h`, is known at `T0+1d`. It is dropped at `as_of=T0` and kept at `as_of=T0+1d`.
3. A `CLOSED` row with `last_event_at == as_of` is kept (inclusive boundary).
4. RQ10, with one fetch event at `ts=T0` and `as_of=T0−5d`:
   - A CLOSED row with `last_event_at=T0−10d` is kept.
   - An unredeemed (lost) row with `known_at ≤ T0−5d` is kept, although it was fetched after `as_of` (RQ10b).
   - A trade with `at=T0−10d` from a trades event at `ts=T0` is kept.
5. Version choice: event 1 (`ts=T0−3d`) holds a `REDEEMABLE` row known at `T0−2d`. Event 2 (`ts=T0`) holds the same token as `CLOSED`, with `last_event_at=T0−1h`.
   - At `as_of=T0−1d`, event 1's row is used.
   - At `as_of=T0`, event 2's row is used.
6. A `REDEEMABLE` row with `end_date=None` has `known_at = last_event_at + 2 d`.
7. A wallet with one `capped=True` event is present in `cut` and listed in `History.capped`.
8. Trades and closes:
   - A trade with `at = as_of + 1 s` is dropped.
   - A close with `kickoff_at > as_of` is dropped.
   - When two closes events cover one token, the first is kept.

### S8. wallets: scorer registry, market-maker rule and `sports_pnl@1`
Files: `src/polymake/wallets/scorers/__init__.py` (registry), `wallets/scorers/common.py`, `wallets/scorers/sports_pnl.py`, `tests/wallets/test_sports_pnl.py`.
Behaviour:
- `REGISTRY: Mapping[tuple[str, str], Callable[[], WalletScorer]]` and `resolve(ref: PluginRef) -> WalletScorer`. An unknown ref raises `UnknownScorerError`.
- **Parameters are pinned per version in code** (OP6). Changing a threshold means a new version.
- `common.py` holds pure helpers. Their thresholds are arguments, and each scorer version passes its own constants.
  - `net_pnl(p)` (fees treated the same way on every row, DAA-RQ1):
    - **Every row: `total_pnl` as-is** (corrected 2026-12-16, C2). On CLOSED rows the fee is already inside `avg_price`, so `total_pnl` is net; on unredeemed rows `total_pnl` = −(entry cost + fees). Subtracting `entry_fees_usdc` would count the fee twice.
    - Unredeemed winners were not seen; treated the same way and re-checked on the first real fetch.
  - `cost(p)`: fee-inclusive stake, so ROI is net PnL over what was paid. CLOSED rows: `avg_price × total_size` (the fee is inside `avg_price`, C2). Unredeemed rows: `avg_price × total_size + entry_fees_usdc`.
  - `MarketMakerRule(two_sided_share, small_median_size, markets_per_game)`. `is_market_maker(rows, rule) -> bool` returns True when either condition holds (OP10):
    - (a) the share of markets (`condition_id`) whose rows hold ≥ 2 distinct `outcome_index` values is `> two_sided_share`
    - (b) the median `total_size` over rows is `< small_median_size`, **and** the median count of distinct `condition_id`s per `game_of(event_slug)` is `≥ markets_per_game`. Untagged rows are left out of the per-game count.
  - Medians use `statistics.median`, which takes the mean of the two middle values. Empty input gives False.
  - Capped wallets are kept and flagged (S9), not excluded.
- `sports_pnl@1` (OP3, OP4, OP10). Constants: leagues `{nba, nfl, epl, lal, bun, sea, fl1, ucl}`, lookback 180 d, and `MarketMakerRule(0.5, 100, 5)`.
  1. Scored rows are rows of all three runs where `league_of(p.event_slug)` is in the league set and `known_at ≥ as_of − 180 d`.
  2. Group by `condition_id`: `market_pnl = Σ net_pnl` and `market_cost = Σ cost`.
  3. Then `n` is the number of markets, `pnl = Σ market_pnl`, `cost = Σ market_cost`, `roi = pnl / cost` and `robust = pnl − max(market_pnl)`.
  4. The wallet is excluded if `is_market_maker(scored rows, rule)`.
  5. Select when `n ≥ 30`, `cost > 0`, `roi ≥ 0.05`, `robust ≥ 1000` and the wallet is not excluded.
  6. `score = roi`, quantized to `0.0001` (ROUND_HALF_EVEN). The output is sorted in S1 order.

Synthetic positions are copies of the fixture row with fields overridden (Phase 1 convention). By default, each synthetic market is one CLOSED row with `total_size=2000`, `avg_price=0.5`, `current_price=1` and `entry_fees_usdc=0`, and games hold 1 market each.

Acceptance:
1. A wallet with 30 NBA markets, each with cost 1,000 and `net_pnl` 100, is selected with `score == Decimal("0.1000")` and `n_markets == 30` (`robust = 2,900`).
2. The same wallet with 29 markets is not selected.
3. A wallet with 30 markets, where one wins 5,000 and 29 lose 50 each (`roi > 0.05`, `robust = −1,450`), is not selected.
4. Rows tagged `fifwc`, `uslc` or `None`, and rows with `known_at` older than 180 d, do not count toward `n` or the market-maker rule.
5. Two tokens of one `condition_id` (both sides) count as one market, with PnL and cost summed.
6. Fees and losses:
   - A CLOSED row with `total_pnl=100` and `entry_fees_usdc=2` contributes 100 (the fee is already inside `avg_price`, C2).
   - An unredeemed row with `current_price=0`, `total_pnl=−1,025` and `entry_fees_usdc=25` contributes −1,025, whether its `run` is `REDEEMABLE` or `REDEEMABLE_LOST`.
   - Criterion 1's wallet plus 10 unredeemed lost rows (each `total_pnl` −300, cost 300) has `roi` below 0.05 and is not selected. This is the RQ1 case: these losers never appear as CLOSED.
7. Two-sided rule (a): criterion 1's wallet with 16 of its 30 markets two-sided is excluded. With 15 of 30 (exactly 50%), it is selected.
8. Size and spread rule (b) uses a wallet with 16 markets at size 50 (cost 25, PnL 2.5) and 14 at size 4,000 (cost 2,000, PnL 200). It has `roi 0.1`, `robust 2,640` and median size 50.
   - Spread as 6 games of 5 markets, it is excluded.
   - Spread as 10 games of 3 markets, it is selected.
   - With 14 small and 16 large markets (median 4,000) and 5 per game, it is selected.
9. Two selected wallets with equal scores come out ordered by wallet ascending. The same input twice gives equal output.
10. `resolve(PluginRef(kind="wallet_scorer", definition_id="sports_pnl", version="1"))` returns the scorer. Version `"9"` raises `UnknownScorerError`.

### S9. wallets: config and scoring run (pure apart from the clock)
Files: `src/polymake/wallets/config.py`, `src/polymake/wallets/score.py`, `tests/wallets/test_score_run.py`.
Behaviour:
- `WalletsConfig` is a frozen pydantic model with these fields:
  - `store_path: Path` (OP1: `<data_dir>/wallets.sqlite`)
  - `recording_store_path: Path | None = None` (read by S11d only)
  - `seed_periods: tuple[Literal["all","month","week","day"], ...] = ("all", "month")`
  - `seed_top_n: int = 500` (1 to 2,000 per period)
  - `scorers: tuple[PluginRef, ...] = (sports_pnl@1,)`

  Unknown keys raise. An empty or duplicate `scorers` raises, and so does a ref of the wrong `kind`. `store_leagues` (OP9 re-revised) defaults to the shared `DEFAULT_LEAGUE_CODES`; it must be non-empty, lower-case and unique, with `"*"` only on its own. Scorers still pin their own league sets.
- `score_all(history, cfg, *, as_of, clock) -> list[SmartWalletSet]` makes one event per ref.
  - `candidates` counts the wallets in `cut(history, as_of)` (with positions or trades).
  - It sets `capped=True` on each returned score whose wallet is in `History.capped`.

Acceptance:
1. A history with 3 wallets (one capped and qualifying, one qualifying, one not), at `as_of=T0`, gives one `SmartWalletSet`:
   - `definition_id="sports_pnl"`, `version="1"`, `as_of=T0`
   - `candidates == 3`, and exactly the two qualifying wallets in `wallets`. The capped one has `capped=True` and the other `capped=False`.
   - `source=WALLETS` and `ts == clock.now()`
2. Two refs give two events, in config order.
3. `WalletsConfig.model_validate` raises for a ref with `kind="signal_rule"`, for an unknown key, and for an invalid `store_leagues` (empty, upper-case, duplicate).
4. `parse_event(dump_event(e)) == e` for every event built.

### S10. composition root: `polymake-wallets` command, plus integration (tests offline)
Files:
- `src/polymake/wallets_cli.py`
- `pyproject.toml` (`[project.scripts] polymake-wallets = "polymake.wallets_cli:main"`)
- `config/wallets.toml` (no credentials)
- `tests/integration/test_wallets_job.py`

Behaviour:
- `fetch`:
  1. opens `SqliteEventStore(cfg.store_path)` (OP1)
  2. replays `WalletPositionsFetched` to get watermarks and the latest rows
  3. runs `run_fetch`, appending each event
  4. prints the `FetchReport`, including rows per league prefix, then closes the store
- `score [--as-of ISO8601Z] [--no-save]` replays, folds and runs `score_all` (default `as_of = now`), then appends unless `--no-save`. It prints the top 20 wallets per set: wallet, score, n_markets and capped.
- Exit codes: 0 for ok, 1 if any wallet failed or the run failed, and 2 for config errors. Logs go to stderr.
- Cadence (OP5): the operator runs it daily (for example after games settle) and on demand. No scheduler is built.
- There is no bus. A one-shot job appends its own events to the store, and Phase 3 reads them by replay (CF-W1). Rule 4 holds, because `wallets/` never imports `store/`; only this top-level root does.

Acceptance (`HttpDataApiClient` over `httpx.MockTransport` serving S3 fixtures plus synthetic terminal pages; store in `tmp_path`):
1. `fetch`, then `score --as-of <after the fixture rows>`:
   - The store holds one `wallet.positions_fetched` per seeded wallet and one `wallet.smart_set`.
   - Exit code is 0, and `duplicate_conflicts == 0`.
2. A second `fetch` (the CLOSED run is served `v2_positions_closed_since.json`):
   - It sends `start=` on the CLOSED requests of every wallet that already has rows, and no `start` on the unredeemed runs.
   - Rows unchanged since the first fetch are not stored again.
3. `score --no-save` appends nothing (`last_seq` unchanged) and prints the table.
4. Re-scoring with an earlier `--as-of` gives a set built only from rows that pass the S7 cut, so S7 criteria 2 and 4 hold end to end.
5. `main(["score", "--config", <file with unknown scorer>])` returns 2 and opens no store.

### S11. `pre_kickoff@1` timing scorer (OP7: in Phase 2, right after S10)

**Definition.** Closing-line value (CLV): do a wallet's buys before kickoff beat the price at kickoff? Under D1 we exit before kickoff, so this is the edge we can copy.

**Inputs and sources (decided here):**
- **Trades** come from `/v2/trades?user=<w>&taker_only=false&start=<epoch s>&limit=1000`, paged by cursor. The addendum confirms `start` is honoured together with `user`, and rows come newest first (DAA timing section).
  - `/v2/trades` was chosen over `/v2/activity` because it has the higher rate limit (300 vs 200 per 10 s, DA§5) and smaller rows.
  - Trades are fetched for every seeded wallet; only rows in `store_leagues` are stored (OP9 re-revised).
- **Kickoff times:**
  - **Source of truth:** Gamma `gameStartTime`, which equals the market `endDate` on game markets (DAA timing section).
  - **What the plan reads:** the **recording store**, whose values come from Gamma discovery. These are the `market.discovered` (`game_start_at`) and `market.lifecycle_changed` (`new_game_start_at`) events, taking the latest value per `condition_id`. A latest value of "unknown" means no kickoff.
  - Consequence: this scorer only sees games since the recorder started (late Nov 2026). Its effective window grows daily up to the 180-day lookback.
  - A Gamma backfill for older games is not built (out of scope; about 80 more lines).
- **Close (the price at kickoff)** for token `k` with kickoff `K`, tried in this order:
  1. `band_mid` (amended 2026-12-16, C6): seed from the **latest snapshot of `k` within `[K − 2 h, K)`**, then fold `k`'s band events up to (not including) `K` with the shared `BandBook`. The recorder snapshots only after a book message (BS7, NEX F11), so a quiet book often has no snapshot in the last 15 min although its deltas are exact; requiring one there dropped quiet markets. **CF21 validity:** the interval ends, and the book is discarded until the next snapshot, on a `local_seq` break within a run, a new `run_id`, or a `FeedStatus` for `k` (or for all tokens) of kind `resync_requested`, `unsubscribed`, `disconnected`, `stopped` or `started` between that snapshot and `K`. If the book has a valid base and both a best bid and a best ask at `K`, the close is `(bid + ask) / 2`; otherwise fall through.
  2. `band_sibling`: if `k` has no usable band but the other token of the same binary `condition_id` does, the close is `1 − sibling mid`. This is needed because `both_books="neg_risk"` records only one side of non-neg-risk moneylines.
  3. `data_api_trade`: otherwise, the price of the last stored `WalletTrade` on `k` from **any** fetched wallet, with `at` in `[K − 30 min, K]`. This costs no extra requests. Per-market `/v2/trades?condition=` crawling is too costly (DA§3).
  4. `none`: otherwise the close is missing. The scorer skips that market, and fetch counts it by source.
- **When closes are worked out:** once per token, on the first fetch with `now ≥ K + 1 h`, and only for tokens that appear in stored trades and have a kickoff.
  - The result, including `none`, is stored as `wallet.closes_resolved` and never recomputed. This keeps re-scoring reproducible after band books are deleted (30-day book retention).
  - Tokens first seen more than 30 days after kickoff can only get sources 3 or 4.

#### S11a. wallets: per-wallet trades fetch
Files: `src/polymake/wallets/fetch.py`, `tests/wallets/test_fetch_trades.py`.
Behaviour:
- `async fetch_trades(source, wallet, *, since) -> WalletTradesFetched | None` makes one `/v2/trades` paging run with `user`, `taker_only=false`, `start=<epoch s of since>` and `limit=1000`.
  - `PAGE_CAP`, the `capped` flag and failure handling are as in S6. `fetch_trades` keeps every league; `run_fetch_trades` applies the S6 `store_leagues` filter.
  - Rows are deduped on the S1 trade key.
  - Stored and dropped rows are counted per league prefix in the report.
- `trade_watermarks(events)`: as S6 `watermarks`, on the max `at`.
- `async run_fetch_trades(source, wallets, store_events, *, floor, clock, store_leagues, full=False) -> (events, FetchReport)`. `since` per wallet is `max(watermark − 1 d, floor)` (`full`: `floor`). The caller passes `floor` (S11d: the earliest known kickoff − 1 d).

Acceptance (ScriptedDataApi over the S3 trades fixtures plus a synthetic terminal page):
1. The trades p1/p2 fixtures give one event with all rows of both pages. The requests carry exactly `user`, `taker_only=false`, `start` and `limit`, plus `cursor` from p2 on.
2. With watermark `W` and `floor < W − 1 d`, `start` is the epoch of `W − 86400 s`. With no watermark, `start` is the epoch of `floor`.
3. A row repeated across p1 and p2 is stored once. Rows of any league are stored and counted under their prefix.
4. More than `PAGE_CAP` pages gives `capped=True`. A `DataApiError` gives `None`, and the other wallets continue.

#### S11b. wallets: kickoffs and closes (pure)
Files: `src/polymake/wallets/closes.py`, `tests/wallets/test_closes.py`.
Behaviour:
- `kickoffs_from(events) -> dict[condition_id, Kickoff(kickoff_at, token_ids)]`
- `band_mid(band_events, *, kickoff) -> Decimal | None` (events with `ts ≥ kickoff` are ignored)
- `trade_close(trades, *, token_id, kickoff) -> Decimal | None`
- `resolve_close(token_id, kickoff, *, own_band, sibling_band, trades) -> TokenClose` (applies the order above)
- `tokens_to_resolve(history, kickoffs, *, now) -> list[token_id]`

Band test events are copies of the golden `book.band_snapshot` / `book.band_delta` with overrides.
Acceptance (`K = T0`):
1. `market.discovered` with kickoff `T`, then `lifecycle_changed` to `T2`, gives `T2`. A later `lifecycle_changed` from `T2` to unknown removes the market.
2. A snapshot at `K−12m` (bid 0.47, ask 0.49), then a delta at `K−1m` moving the best ask to 0.50, gives a `band_mid` of 0.485. A delta at `K` is ignored.
3. Deltas only, with no snapshot in the window, give `None`. A book with no asks gives `None`.
4. When the own token has no band and the sibling's mid is 0.62, the result is `TokenClose(price=0.38, source="band_sibling")`.
5. No band at all, with pooled trades on `k`:
   - Trades at `K−40m` (0.40), `K−10m` (0.45) and `K+1m` (0.60) give `price=0.45, source="data_api_trade"`.
   - Only the `K−40m` trade gives `price=None, source="none"`.
6. `tokens_to_resolve`:
   - It excludes `k` at `now = K + 59 m` and includes it at `K + 1 h`.
   - It never returns a token already in a stored closes event (even as `none`), or a token whose market has no kickoff.

#### S11c. wallets: `pre_kickoff@1` scorer (OP11, decided)
Files: `src/polymake/wallets/scorers/pre_kickoff.py`, `wallets/scorers/__init__.py` (register), `tests/wallets/test_pre_kickoff.py`.
Behaviour. Constants pinned in code: the same 8 leagues, lookback 180 d, and `MarketMakerRule(0.5, 100, 5)`.
1. Scored markets are those with a wallet BUY trade on token `k` where all of these hold:
   - `league_of(event_slug)` is in the league set
   - `k` has a close with a price (the close is the mid)
   - `as_of − 180 d ≤ kickoff_at ≤ as_of`
   - the trade's `at < kickoff_at`

   SELLs and trades at or after kickoff are ignored.
2. Per market (`condition_id`), the gain by kickoff is `clv_m = Σ size × (close − price) / Σ size`, in price units (cents, size-weighted). Price units are used rather than returns, so long shots do not dominate.
3. **Market-maker exclusion (same rule as S8):** `is_market_maker` runs over the wallet's position rows in the league set with `known_at ≥ as_of − 180 d`. A wallet with no such rows is not excluded.
4. Select when `n ≥ 20`, `mean(clv_m) ≥ 0.01` and the share of markets with `clv_m > 0` is `≥ 0.55`.
5. `score = mean(clv_m)`, quantized to `0.0001`. `n_markets = n`.

Acceptance (`T0` as `as_of`; closes, trades and positions are built in the test):
1. 20 markets, each a BUY of 100 at 0.40 one hour before kickoff, with close 0.42: selected, with `score == Decimal("0.0200")` and `n_markets == 20`.
2. The same with 19 markets: not selected.
3. Within one market, a BUY of 100 at 0.40 and a BUY of 300 at 0.44, with close 0.45, give `clv_m == 0.02`.
4. None of these change `n`:
   - a BUY 5 min after kickoff
   - a BUY on a token whose close source is `none`
   - a SELL
   - a market with `kickoff_at > as_of`
   - a market older than 180 d
5. 20 markets, 10 at +0.05 and 10 at −0.01 (mean 0.02, beat share 0.50): not selected.
6. Market-maker positions:
   - Criterion 1's wallet, plus position rows two-sided in 11 of 20 markets, is excluded.
   - With 10 of 20 two-sided, it is selected.
   - With positions that trigger rule (b) (as in S8 criterion 8), it is excluded.
7. `resolve(PluginRef(kind="wallet_scorer", definition_id="pre_kickoff", version="1"))` returns the scorer.

#### S11d. composition root: trades and closes in `fetch`
Files:
- `src/polymake/wallets_cli.py`
- `config/wallets.toml` (add `pre_kickoff@1` to `scorers`; set `recording_store_path`)
- `tests/integration/test_wallets_job.py`

Behaviour:
- After positions, if `cfg.recording_store_path` is set, `fetch` opens the recording store **for reading only**. It calls `replay` and `read_book`, and never `append`. Then:
  1. It builds kickoffs from the market events.
  2. It runs `run_fetch_trades` with `floor = min(kickoff) − 1 d`.
  3. For each token from `tokens_to_resolve`, it reads `read_book(k, start=K−2h, end=K)` (and the sibling's) and the recording store's `FeedStatus` events in `[K−2h, K)` and the time of its last event of any kind before `K`, and calls `resolve_close` with them (C6).
  4. It appends the trades events, and one `wallet.closes_resolved` when there are closes, to the wallets store. It prints closes by source.
- If `recording_store_path` is unset or missing, trades and closes are skipped with a warning, and positions are fetched as before.

Acceptance (MockTransport serves the S3 fixtures; a recording store in `tmp_path` is filled in the test with golden `market.discovered` and band events whose ids match the trades fixture):
1. `fetch` appends one `wallet.trades_fetched` per seeded wallet, and one `wallet.closes_resolved` with a `band_mid` close for the fixture token. The first trades request has `start = epoch(min kickoff − 1 d)`.
2. A second `fetch` appends no close for tokens already resolved, and its trades requests use `start = watermark − 1 d`.
3. The recording store's `last_seq` is unchanged after `fetch`.
4. `score` with both refs appends two sets in config order (the `pre_kickoff` set may be empty). Exit code is 0.
5. With `recording_store_path` unset, there are no trades requests and no closes event, and the exit code is 0.

### S12. (deferred, OP2) wallets: seed from recorded markets
This step would seed candidates from `/v2/trades?condition=<cid>&taker_only=false` for resolved markets in the recording store. That reduces selection bias (R1), but costs many pages per busy market (DA§3). **Deferred.** The operator agrees that wider discovery will likely be needed later, because leaderboard wallets are already widely copied.

### N1. (OP8: after the first real fetch) exploration notebook
**Done 2026-12-17:** `notebooks/wallets_explore.ipynb` (deps: `uv sync --group explore`); operator runbook in `docs/runbook-wallets.md`.

`notebooks/wallets_explore.ipynb` is outside `src/` and untested. It calls `history.fold` and `cut` on a copy of the wallets store. Its dependencies go in an optional `explore` group, not in `dependencies`. Build it after the first real `fetch`. It is also where the OP10 market-maker thresholds get calibrated; any new values become a new scorer version. The operator may later want the notebook as a UI view (Phase 6); that is not part of this plan.

---

## 4. Fixtures needed (S3; recorded with `curl` by the orchestrator, curated by the tester)

`W` = `0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e`, a directional sports wallet (FX).

| File | Request | State | Used by |
|---|---|---|---|
| `v2_positions_closed_sample.json` | `/v2/positions?user=<w>&status=CLOSED&limit=2` | exists (PR #69) | S4, S7, S8 (copy base) |
| `v2_trades_sample.json` | `/v2/trades?condition=…` (market form) | exists (PR #69) | S4 criterion 7, S11c (copy base) |
| `v2_leaderboard_sports_p1.json`, `_p2.json` | `/v2/leaderboard?category=sports&time_period=month&sort_by=PNL&limit=3`, then `cursor=` (p2 is not a last page) | recorded 2026-12-16 | S4, S6, S10 |
| `v2_positions_closed_p1.json`, `_p2.json` | `W`: `status=CLOSED&sort_by=TIMESTAMP&sort_direction=DESC&limit=5`, then `cursor=` (p2 is not a last page) | recorded 2026-12-16 | S4, S5, S6, S10 |
| `v2_positions_redeemable.json`, `v2_positions_redeemable_lost.json` | `W` with each status (`limit=5`). Both hold the same five unredeemed lost rows (`current_price` 0, row `status` "REDEEMABLE"). | recorded 2026-12-16 | S4 criterion 3, S6, S7 |
| `v2_positions_closed_since.json` | `W`: `status=CLOSED&sort_by=TIMESTAMP&sort_direction=DESC&start=1797345753&limit=5` | recorded 2026-12-16 | S10 criterion 2 |
| `v2_positions_closed_nongame.json` | `W`: `status=CLOSED&sort_by=TIMESTAMP&sort_direction=DESC&end=1795468850&limit=5`. The first row is the non-game `next-ceo-of-nvidia`; the rest are NBA game rows. | recorded 2026-12-16 | S4 criterion 8, S6 criterion 3 |
| `v2_trades_user_p1.json`, `_p2.json` | `W`: `/v2/trades?user=<w>&taker_only=false&start=<epoch ≥ 2026-11-25>&limit=5`, then `cursor=` | **not yet recorded**; needed before S11a and S11d | S11a, S11d |

**Synthetic, built in test code and marked as such:**
- terminal pages (section 3 conventions)
- error bodies (429 `rate_limited`, 400 `restart pagination`, 400 for a CSV status), from the documented error schema (DA§2, DA§5)
- a cross-run duplicate with CLOSED (S6 criterion 5)
- `end_date: "1970-01-01"` (S4 criterion 4)
- an other-league trade row, if the recorded trades pages have none (S11a criterion 3)

Except for the terminal pages and the error bodies, these are copies of recorded rows with fields overridden.

Recording-store data for S11b and S11d (`market.discovered`, `market.lifecycle_changed`, band snapshots and deltas) is built in test code from the existing golden events in `tests/fixtures/events/golden/`, with ids and times overridden. No new recording is needed.

---

## 5. Risks and open questions

### 5.1 Answered by research (DAA and FX, 2026-12-16): applied in this revision
- **RQ1.** Lost positions that are never redeemed stay unredeemed indefinitely (seen up to 54 days). Their row `status` reads `"REDEEMABLE"`.
  - The recordings show that `status=REDEEMABLE` returns the same lost rows as `status=REDEEMABLE_LOST` (FX). So rows are deduped by `token_id` across runs, and **lost is taken from `current_price == 0`**, not from the run.
  - `total_pnl` holds the full loss including fees. On lost rows `realized_pnl` is only the fees, so `sports_pnl@1` pins `total_pnl`.
  - CLOSED `realized_pnl` and `total_pnl` are **net** of fees: the fee is inside `avg_price` (corrected, C2). `entry_fees_usdc` is shown for information.
  - Still unknown: whether lost rows ever expire. If they do, losses vanish from later fetches but stay in stored history.
- **RQ2.** A CSV `status` is HTTP 400, so there is one call per status.
- **RQ3 (corrected, C2).** On CLOSED rows `avg_price` includes the entry fee, so `avg_price × total_size` is the fee-inclusive cost. On unredeemed rows `avg_price` excludes it.
- **RQ4.** No category or league field exists on positions or trades; the `event_slug` prefix is the only cheap tag.
  - The prefix is reliable back to 2025-10 for `nba`, `nfl`, `lal`, `ucl`, `epl` and `bun`, including companion events.
  - `sea-` and `fl1-` are not yet seen on positions, and year-less slugs exist. Settled 2026-12-17: the real fetch verified all 8 prefixes tag correctly. `rows_by_league` and `dropped_by_league` keep mis-tags visible.
- **RQ5.** `end_date` is the UTC kickoff date (the `1970-01-01` sentinel means none), and resolution comes 2 to 4 h after kickoff. `known_at` keeps `+2 days` (reason in S7).
- **RQ6.** `start` and `end` are inclusive on `last_event_at`. `sort_by=TIMESTAMP` sorts on it, newest first with `DESC`. Rows are cumulative per (wallet, token), which is inferred; the latest version is used.
  - New in this revision: on unredeemed rows `last_event_at` is the last trade, so those runs send no `start` (S6).
- **RQ7.** The leaderboard pages past 1,000, with no cap found at 2,000. CLOSED history reaches at least 14 months. Recorded p2 pages still carry cursors (FX).

### 5.2 Still for `polymarket-researcher` (do not guess)
- **RQ8: answered 2026-12-16 (curl; DA addendum "RQ8 and RQ11").** Yes: `/v2/trades?user=W&taker_only=false` includes the wallet's maker fills (same window: 78 rows with `taker_only=true`, 200 with `false`, all `proxy_wallet` = W). Fixtures `v2_trades_user_p1/_p2.json` recorded. No longer blocks S11a.
- **RQ9.** After NEX, is the Data API trade `timestamp` the match time or the settlement time, and how far apart can they be? This only matters for trades within seconds of kickoff.
- **RQ11 (corrected 2026-12-16, C2).** `entry_fees_usdc` is on every row. **CLOSED rows: the fee is inside `avg_price`, so `total_pnl` is already net** (single-fill check: bought 37,000 at 0.50 with fee 462.50 → `avg_price` 0.5125 = 0.50 + 462.50/37,000, `realized_pnl` 18,037.50 = 37,000 × (1 − 0.5125)). Unredeemed lost rows: `avg_price` excludes the fee and `total_pnl` = −(`entry_cost_usdc` + `entry_fees_usdc`). So `total_pnl` is net of fees on every row.
- **RQ12 (new; does not block).** Is `status=REDEEMABLE` always a superset of `REDEEMABLE_LOST`, covering every unredeemed resolved row, won or lost?
  - The recordings suggest so. The DAA's "REDEEMABLE returned only winners" on another wallet is consistent with that, because the default sort is `CURRENT_VALUE` descending, which lists winners first.
  - If yes, a later step can drop the `REDEEMABLE_LOST` run and save requests. Until then, all three runs are fetched and deduped.

### 5.3 For the operator
- **RQ10b: decided 2026-12-16 (operator): use `known_at` alone for unredeemed rows too.** Background: The decided RQ10 cut keeps CLOSED rows by their own timestamps, but unredeemed rows only when they were fetched by `as_of`. Before the first real fetch (2026-12-16), this keeps winners (CLOSED) but drops never-redeemed losers.
  - So past-dated sets are biased **upward**. This is the RQ1 bias: one leaderboard wallet had 39 of 40 CLOSED rows positive while its unredeemed list held big losses. Before the fix, past-dated sets were empty instead.
  - Option (planner's view; needs an explicit pick): use `known_at` alone for unredeemed rows too. It does not look ahead:
    - `last_event_at` is the wallet's last trade, so a version with `known_at ≤ as_of` has no trades after `as_of`.
    - The outcome is fixed once the market resolves.
    - The only remaining gap is rows redeemed after `as_of`, which appear as CLOSED with a later timestamp. They drop out; nothing leaks.

### 5.3b Corrections from the S4, S5 and S7 reviews (2026-12-16)
- **C1:** one cursor rule, owned by `parse_page`; S6 switches `iter_pages` to it.
- **C2:** CLOSED `avg_price` includes the entry fee, so `total_pnl` is net on every row; `net_pnl = total_pnl`, cost is fee-inclusive (S4 criterion 2, S8, RQ3, RQ11 updated). The earlier "gross of fees" reading would have counted fees twice.
- **C3:** S6 skips and counts rows that fail to parse (`bad_rows`).
- **C4:** S7 does not keep the fetch `ts`.
- **C5:** risk R1b, late resolution.

- **C6 (2026-12-16, operator-approved, S11b review):** `band_mid` seeds from the latest snapshot within 2 h before kickoff (not 15 min) and honours CF21 validity (local_seq breaks, new runs, feed statuses), so quiet markets aren't dropped and a recorded feed outage can't store a stale close. **Liveness:** an outage that writes no status (crash, kill, Mac sleep, unplugged drive) is caught by requiring a recording-store event (any token or status) within 5 min before K (`recorder_alive_at`, supplied by S11d); otherwise band sources are skipped. `feed_events` and `recorder_alive_at` are required arguments. `trade_close` ties within the last second use the midpoint of the lowest and highest price (side-neutral).

### 5.4 Engineering risks
- **R1, selection bias.** Today's all-time leaderboard is chosen with hindsight. Re-scoring at a past `as_of` limits leakage per row, but the candidate pool is still biased. Phase 3 backtests must treat sets built before about 2026-12-16 as optimistic, or use S12.
- **R1b, late resolution (C5).** `known_at` for unredeemed rows assumes the market resolves within `end_date + 2 days` (a game). A postponed game, or a league-prefixed non-game market with no `end_date`, can resolve later, so such a row could count a few days early in a past-dated cut. Accepted; revisit if the notebook shows such rows.
- **R2, storage and requests.** Only `store_leagues` rows are stored (OP9 re-revised); watermarks also count rows read but not stored (`scanned_through`), and both unredeemed runs are read in full on every fetch, returning overlapping rows (FX).
  - Skipping unchanged rows (S6) keeps the store growing only with real changes. `FetchReport` prints new, unchanged and per-league row counts.
  - RQ12 may let one run go.
- **R3, capped wallets and market makers (OP10).** Capped wallets are scored on their most recent ≤ 10k rows per run, so their 180-day window may be truncated. They are flagged `capped`, not excluded.
  - The OP10 thresholds (50%, 100 shares, 5 markets per game) come from **two wallets only** and are uncalibrated. They are revisited in N1, and any change becomes a new version.
  - Known edge cases are dust on the other side (from a split or merge), traders who flip sides in-play, and small-stake directional bettors who spread over props.
- **R4, store contention.** Under OP1 A, the wallets job writes its own store file. From S11d on it also **reads** the live recording store (WAL; readers do not block the writer). If opening it through `SqliteEventStore.open` writes anything (for example schema setup), S11d stops and asks for a read-only open in `store/`. That would be a separate `store/` step, not part of this plan.
- **R5, cursor restarts.** CLOSED cursors can return `restart pagination` (DA§2). The client restarts once and dedupes by `token_id`; a second failure marks the wallet failed. Ties on `last_event_at` are paged stably, because the cursor embeds the token id (DAA-RQ6).
- **R6, stale band books.** A feed outage just before kickoff can leave a stale book inside the 15-min window. `band_mid` does not read `feed.status` in @1. A stricter rule would be a new version.
- **R7, short timing history.** `pre_kickoff@1` sees only games recorded since late Nov 2026, so early sets come from few markets. `n ≥ 20` guards this. A Gamma backfill is the fix if needed later.

---

## 6. Phase 3 carry-forward (not built here)

- **CF-W1.** The set active at time `t` for a `(definition_id, version)` is the latest `wallet.smart_set` with event `ts ≤ t` (not `as_of`). The signal engine replays it from the wallets store at startup.
- **CF-W2, the WS→wallet join.** WS trades have no wallet and an empty hash under NEX (DA§1). The recommended approach is a delayed lookup:
  - poll `/v2/trades?condition=<cid>&taker_only=true` for traded markets
  - fuzzy-match on token, side, price, size (with tolerance) and time (about 2 to 3 s)
  - publish an async `trade.attributed` enrichment, and never guess wallets in ambiguous matches

  It depends on the separate lag-measurement spike. The `DataApiSource` from S5 can be reused for it.
- **CF-W3.** `SignalRule.evaluate` already takes `Mapping[str, Decimal]`. Phase 3 builds it from `SmartWalletSet.wallets`.

---

## 7. Operator decisions

| # | Question | Decision |
|---|---|---|
| OP1 | Where wallet history lives | 2026-12-16. **A**: a separate `SqliteEventStore` file, `<data_dir>/wallets.sqlite`. |
| OP2 | Seeding | 2026-12-16. **Leaderboard sports `all` + `month`, top 500 each.** S12 (seed from recorded markets) stays deferred. The operator agrees wider discovery will likely be needed later, because leaderboard wallets are already copied. |
| OP3 | `sports_pnl@1` thresholds | 2026-12-16. **≥ 30 markets, ROI ≥ 5%, PnL without the single best market ≥ $1,000, 180-day lookback.** |
| OP4 | Leagues that count | 2026-12-16. **Our 8 trading leagues**, pinned in each scorer version. |
| OP5 | Refresh cadence | 2026-12-16. **Run daily by the operator, with on-demand runs**; no scheduler built. |
| OP6 | Scorer parameters | 2026-12-16. **Pinned in code per version**; config picks refs only. |
| OP7 | Timing scorer | 2026-12-16. **`pre_kickoff@1` (S11, closing-line value) is in Phase 2**, built right after S10. With D1's exit before kickoff, we profit from price movement after their entry, not from the game result. |
| OP8 | Notebook | 2026-12-16. **N1 after the first real fetch.** It may later become a UI view (Phase 6), outside this plan. |
| OP9 | Rows stored | *Superseded by the re-revised row below.* **REVISED 2026-12-16: store ALL positions and trades, in every league; filter by league at scoring time.** The same pages are fetched either way, and filtering at fetch time loses mis-tagged data for good (`sea-`/`fl1-` unverified, year-less slugs). The fetch-time filter and the "wider league list re-fetches" mechanism are removed. The fetch summary counts rows per league prefix. RQ4 no longer blocks S6. |
| OP9 (re-revised) | Rows stored | **RE-REVISED 2026-12-17: store only `store_leagues` (default our 8) at fetch time, configurable** (`["*"]` keeps all). The default is the shared `DEFAULT_LEAGUE_CODES` (`polymake.events`), the same list discovery uses; scorers keep their pinned sets (OP6). The real fetch verified all 8 prefixes tag correctly. Widening needs one `polymake-wallets fetch --full` to backfill; the summary counts dropped rows per prefix. Watermarks include rows read but not stored (`scanned_through` on both fetched payloads, fix (b) 2026-12-17), so wallets betting mostly outside `store_leagues` don't re-read their history every run. | **`scanned_through` keeps `schema_version` 1 (operator, 2026-12-17):** the field is optional and every existing event still parses; the wallets store is rebuilt fresh after this change and nothing else reads these events yet, so foundation R3's version bump and ADR are not needed here.
| OP10 | Page cap and market makers | **REFINED 2026-12-16.** Keep the 10-page cap per run, for download cost only. Capped wallets are kept and flagged `capped`. The market-maker exclusion combines signals, pinned per scorer version: exclude if the share of two-sided markets is > 50%, **or** if the median position size is < 100 shares **and** the median number of distinct markets per game is ≥ 5. The thresholds are uncalibrated (two wallets) and get revisited with N1 as a new version. |
| OP11 | `pre_kickoff@1` thresholds | **Decided 2026-12-16:** ≥ 20 markets, size-weighted average gain by kickoff ≥ 1¢ (size-weighted per market, mean over markets, close = mid), gain in ≥ 55% of markets, 180-day lookback, and the same OP10 exclusion. |
| OP12 | Size target | **Decided 2026-12-16:** no size target or hard cap as a gate. The per-module table stays as an estimate, and tests stay lean and behaviour-level. |
| RQ10 | `as_of` cut for re-scoring past dates | **Decided 2026-12-16:** finished positions count by their own timestamps (closed or resolved by `as_of`, with the `known_at` lag). |
| RQ10b | Unredeemed rows in the `as_of` cut | **Decided 2026-12-16:** unredeemed rows also count by `known_at` alone, whenever fetched, so never-redeemed losers are not missing from past-dated sets (section 5.3). |

## 8. Out of scope

- The live WS→wallet join, attribution and the lag spike (CF-W2).
- Signals, strategy, risk, execution, watchers and UI (including any UI view of N1).
- `/v2/resolutions`, and per-market `/v2/trades?condition=` crawling (S12, deferred).
- The leaderboard volume/PnL ratio as a market-maker signal (DAA; a later version if N1 shows it helps).
- Dropping the `REDEEMABLE_LOST` run (only after RQ12).
- A Gamma kickoff backfill for games before the recorder started.
- Any long-running service, scheduler, Redis or NATS, metrics file or retention.
- A read-only open mode for `store/` (R4; a separate step if needed).
- Sharing HTTP code with discovery.

## 9. Hard-rule check

| Rule | Compliance |
|---|---|
| 1. Paper default | No order code. The live flag is never read or written (the S18.5 guard covers `config/` and `pyproject.toml`). |
| 2. No secrets | The Data API is public. The client sends no credentials and reads no environment (S5 criterion 1). Fixtures are scrubbed (S3 criterion 3). |
| 3. Offline tests | ScriptedDataApi and `MockTransport`, with an injected clock and sleep. Terminal pages and error bodies are synthetic in test code. Recording-store data is built in test code in `tmp_path`. The only network test is `@pytest.mark.live` (S5 criterion 8). Fixtures are recorded once by the orchestrator, outside the tests. |
| 4. Bus-only coupling | `wallets/` imports only `events/` (including the shared `BandBook` and market events), `contracts/` and itself. `httpx` is allowed there by S18.6. Store wiring, including the read-only use of the recording store, is only in the top-level `wallets_cli.py`. Output reaches Phase 3 as stored events. |
| 5. Execution-only orders | Read-only GETs. No `place_order`. |
| 6. Pluggable smart money | Definitions sit behind `WalletScorer`, picked by `PluginRef` in config through a registry. Each scorer version pins its league set, thresholds, fee treatment and market-maker rule. A new definition with other leagues needs `store_leagues` widened and one `fetch --full` (OP9 re-revised). |
