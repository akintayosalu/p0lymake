# Plan: explorer memory (flat, steady at most 1.5 GB)

Status: **draft, waiting for operator answers (section 10).** PR 1 and PR 2 change no output and are not blocked. PRs 3 and 4 will probably be replaced by a read model (section 8 note).
Read against `main` at `af43716` for the explorer code (`src/polymake/explorer_cli.py`, `src/polymake/explorer/`). The deploy files come from `main` after #146 (`deploy/systemd/polymake-explorer.service`, `docs/runbook-server.md`).

## 1. Goal

`polymake-explorer` (component 11 UI: `explorer_cli.py` plus `explorer/`) runs on the 8 GB Lightsail box in `--public` mode. It needs about 5 GB, and its memory grows with every day of stored history. This plan cuts it to a steady RSS of at most 1.5 GB, with a refresh peak of at most 1.8 GB. It also makes memory **flat as days pass**, gets loading to about 60 s and every endpoint under 5 s. The views keep the same API output, except for the agreed windowing (section 7, PR 3 and PR 4). Every code change is inside the explorer, plus one unit file and the runbook. No other component, event type or contract changes.

## 2. What the code says (verified on `af43716`)

The earlier pass's hypotheses all hold:

- **H1** `wallets/history.fold` keeps full pydantic `WalletTrade` rows for every wallet (`History.trades`, then `Explorer._trades`). The views read only `token_id, condition_id, outcome_index, side, price, size, at, event_slug`. Trade `title` and `outcome` are never read, and `tx_hash` is only part of the dedupe key.
- **H2** `fold` appends every stored version of a position (`by_token.setdefault(...).append(p)`). The views read only `versions[-1]` (`verdicts`, `Catalog`, `bet_json`), using `token_id, condition_id, outcome_index, current_price, total_pnl, run, slug, event_slug, title, outcome`.
- **H3** `_read_wallets` builds `events = [se.event async for se in store.replay(...)]` before it folds.
- **H4** `refresh_stores` folds a new `History` and builds a new `Explorer` while `self._data` still holds the old ones. It does this on every 10-minute check where `last_seq` moved. It also rebuilds the `Explorer` (a full `Catalog` pass over every trade and position) whenever the recording gains market events.
- **H5** `ClosesResolved` is read and folded into `History.closes`, and nothing in the explorer reads it.
- **H6** On every 60 s paper refresh, `_read_paper` calls `base.book[0].copy()`, which runs `copy.deepcopy` on every `Portfolio`, even when no event arrived.
- **H7** `_Seen.markets` holds every recorded market event as a pydantic object. `_recorder` rebuilds `markets_by_token(self.data.seen.markets)` on every wallet or market request.
- **Also:** `Explorer.trade_span()` builds a list of every trade's `at` on each `/api/meta` call. `bets_of` re-sorts a wallet's whole trade history on every request, for every picked wallet (`/api/markets` with 50 to 500 wallets).
- **H8** (glibc arenas): this is a Linux allocator setting, not something in the code. The `ARENA=2` run (section 4) and D1 check it.

What this pass found in addition:

- **N1. There are no "why not selected" verdicts on `main`.** A wallet outside the sets appears only in two places:
  - in non-public mode, on the Wallets tab with `scope=all`, as an unranked row with the same bet tallies as any other;
  - on its own wallet page.

  Public mode drops `set`, `scope` and `orders` (`public._DROPPED`), and the page hides the scope control. **But `/api/wallet` still serves any of the ~1,140 stored wallets** when someone types the address or a short id (`_wallet` checks `ex.wallets`, and `_resolve` resolves against all of them). So public mode does not yet hide wallets outside the sets.

  The UI only links to wallets in the newest set (Wallets and Markets tabs, market pages) and to wallets in sets the paper store holds (strategy wallets, and `signalCell` in paper trades). Outside the sets, a wallet only needs its address, its `capped` flag and its share of the market cards (names and verdicts).
- **N2. Market cards depend on every wallet.** `Catalog` names a card from the first wallet (in dict insertion order) whose latest position has a title. It takes outcome tokens from every trade, and votes on results from every wallet's latest position. Dropping wallets or trades before the cards are built would change names and results of visible markets. The fold therefore has to build card inputs from all wallets before anything is dropped (PR 3, W1).
- **N3. The paper side grows with history too.**
  - `SignalLog._orders` keeps every stored order: 61,819 so far, and it grows by thousands a day.
  - `PaperBook` keeps every intent and signal.
  - `_Paper.feed` keeps every `FeedStatus`, but `book_at` reads only `[at - BAND_LOOKBACK, at)`.
  - At load, `_read_paper` holds every paper event in one list.
- **N4. Smart sets grow by about 3 a day in each store.** `_Loaded.sets` and `_Paper.sets` keep every one, and each holds up to about 500 pydantic `WalletScore` rows.
- **N5. Bet granularity.** A bet is all of a wallet's fills on a token from its first buy on. If old trades were cut at the window edge, a newer buy on an old bet would show up as a new bet. So the window must cut whole bets (PR 3, W1).
- **N6.** `explorer_cli` imports `polymake.wallets.history.fold`. After PR 2 the explorer has its own fold, and it reads the store as before.

## 3. Measurements

The K rows are from the server on 2026-12-26 unless noted. The E rows come from `research/explorer_rss.py` (G2), run as in section 4: once on the current code (the "before" run), then the same way after each PR deploys.

| # | What | Value | How |
|---|---|---|---|
| K1 | Explorer RSS under `MemoryHigh=3G` | 3.2 GB RSS + ~2.0 GB swap (needs ~5 GB) | systemd, ps |
| K2 | Load time | 944 s on the server; ~60 s on the Mac | log "loaded 1140 wallets, 0 recorded market events, 3 paper portfolios in 944.4 s" |
| K3 | `/api/markets` / `/api/meta` | 36 s (past Caddy's 30 s) / ~2.3 s | direct to 127.0.0.1 |
| K4 | Signals replay | 61,819 orders in 2.8 s | log |
| K5 | Stores | wallets ~796 MB, paper ~884 MB, recording none (Phase A) | `du` |
| E1 | Load: `load_s`, `rss_mb` after gc, `maxrss_mb` (the process's lifetime peak) | **before (2026-12-30, `71f01ba`, wallets and paper snapshots of 12-25):** `load_s` 70.9, `rss_mb` 4,640, `maxrss_mb` 4,640; **after PR 2 (`ab2dc03`):** `load_s` 86.3, `rss_mb` 1,012 | `loaded` line |
| E2 | Each golden route's `ms` and status, public mode | **before:** every route under 0.5 s with no swapping (`meta` 162 ms, `markets` 21 ms, `strategy_wallets` 423 ms), so K3's 36 s was swap; **after PR 2:** slowest route 244 ms | `route` lines |
| E3 | Refresh (H4): `refresh_s`, `refresh_peak_mb` (the refresh's own peak: `VmHWM`, reset just before it), `rss_mb` right after it | **before:** killed at the 6.5 GB cap (memory peak 6.3 GB); **after PR 2:** peak 1,346 MB, 1,177 MB after | `refreshed` line |
| E4 | The `_known` pin: `rss_mb` − `rss_unpinned_mb`, the old state that public mode's short-id cache holds after a refresh until a request resolves a wallet. A lower bound: freed memory isn't always returned to the OS | **before:** no value (the refresh was killed) | `refreshed` line |
| E5 | The live explorer just before the stop: `MemoryCurrent`, `MemorySwapCurrent`, `MemoryPeak` | **before:** 3.2 GB RAM + 1.7 GB swap | `systemctl show` in the block |

**Paper data (2026-12-31, not foreseen in section 8's order).** With the full paper store on the server (275,000 orders), the explorer held 2.3 GB. Measured on the Mac's store of 2026-12-29 (251,139 orders), the paper part alone held 1,426 MB: the load kept every stored event in one list, and each order had its own copy of its wallet, market and names. Reading one event at a time and sharing repeated text brings it to 240 MB (peak 310 MB) with identical views. The load took 100 s instead of 50 s from a USB drive; the server's time is still to be measured. The orders still grow by about 25,000 a day.

## 4. Step M: measure on the server (operator)

The run is one short-lived process. It runs as `polymake` through `systemd-run` with `MemoryMax=6500M` and swap off (`MemorySwapMax=0`), so a run that grows too large is killed and doesn't push the box into swap. `OOMScoreAdjust=900` makes the kernel kill it first. The explorer is stopped for the run: the public site shows Caddy's error page for the length of a load plus a refresh (about 30 min before PR 2, K2). The stores are opened read-only, and live prices are off, so the run makes no network request.

On the current code the refresh may not fit: it holds about twice the wallets part (section 8 table). The `loaded` and `route` lines print first, so a run killed during the refresh still reports them. A non-zero `exit` line with no `refreshed` line is then the "before" refresh result.

**On the Mac, once, from the root of the worktree** (the same copy serves every later run):
```
ssh polymake 'mkdir -p /tmp/explorer-mem && chmod 755 /tmp/explorer-mem'
scp research/explorer_rss.py polymake:/tmp/explorer-mem/
```

**On the server, as `ubuntu`, paste this block** (before PR 2, then again after each PR deploys):
```
D=/tmp/explorer-mem; S=/srv/polymake/app/config/server; LOG=$D/results.log
mkdir -p $D/config
sudo sed '/^recording_store_path/d' $S/wallets.toml > $D/config/wallets.toml   # Phase A: no recording
sudo cat $S/paper.toml > $D/config/paper.toml
chmod -R a+rX $D
run() {  # run <MemoryMax> <script> [args]: as polymake, killed (never swapped) past MemoryMax
  local max=$1; shift
  sudo systemd-run --wait --pipe --collect --uid=polymake --gid=polymake \
    -p MemoryMax="$max" -p MemorySwapMax=0 -p OOMScoreAdjust=900 --working-directory=$D \
    ${ARENA:+--setenv=MALLOC_ARENA_MAX=$ARENA} \
    /srv/polymake/app/.venv/bin/python -I "$@" 2>&1 | tee -a $LOG
  echo "exit ${PIPESTATUS[0]}" | tee -a $LOG
}
echo "== $(cat /srv/polymake/state/deployed) $(date -u +%FT%TZ)" | tee -a $LOG
systemctl show polymake-explorer -p MemoryCurrent -p MemorySwapCurrent -p MemoryPeak | tee -a $LOG
sudo systemctl stop polymake-explorer
run 6500M $D/explorer_rss.py --wallets-config $D/config/wallets.toml \
  --paper-config $D/config/paper.toml --public --routes --refresh
sudo systemctl start polymake-explorer
grep -E '^(==|\{|exit|Memory)' $LOG
```
Send back the `grep` output. The log appends, with one `==` header (the deployed sha and the time) per run, so keep `/tmp/explorer-mem` between runs.
- **Phase B:** copy `wallets.toml` as it is (`sudo cat $S/wallets.toml > $D/config/wallets.toml`), so the recording is read too.
- **Arenas (H8, D1):** paste the block again with `ARENA=2 ` in front of its `run 6500M` command.

## 5. How the numbers set the order

- **PR 2 comes first either way.** H1 to H3 (pydantic rows, every position version, the events list) are most of K1. E1 after PR 2, against E1 before it, is what PR 2 saved.
- **E3:** if `refresh_peak_mb` after PR 2 is over 1.8 GB, the incremental refresh (option C2 in section 6) is needed before Phase B. Otherwise the debounced rebuild in PR 2 is enough.
- **E4** is the `_known` pin that F3 removes. After PR 2 it must be about 0.
- **E1 `load_s`:** if it is still over about 90 s on the server after PR 2, the remaining cost is parsing (section 9, R3).
- **Interning Decimals and datetimes (PR 2):** this is not measured on the server. The PR 2 implementer decides it by measuring the compact fold on a synthetic store, with tracemalloc in a test or a short script (for example the F1 growth fixture, scaled up). Intern them as well as strings only if that saves at least 10% of the fold's retained bytes. **Result (2026-12-29, a 20 s sample of the Mac's wallets store: 455,050 fills, 887,417 positions):** numbers save 38% (489 → 303 MB), so they are interned; times save 5%, so they are not.
- **PRs 3 and 4 wait for the read-model decision** (section 8 note). The window and set-restriction sizes (how many rows are older than 180 days, or belong to wallets outside the sets) and the paper share are measured then, if they are still needed.
- **Arenas:** if the `ARENA=2` run shows at least 10% less `rss_mb`, D1 keeps `MALLOC_ARENA_MAX=2`. It is cheap either way.

## 6. Options and estimated savings

These estimates come from per-row sizes: a pydantic row is about 1.2–1.5 KB unshared, and a slotted row with interned strings about 0.15–0.25 KB. The E rows (section 3) replace them.

| Id | Option | Fixes | Est. saving | Output change | PR |
|---|---|---|---|---|---|
| A | Stream the wallets replay into the fold (no events list) | H3 | load peak −0.5 to −1.5 GB | none | 2 |
| B | Compact slotted rows, interned strings, dedupe keys dropped after the fold | H1 | trades −70 to −85% (~1.5 → ~0.3 GB) | none | 2 |
| C | Latest position version only | H2 (growth) | positions −80 to −95% (~0.9 → ~0.1 GB) | none | 2 |
| C2 | Incremental wallets refresh (dedupe on the full key incl. `tx_hash`) | H4 | refresh peak ≈ steady + one day's events | none | only if E3 needs it |
| E | Debounced full rebuild: rebuild when `last_seq` moved, then stayed the same for one check; old state kept until the swap | H4 (frequency) | about 6 rebuilds a day → 1; peak = steady + load transient | data lags the job's end by ≤10 min | 2 |
| D | Skip `ClosesResolved` | H5 | small; less parsing | none | 2 |
| I | Compute once: `trade_span`, each wallet's sorted bets (bisect by window), recording `markets_by_token` | H7, meta, markets | CPU: meta ~2.3 s → ms, markets 36 s → <1 s (est.) | none | 2 |
| F | Trade window, 180 d by default, at **bet** granularity, with cards built from all wallets before the cut; sets older than the window dropped (newest per scorer kept) | growth, N2, N4, N5 | wallets part flat; today −(the share of rows ≥180 d old) | agreed (Q1) | 3 |
| G | Full detail only for wallets in stored sets from the window (public mode) | N1 | −(the non-set share) of in-window rows | public pages of wallets outside the sets (Q3) | 3, if ≥100 MB |
| H | Paper: no copy when idle; streamed load; feed trimmed to `BAND_LOOKBACK` | H6, N3 | −one `PaperBook.copy` a minute; load peak −(paper events list) | none | 4 |
| H2 | Signals rows window (orders still replayed, rows kept only for the window) | N3 (growth) | paper part flat | agreed (Q2) | 4 |
| J | Compact incremental recording fold, cards windowed by kickoff; catalog rebuilt per part | H7, H4 (recording) | recording part flat (Phase B) | none | 5 |
| K | `MALLOC_ARENA_MAX=2` | H8 | −10 to −30% RSS overhead (est.) | none | D |
| L | On-demand SQLite lookups per wallet (an explorer-owned side cache indexed by wallet) | – | the wallets part close to 0 | none | **not recommended** |

**L: not needed.** After B, C and F, all 1,140 wallets over 180 days should cost about 0.1–0.3 GB. A side cache would add a writer and an invalidation problem to a read-only, public process, and the stores must stay read-only. Revisit L only if the public site needs history older than the window, or wallets outside the sets. Any such cache would be a separate derived file written by the explorer, never a change to the stores.

## 7. Contracts

**No change to `events/` or `contracts/`.** The new types are internal to the explorer (`src/polymake/explorer/fold.py`). Other components never see them. The tester writes against these:

```python
@dataclass(frozen=True, slots=True)
class Fill:          # one deduped trade row, as the views read it
    token_id: str; condition_id: str; outcome_index: int; side: Side
    price: Decimal; size: Decimal; at: datetime; event_slug: str

@dataclass(frozen=True, slots=True)
class Holding:       # a wallet's latest stored version of one position
    token_id: str; condition_id: str; outcome_index: int; current_price: Decimal
    total_pnl: Decimal; run: PositionRun; slug: str; event_slug: str
    title: str | None; outcome: str | None

@dataclass(frozen=True)
class Ledger:
    trades: Mapping[str, tuple[Fill, ...]]           # wallet -> fills, deduped, in store order; an empty fetch still has an entry (positions too)
    positions: Mapping[str, Mapping[str, Holding]]   # wallet -> token -> latest version
    capped: frozenset[str]
    sets: tuple[SmartWalletSet, ...]                 # in store order
    # PR 3 adds: window_start: datetime | None, cards: wallet-derived market cards + verdicts

async def fold_wallets(events: AsyncIterable[EventBase]) -> Ledger: ...   # PR 3 adds window_start
def restrict(ledger: Ledger, detailed: Collection[str]) -> Ledger: ...   # PR 3, W2
```

`views.py` types its inputs with Protocols (`TradeRow`, `PositionRow`) holding those fields, so `WalletTrade`, `WalletPosition` and the compact rows all fit. PR 4 (paper) and PR 2/3 (wallets) touch different files, so they can run in parallel worktrees once PR 1 is merged. PR 5 needs PR 3.

## 8. PRs and steps

Every step's acceptance includes "the PR 1 golden test passes", unless it lists an agreed difference. "Golden" means this: for every request in the golden table, in public and non-public mode, `json.dumps(body, indent=1, ensure_ascii=False)`, with `replay_s` removed at any depth and the local paper store path shown as `$STORES`, equals the stored file's text (same key order, same float repr). Every other field, `loaded_at` included, is fixed by the test clock.

Expected memory after each PR (estimates; the section 4 runs before and after each deploy replace them):

| After | Steady RSS | Refresh peak | Load (server) | Growth per day |
|---|---|---|---|---|
| now | ~5.2 GB (3.2 + 2.0 swap) | ~2× the wallets part (would not fit) | 944 s | positions + trades + paper + sets |
| PR 2 | 1.2–1.6 GB | 1.8–2.4 GB | 90–180 s | trades, positions (latest only), paper, sets |
| PR 3 | 0.8–1.1 GB | 1.1–1.5 GB | 80–170 s | paper only |
| PR 4 | 0.7–1.0 GB | 1.0–1.4 GB | 80–170 s | flat in Phase A (recording grows in Phase B) |
| PR 5 | +≤0.1 GB (Phase B) | same | same | flat |
| D | −10 to −20% (arenas) | same | same | flat |

**Critical path:** PR 1 and PR 2 should be deployed before Phase B (after 2026-12-28). Until then the explorer cannot share the box with the paper run, the recorder and the wallets job.

**Note on PRs 3 and 4 (operator, 2026-12-25):** after PR 2 these will probably be replaced by an explorer-owned, on-disk SQLite read model (a revisit of option L in section 6). They stay below as written until that decision. PRs 1 and 2 don't depend on them.

### PR 1: explorer-golden (tests and a research tool; ~450 lines; no `src/` change)

**G1. Golden baseline.** Files: `tests/explorer/golden.py` (store builders), `tests/explorer/test_golden.py`, `tests/fixtures/explorer_golden/{local,public}/*.json`.

Fixture: fixed `NOW`. Every timestamp lies in `[NOW − 30 d, NOW]`, so no window cuts it. Live prices are off. The paper store and the band books come from the shared factories (`tests/explorer/paper_events.py`, `tests/conftest.py`), so editing those changes golden files. Markets: `CR` (recorded, won), `CP` (recorded, pending) and M1 to M7 (unrecorded).
- **Wallets store.** Trades carry a `title` and `outcome` unlike the positions' (the views ignore them).
  - Wallet A: rank 1 in the newest `sports_pnl@1` set, and in the paper set.
    - Three daily position fetches on one M1 token: `title` `None`, then set; `current_price` 0.55 → 0.60 → 1.
    - An exited bet on a resolved market (M4), bought on 2026-11-23 and sold the next day.
    - A trade fetched twice (deduped), and two rows that differ only in `tx_hash` (both kept).
  - Wallet B: rank 2, `capped`.
    - A partial bet (sold more than it bought) on M4's losing side: result lost, `pnl` `None`.
    - The losing side of A's M2, and a trades-only market (M3: no position, so no market slug and no result).
    - A bet on each recorded market.
  - Wallet C: only in an older `sports_pnl@1` set.
    - One of M5's two 1-votes (D casts the other), so the conflict needs both wallets.
    - M7, whose only vote is C's 0: a lost bet next to C's pending one.
  - Wallet D: in no set.
    - It holds the only titled position on M6, so it names that card. Two of its M6 fills share one `at` with different prices (stable sort).
    - A later-stored titled position on A's M1 token, with another title and outcome name: A's names still win (R1).
    - It has the only trade on outcome 1 of M1.
  - Wallet E: an empty trades fetch and a positions-only fetch (no bets, but a stored wallet).
  - One `ClosesResolved`.
  - Sets: `sports_pnl@1` older (C, A), `sports_pnl@1` newest (A, B), `sports_pnl@2` newest (B).
- **Recording store:** one `MarketDiscovered` that A bet on, with kickoff and a won lifecycle. A second, pending one (kickoff tomorrow) has one band snapshot of the token B holds, so the recorder prices that bet.
- **Paper store:** from `tests/explorer/paper_events.py` (FOLLOWINGS, entries, an exit, a settlement, orders from A, B and D, and one on a market the paper run does not follow).

Requests, each in both modes (public with short ids):
- `/api/health` and `/api/meta`.
- `/api/wallets`: default, `scope=all`, `set=<older>`, `rank_from=2&rank_to=2`, and a window that excludes everything.
- `/api/wallet` for A, B, C, D and E, plus A with `strategy=`, and A with `start=end=2026-11-23` (a bet whose SELL is after the end).
- `/api/markets`: default, `scope=all`, `league=`, `q=`, `recorded_only=1`.
- `/api/market`: the recorded cid, an unrecorded cid, and one with `strategy=`.
- `/api/strategies`, `/api/strategy/<f>`, `/api/strategy/<f>/wallets`.
- `/api/strategy/<f>/signals`: default, `orders=all`, `markets=all`, `wallet=`.
- `/api/paper` and `/api/paper/<f>`.
- Bad requests (unknown wallet, unknown set) as `{"status": 400, "error": ...}`.

Acceptance:
1. Every (mode, request) equals its golden file. The files are generated on unmodified `main` and reviewed in PR 1.
2. With `POLYMAKE_GOLDEN_UPDATE=1`, the test rewrites the files and skips. Later PRs change golden files only where section 8 lists an agreed difference. The PR description names each one.
3. The test is offline: there is no `LivePrices`, and every store is a temporary SQLite file.

**G2. Re-measurement tool.** Files: `research/explorer_rss.py`, `tests/research/test_explorer_rss.py`.

Usage: `explorer_rss.py --wallets-config W --paper-config P [--public] [--refresh] [--routes]`. It imports only `polymake.*` and the stdlib, so a copy runs anywhere with the app's venv (`python -I`). The tool builds `App` with live prices off and prints one JSON line per checkpoint:
- `loaded`: `load_s`, `rss_mb` after gc, `maxrss_mb` (the lifetime peak).
- With `--routes`: one line per golden request shape, with `status` and `ms`, about the first wallet, market, strategy and portfolio listed (the pages of wallets B to E are not repeated). An unexpected error is status 500 and the run goes on.
- With `--refresh`:
  - On Linux, the peak RSS is reset first (`5` to `/proc/self/clear_refs`).
  - The loaded wallets seq is marked stale, and the store check is called until the wallets data is rebuilt: the seq is back and the `explorer` is a new object. That takes at most 3 calls, so it works before and after PR 2's debounce.
  - Then one `refreshed` line: `refresh_s`, `checks`, `refresh_peak_mb` (`VmHWM`; `null` off Linux), `rss_mb`, `rss_unpinned_mb` (after one `/api/wallet` request, which releases the old state that public mode's `App._known` still holds) and `maxrss_mb`.

Acceptance: on the G1 stores, in-process in local mode and as a copy run with `python -I` in public mode, the tool exits 0, prints those keys, and every route's status equals its golden file's (200, or 400). It touches no network.

### PR 2: explorer-fold (no output change; ~600 lines)

**F1. Compact streaming fold.** Files: `src/polymake/explorer/fold.py` (new), `tests/explorer/test_fold.py`.

Behaviour: `fold_wallets` consumes the iterator once. It keeps only the latest version of a position, and dedupes trades on `trade_key` (with `tx_hash`), dropping the keys at the end. It interns strings (one object per equal `token_id`, `condition_id`, `event_slug`, `slug`, `title` and `outcome`). It ignores `ClosesResolved`, collects sets in order, and sets `capped` and `wallets` as `fold` does.

Acceptance:
1. On the G1 wallet events and on a duplicate table, for every wallet the result equals `wallets.history.fold` projected to `Fill` and `Holding` (`versions[-1]`), in the same order. The duplicate table: the same trade in 3 fetches gives 1 fill, and the same row with a different `tx_hash` gives 2 fills.
2. A one-shot generator works.
3. Two fills on one token share one `token_id` object (`is`).
4. Growth (H2): 50 wallets × 20 positions with 30 daily fetches, prices changing every day. The retained traced bytes after fetch 30 are at most 1.05 × those after fetch 1. The same input through `wallets.history.fold` grows at least 5×, which shows the test can see growth.

**F2. Views over compact rows.** Files: `src/polymake/explorer/views.py`, `tests/explorer/test_views.py`.

Behaviour:
- `Catalog`, `Explorer` and `verdicts` take the Protocol rows, with positions as wallet → token → latest row.
- `trade_span` is computed at build.
- `verdicts` and `MarketCard` hold tuples, not a set per market (~160,000 markets on the Mac's store: the catalog keeps 88 MB instead of 151 and peaks at 168 MB instead of 291, by tracemalloc).
- Each wallet's bets are built once, sorted by first buy, and a window is a bisect (`Explorer.bets`). `bets_of` builds them all and takes no window.

Acceptance:
1. Golden unchanged.
2. `Explorer.bets(w, s, e)`: an empty window; first buy exactly at `start` (in) and exactly at `end` (out); a wallet with only sells.
3. `trade_span` is `None` with no trades, otherwise (min, max).

**F3. App wiring and debounce.** Files: `src/polymake/explorer_cli.py`, `tests/explorer/test_cli.py`.

Behaviour:
- `_read_wallets` streams `replay(types=[WalletPositionsFetched, WalletTradesFetched, SmartWalletSet])` into `fold_wallets`, with no list and no closes. It reads 5 events a page, because one fetch can be 9 MB.
- `_Loaded` holds the `Ledger`, not a `History`.
- `refresh_stores` rebuilds the wallets data only when `last_seq` differs from the loaded seq **and** equals the seq the previous check saw.
- The recording's token → market map is computed once per recording read and kept in `_Seen`, not rebuilt per request.
- A client that disconnects before its reply is logged in one line, not a traceback.
- `App._known` (public mode's short-id lookup) must not hold the previous `_Loaded`. Keep the known wallets on the loaded state, or key them without a reference to it. Today a refresh leaves the old state reachable until a request resolves a wallet (E4).

Acceptance:
1. Golden unchanged.
2. Debounce table. The checks see these seqs after a load at `s0`, and the rebuild happens at:
   - `[s1, s1]`: the 2nd check;
   - `[s1, s2, s2]`: the 3rd;
   - `[s0, s0]`: never.

   `/api/health` `wallets_seq` shows the loaded seq. The existing `test_a_store_check_reloads_only_a_changed_wallets_store` is updated to this rule.
3. Refresh equals a fresh load: append a day of wallet events to the G1 store and run two store checks. Every route except `/api/health`, in both modes, then equals a fresh `App` over the same stores.
4. A failing check keeps the old state (the existing test stays).
5. Server, re-measured as in section 4: steady RSS ≤ 1.6 GB, `refresh_peak_mb` ≤ 2.4 GB, E4 about 0, load ≤ 180 s, every route < 5 s. These are provisional and get fixed from the "before" run before the tester starts.
6. In public mode, after a short-id request and then a refresh with no request between, the previous `_Loaded` is unreachable (a weakref to it is dead after `gc.collect()`).

### PR 3: explorer-window (agreed output change; ~650 lines; blocked on Q1, and Q3 for W2)

**W1. Window at bet granularity.** Files: `src/polymake/explorer/fold.py`, `src/polymake/explorer/views.py`, `tests/explorer/test_fold.py`.

Behaviour: `fold_wallets(events, window_start=…)`.
- **Trades:**
  - A trade before `window_start` is dropped as it streams in. If it is a BUY, its (wallet, token) is marked "started before".
  - At the end, every fill of a marked (wallet, token) is dropped.
  - In-window trades are deduped as in F1.
- **Card inputs:** these are built from every wallet's latest positions and from every trade's (condition → outcome tokens, first event slug), before anything is dropped.
  - The cards and verdicts are kept only for conditions with an in-window trade or with an in-window position (`last_event_at`).
  - `Catalog` combines these with the recorded cards.
- **Holdings:** kept only for (wallet, token) pairs that keep fills.
- **Sets:** a set whose `as_of` is before `window_start` is dropped, except the newest per scorer.

Acceptance (window `NOW − 180 d`):
1. Bet table. For each case, `bets_of(kept, s, e)` equals `bets_of(full, s, e)` for every `s ≥ window_start`:

   | Trades | Kept |
   |---|---|
   | BUY −200 d, BUY −10 d, SELL −5 d | nothing (the bet began before the window) |
   | BUY −179 d, SELL −1 d | both |
   | SELL −10 d only | nothing |
   | SELL −200 d, BUY −10 d | the BUY |

2. Card table, each the same as without a window:
   - an in-window market whose outcome-1 token appears only in a pre-window trade keeps both outcomes;
   - a title that comes from wallet D's position;
   - a verdict that needs a vote from a position whose `last_event_at` is before the window.
3. A market with no in-window trade and no in-window position has no card. A set from −200 d is gone unless it is its scorer's newest.
4. Growth: 60 simulated days, with a 10 d window. Each day, 20 wallets each buy 2 new tokens, positions update daily, and markets resolve after 2 days. Retained traced bytes at day 60 are at most 1.10 × those at day 12. With no window they are at least 3×.

**W2. Detail only for wallets in stored sets (public)**, only if the in-window rows of wallets outside the sets are ≥100 MB (measured when PR 3 is planned). Files: `src/polymake/explorer/fold.py`, `tests/explorer/test_fold.py`.

Behaviour: `restrict(ledger, detailed)` drops the fills and holdings of wallets not in `detailed`. It keeps `wallets`, `capped`, the cards and the sets.

Acceptance:
1. `restrict(L, L.wallets) == L`.
2. `restrict(L, {A})`: A is unchanged; B, C and D have no fills or holdings but stay in `wallets`.
3. The catalog is the same before and after.

**W3. App, API and page.** Files: `src/polymake/explorer_cli.py`, `src/polymake/explorer/static/index.html`, `tests/explorer/test_cli.py`.

Behaviour:
- `--trade-days N` (default 180, which matches the scorers' `LOOKBACK`; `0` means no window). `window_start` is midnight UTC of the load date minus N days.
- Public mode restricts to the wallets of every set kept in either store. Non-public mode keeps every wallet.
- `/api/meta` gains `"trades_window": {"days": 180, "from": "YYYY-MM-DD"}`, or `null` with no window.
- Public `/api/wallet` for a wallet outside those sets returns the Q3 response.
- Page:
  - Under the Wallets and Markets date range: "Trades from YYYY-MM-DD on (the last 180 days, as the scorers use). Older trades stay in the store but aren't loaded."
  - The date inputs get `min` set to that date.
  - A wallet page that isn't loaded shows Q3's note.

Acceptance:
1. On G1 with the default window: every golden file is unchanged except the agreed ones, and the PR lists each:
   - `/api/meta` gains `trades_window` (both modes);
   - public `/api/wallet` for D becomes the Q3 response, if W2 is in.
2. Window fixture (G1 plus trades, positions and a set from −200 d to −150 d). Every request with `start ≥ window_start` equals the same request with `--trade-days 0`. The agreed differences are:
   - windows that start before the window lose bets whose first buy is before it;
   - `/api/market` for a market with only old bets returns 400 "unknown market";
   - `trades_from` is no earlier than the window start;
   - non-public `set=<the −200 d set>` returns 400 "no stored … set".
3. Public: D's short id still resolves, with the same ambiguity behaviour. `/api/wallets`, `/api/markets` and `/api/strategy/<f>/wallets` are unchanged.
4. Server, re-measured: steady ≤ 1.5 GB, refresh maxrss ≤ 1.8 GB, load ≤ 120 s, every route < 5 s.

### PR 4: explorer-paper (~450 lines; P2 blocked on Q2)

**P1. Paper refresh and load.** Files: `src/polymake/explorer_cli.py`, `tests/explorer/test_cli.py`.

Behaviour:
- When no event arrived, `_read_paper` reuses the previous `PaperBook` (no `copy`) and recomputes the marks only.
- The load streams the stored paper events in batches of 1,000 into `PaperBook.extend` and `SignalReplay.apply`, in write order, with no full list.
- `feed` keeps only events after `now − BAND_LOOKBACK` (`book_at` reads only that span).

Acceptance:
1. Golden unchanged.
2. A refresh with no new events: `data.paper.book[0]` is the same object as before, and `version` is unchanged when the marks are.
3. A refresh with new events: every paper and Signals route equals a fresh load (extends `_assert_same_paper_views`).
4. The marks equal `polymake-paper status` (the existing test) with a trimmed feed that includes a break inside and one outside `BAND_LOOKBACK`.
5. Traced load peak on a 20k-order paper store ≤ 1.3 × steady.

**P2. Signals rows window**, if Q2 agrees. Files: `src/polymake/explorer/signals.py`, `src/polymake/explorer/static/index.html`, `tests/explorer/test_signals.py`.

Behaviour:
- `SignalLog(…, keep=timedelta | None)`. Every order is still replayed, so engine state, `held` and claims are unchanged.
- After each `apply`, rows whose `seen_at` is before the newest `seen_at − keep` are dropped from the front.
- Counts and the funnel cover the kept rows.
- The view adds `window_from`. The page says "Orders from the last N days."

Acceptance:
1. With orders at −40 d, −20 d and −1 d and `keep=30 d`, the rows are [−20 d, −1 d], and the funnel counts equal the rows.
2. Each kept row's dispositions equal `keep=None`, including a `held` that comes from a −40 d intent.
3. Growth: 90 days × 1,000 orders a day with `keep=30 d`. Retained bytes at day 90 are at most 1.10 × those at day 35.
4. Golden: only the Signals files change, by gaining `window_from` (G1 is within 30 d).

### PR 5: explorer-recording (Phase B; ~450 lines)

**R1. Compact recording fold.** Files: `src/polymake/explorer_cli.py`, `src/polymake/explorer/views.py`, `tests/explorer/test_cli.py`.

Behaviour:
- `_Seen.markets` (every event) is replaced by an incremental fold: a `MarketIndex`, the latest `MarketInfo` per condition, and the token → market map.
- A market whose kickoff is before the trade window and that no kept bet references is dropped.
- When the recording changes, only the recorded cards are rebuilt. The wallet-derived cards from the last wallets load are reused, with no pass over fills.

Acceptance:
1. Golden unchanged.
2. `test_a_store_check_reads_new_and_replaced_recordings_like_a_load` is extended to every route.
3. A recording-only change does not call the fold or the wallet-card builder (spy).
4. Recorder marks are unchanged.
5. Growth: 60 days × 50 markets a day, each with 4 lifecycle events, and a 10 d window. Retained bytes at day 60 are at most 1.10 × those at day 12.
6. Phase B server: the recording part is ≤ 100 MB (`explorer_rss.py` with the real wallets config).

### PR 6: deploy (~40 lines) and step D (operator)

**D1.** Files: `deploy/systemd/polymake-explorer.service`, `docs/runbook-server.md` (section 9, memory caps).

Behaviour: `MemoryHigh=2G` and `MemoryMax=2560M`. These are provisional: set them to the measured refresh peak plus about 15%, with `MemoryHigh` above that peak. Add `Environment=MALLOC_ARENA_MAX=2`. The runbook gets the measured numbers, and its "lift the cap with a drop-in" paragraph is replaced by the removal note.

Acceptance: `systemd-analyze verify` passes on the unit. The runbook states the new caps and the measured steady and peak.

**D2. Operator, on the server, after PRs 2 to 4 are deployed and PR 6 is merged.** Units are installed only from the root clone (runbook section 3):
```
sudo rm /etc/systemd/system/polymake-explorer.service.d/memory.conf
sudo rmdir /etc/systemd/system/polymake-explorer.service.d 2>/dev/null || true
sudo git -C /root/polymake-setup fetch /tmp/polymake.bundle main   # while private; `fetch origin` once public
sudo git -C /root/polymake-setup checkout --detach <reviewed sha>
sudo DOMAIN=polymake.<domain> bash /root/polymake-setup/deploy/setup.sh
sudo systemctl daemon-reload && sudo systemctl restart polymake-explorer
journalctl -u polymake-explorer -f        # "loaded ... in N s", then "explorer at http://127.0.0.1:8765"
systemctl show polymake-explorer -p MemoryHigh -p MemoryMax -p Environment -p MemoryCurrent -p MemorySwapCurrent -p MemoryPeak
```

Acceptance:
- An hour after load, MemoryCurrent ≤ 1.5 GB and MemorySwapCurrent is about 0.
- After the first daily wallets run in Phase B, MemoryPeak ≤ 1.8 GB.
- Through Caddy (`curl -w %{time_total}` on the golden routes via `https://polymake.<domain>`), every route answers in < 5 s, and the Markets tab is not empty.

## 9. Risks

- **R1. Byte-identity traps.**
  - Card names depend on dict insertion order (positions before trades; first titled wallet).
  - `bets_of` relies on a stable sort.
  - Float rounding happens in the views, not in the rows.

  The G1 fixture holds one case of each, and F1 is checked against `wallets.history.fold`.
- **R2. The window is fixed at load.** It moves only when the wallets data is rebuilt, once a day after the job. In Phase A the store is a static snapshot, so the window never moves; `trades_window.from` says so. Bet-granularity cutting needs every old BUY to be seen once per load, so a `replay(start=…)` prefilter by event `ts` is **not** safe. Loads keep reading the whole store.
- **R3. Load time may stay over 60 s.** Pydantic parsing of about 0.8 GB of JSON on a 2-vCPU box is unmeasured (E1 shows it). The remaining lever would be a raw read path in `store/`. That is a shared path, so it would restart every service on deploy. It is left out of scope until E1 after PR 2 shows it is needed.
- **R4. Debounce.** If the wallets job pauses for more than 10 min mid-run (rate-limit backoff), one extra mid-run rebuild happens. That is harmless, and the peak is still steady plus the transient.
- **R5. Measurement side effects.** Each section 4 run stops the public site for a load plus a refresh (about 30 min before PR 2). The stores are opened read-only (`mode=ro`), but the run is `polymake`, so it could write. `MemoryMax`, `MemorySwapMax=0` and `OOMScoreAdjust=900` protect the box.
- **R6. Phase B budget.** The total is paper ~0.6 + recorder ~0.2 + wallets job ≤2.5 high (~4 GB peak) + explorer ≤1.8 + OS ~0.5, which is about 5.6–7 GB of 8. The explorer's rebuild happens after the job ends (debounce), so the two peaks don't overlap. Without PR 2 the box does not fit Phase B.
- **R7. Residual growth outside the explorer.** Some state still grows slowly with stored history: the follow rule's `_bought` map and `SignalEngine._sets` (inside `SignalReplay`), plus `PaperBook._intents` and `_signals`. This is small next to the orders; the PR 4 growth test shows the size. The wallets job's own `fold` keeps every version (the same H2), which is out of scope.
- **R8. The re-measurement tool reaches into `App` once.** `explorer_rss.py` drives the public `App` API, except for `_mark_wallets_stale` (it sets `_data.seen.wallets_seq`). A PR that renames `_Loaded.seen` updates that one function.

No Polymarket API behaviour is involved, so there is no question for `polymarket-researcher`.

## 10. Open questions for the operator

1. **Q1, trade window (blocks PR 3):**
   - Load only bets whose first buy is in the last **180 days** (`--trade-days`, matching the scorers)? Older trades stay in the store.
   - Visible effects:
     - wallet pages, the Wallets and Markets tabs and market pages lose bets that began before the window;
     - `/api/market` for a market with only older bets says "unknown market";
     - `trades_from` and the date pickers start at the window;
     - in non-public mode, stored sets older than the window (other than each scorer's newest) are no longer selectable.
   - The page states it under the date range. Is 180 d right?
2. **Q2, Signals window (blocks PR 4, P2):**
   - The Signals tab lists the last **30 days** of orders, with counts and the funnel over those.
   - Every order is still replayed, so dispositions stay the same.
   - What N? The monthly growth this stops is sized when PR 4 is planned.
3. **Q3, wallets outside the sets in public mode (blocks W2; skipped if the measurement when PR 3 is planned shows <100 MB):** a wallet in no stored set from the window, opened by address or short id, would get one of two answers:
   - (a) 200 with its ranks and strategies, `"loaded": false`, no bets, and the note "Not in a recent smart set: the public explorer loads bets for set wallets only."
   - (b) 400 with that text.

   Non-public mode (the Mac) keeps every wallet fully detailed either way. Recommended: (a).

## 11. Out of scope

- The wallets job's memory (`wallets/history.fold` and `cut`), and the signal engine's and follow rule's internal state.
- Any change to the stores, the store format or `store/` read paths (R3), and any explorer-owned side cache (option L).
- Hosting changes beyond the explorer unit's caps and environment. The other units' caps are adjusted after Phase B, per the runbook.
- New UI features. The only page changes are the window notes.

## 12. Hard rules check

1. **Paper default:** nothing touches `POLYMAKE_LIVE`. The explorer places no orders.
2. **No secrets:** the configs read hold paths only. The commands never read `.env*`, `secrets/` or keys.
3. **Offline tests:** every test uses temporary SQLite stores built in code. Live prices are off. `explorer_rss.py` touches no network.
4. **Bus-only coupling:**
   - The new code lives in `explorer/` and `explorer_cli.py`. It reads stored events through `SqliteEventStore` and the shared `events/` types.
   - The explorer stops importing `wallets.history.fold`.
   - No `events/` or `contracts/` change.
5. **Execution only:** untouched.
6. **Pluggable smart money:** sets are still read from stored `wallet.smart_set` events, and nothing is rescored. The window is a display bound, not a scoring rule. Scorers and rules are unchanged.
