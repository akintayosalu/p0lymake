# Plan: strategies-first explorer (`explorer/`), then always-on hosting

Status: APPROVED 2026-12-24 with the recommended picks: X1 b, X2 b, X3 a, X4 a+d, X5 b, X6 a, X7 a (changed from b 2026-12-24), X8 a; X9 a added 2026-12-24 (section 7). Part B rows are decided later. Builds on `docs/plans/explorer.md`
and `docs/plans/phase4-paper.md`. Priority (operator, 2026-12-24): **Part A** is a local preview
on the Mac against the live stores while the paper run keeps going. **Part B** (AWS) comes later
and does not shape Part A, except that the UI stays read-only and can run behind a proxy.

## 1. What it does (plain language)
The explorer opens on **Strategies**: one row per paper following, with a plain-English name
and description instead of ids. Click one to open its page, which has three tabs:
- **Paper portfolio**: cumulative realized P&L over time, open positions and closed trades.
- **Smart wallets**: the wallets this strategy follows.
- **Signals**: every smart-wallet order it saw, and what happened to it.

From there you can go to a wallet, then a market. Breadcrumbs show the path:
`Strategies › Copy ≥$25 buys · all profitable wallets › 0x6ac5…4b6e › Spurs vs. Lakers`.
Wallets and Markets stay as secondary tabs for browsing.

Example (illustrative numbers): the home row for `follow1-pnl1-all` reads "**Copy every
pre-kickoff buy ≥ $25 · all profitable sports wallets (ranked by ROI)** · 212 wallets · equity
$9,874 · realized −$96 · unrealized −$30 · open 14/25 · closed 31 · won 45%". Its Signals tab
shows that the paper run did not copy `0x6ac5…` buying the Lakers at 0.93 at 23:02Z. The reason is
`rule: price_band`, because 0.93 is above the 0.90 ceiling.

**Facts checked in code (two corrections to the brief):**
- `follow@1`/`@2` (`signals/rules/follow.py`) copy a BUY on a moneyline when three things hold:
  we *saw* it (`seen_at`, not the wallet's fill time) ≥ 10 min before kickoff, the wallet's VWAP
  is 0.10–0.90, and its notional (size × VWAP) is ≥ $25 (@1) or ≥ $1,000 (@2). It skips
  two-sided buys (the same wallet earlier bought another outcome of that market) and repeats (we
  already proposed this wallet and market). Checks run in this order, and the first failure is the
  skip reason: `side, market_type, no_kickoff, too_late, price_band, small, two_sided, repeat`.
- `sports_pnl@1` and `@2` (`wallets/scorers/sports_pnl.py`) **select the same wallets**: at least
  30 markets in 180 days across our 8 leagues, ROI ≥ 5%, trimmed profit ≥ $1,000, and not a
  market maker. **@1 ranks by ROI** (net return per dollar), not by profit. **@2 ranks by profit
  minus the single best market**, not "the biggest wins". `docs/results.md` (Method) says "@1
  (profit over 180 days)", which is also wrong; fix that line when the report is finished.

## 2. What the paper store records, and what it does not
`polymake-paper run` stores each dispatch's input and all its outputs (`paper_run.py`
`dispatch_loop`):
- **Stored:** `wallet.trade_seen` (every polled order, deduplicated by id), `wallet.smart_set`,
  market discovery and lifecycle events, `signal.smart_flow` (with `following`),
  `strategy.order_intent`, `risk.decision` (verdict and reasons), `execution.order_filled` and
  `execution.order_rejected` (`no_book`, `no_liquidity`), and `position.settled`. For traded
  tokens it also stores band books, feed statuses and trades.
- **Not stored:** rule skips. `SignalEngine` only counts its dispositions in memory
  (`not_in_set`, `rank_filtered`, `unknown_market`, `rule:<reason>`). Strategy skips are also
  not stored (`StrategyEngine.counts`: `held`, ...). Ticks are not stored.
- **They can be derived exactly.** Every input `SignalEngine` accepts is stored, in write
  order: smart sets, market events and orders. Replaying them through a fresh engine reproduces
  each disposition. `PaperEngine.restore` already relies on this. A signal that has no child
  intent was skipped by the strategy. With `fixed@2` that is almost always `held`: the following
  already claims that token.

**Why marks are slow.** `_read_paper` and `status` read `[now − 2 h, now)` of band events for
each open token and its sibling. That is millions of `book_event` rows on the USB drive, and it
takes about 3.5 min. `book_at` starts a fresh book at **every snapshot**, so the mark only needs
the events from the newest snapshot in that window onward. That gives the same answer for far
fewer rows (option X4 a).

## 3. Contracts
Under the recommended picks there are **no new events**. One store read is added
(`contracts/store.py`, step M1):
```
def read_book_from_snapshot(self, token_id: str, *, at: datetime,
                            lookback: timedelta = BAND_LOOKBACK) -> AsyncIterator[BandEvent]
    """Band events in [s, at), where s is the ts of the newest snapshot in [at - lookback, at);
    nothing if that window holds no snapshot."""
```
If the operator picks X3 b, `events/signal.py` gains `signal.disposition` (order id, following,
disposition, signal id or none), and it is merged first.

## 4. Steps (Part A)
Each step touches one component. Tests are behaviour-level, use parametrised tables and stay
offline. Fixtures extend `tests/explorer/paper_events.py`.

**N1 `signals/rules`: describe a rule.** `describe(ref) -> Description(short, text)` in the
registry. Each version's text is built from its pinned constants (`_MIN_NOTIONAL`, `_CUTOFF`,
the price band), so it cannot drift from the code.
- `follow@1` → short "Copy pre-kickoff buys ≥ $25"; the text mentions 10 min, 10–90¢,
  "two-sided" and "repeat". `follow@2` → "≥ $1,000".
- Unknown ref → `UnknownRuleError`.

**N2 `wallets/scorers`: describe a scorer.** Same shape, built from `LOOKBACK`, `MIN_MARKETS`,
`MIN_ROI`, `MIN_ROBUST_PNL` and `LEAGUES`.
- `sports_pnl@1` → "profitable sports wallets, ranked by ROI".
- `sports_pnl@2` → "…, ranked by profit minus their best market".
- Also cover `pre_kickoff@1`. Unknown ref raises.

**E1 `explorer`: strategy views (pure).** New `explorer/strategies.py`, plus a small addition to
`explorer/paper.py`:
- `PaperBook.realized_series(name)`: one point per close (exit fill or settlement) with
  `(at, cumulative realized)`, in close order.
- `strategy_rows(book, marks, sets, descriptions)`: one row per following. Each row has the
  title (rule short · set short · "top N" or "all"), the text, set size (the newest stored
  `wallet.smart_set` for its key, cut at `max_rank`), equity, realized, unrealized, open/max,
  closed count, and win rate (won ÷ (won + lost); "-" with no closed trades).

Tests:
- Two closes, +10 then −4 → series `[10, 6]`. The last point equals the summary's `realized`.
- Set of 30 wallets with `max_rank = 20` → 20. No stored set → 0, with a note "no set yet".
- 2 won, 1 lost, 1 at zero → win rate 2/3.
- The title for `follow1-pnl2-top20` contains "≥ $25", "profit minus" and "top 20".

**E2 `explorer`: routes and page (local preview).**
- Changes: `explorer_cli.py` and `static/index.html`. Add `wallet.smart_set` to `_PAPER_TYPES`.
- Routes: `/api/strategies` and `/api/strategy/<name>` (rows plus `series`, `positions`,
  `trades`).
- Page:
  - Strategies becomes the default tab, with breadcrumbs. Hash routes are `#s=<name>` and
    `#s=<name>/<tab>`.
  - The strategy page's Paper portfolio tab shows an inline-SVG cumulative realized chart (no
    external assets), open positions (bid with age, unrealized, if sold now) and closed trades
    with their result.
  - The Smart wallets and Signals tabs say "coming next". The Wallets, Markets and Paper tabs are
    unchanged.

Tests:
- `/api/strategies` on the fixture store → three rows, in config order. The numbers equal
  `/api/paper` for the same portfolio.
- Unknown name → 400.
- A missing paper store → `available: false` with the reason. The Wallets tab still loads.

**M1 `store`: read from the newest snapshot.** Implement the section 3 method in the SQLite and
memory stores. In SQLite, walk `book_event` backwards on its primary key, filtered to
`is_snapshot = 1`, then read forward with the existing keyset pages.

Tests (parametrised over both stores):
- For generated streams (snapshots, deltas, `local_seq` gaps, other runs) and feed breaks,
  `book_at(read_book_from_snapshot(t, at), at, feeds)` equals `book_at(read_book(t, at − 2 h,
  at), at, feeds)`.
- No snapshot in the window → empty. Unknown token → empty.

**M2 `explorer`: fast and fresh.**
- `_read_paper` reads marks with M1. The results equal `stored_marks` (same `now`, ages and
  notes). `polymake-paper status` is not changed.
- A background refresher swaps in a new state under the lock, so requests never wait for it:
  - every 60 s (`--refresh-seconds`), it reads paper events with `replay(after_seq=last)`,
    folds them into the existing `PaperBook`, and recomputes marks;
  - every 10 min, it reloads the wallets and recording stores only if their `last_seq` changed.
- `/api/health` gives the newest event time of each store and the time of the last refresh.
- The page shows a stale banner when the paper store's newest event is > 30 min old, the
  recorder's > 30 min, or the newest smart set's `as_of` is > 36 h old.

Tests:
- An incremental fold of events 1..k then k+1..n gives the same summaries as a fold of 1..n.
- A refresh that raises keeps the previous state and logs it. Health then shows the last good
  refresh time.
- Banner thresholds, parametrised: 29 min → none; 31 min → stale.
- Timing check (manual, not pytest): the operator runs the explorer on the live store and
  reports the load time. The target is under 15 s for marks.

As built (2026-12-24):
- The recording's `last_seq` changes every few seconds (trades). So every 10 min the explorer
  reads only the market events stored after the last one it read. It rebuilds the catalog only
  when there are new market events or the wallets store changed.
- A token with no snapshot in the 2 h window has no book. For its age and notes, the newest
  15-min chunk of its events is read, so the marks still equal `stored_marks`.
- A store's "newest event" is the `recorded_at` of its highest-seq event, if that event's `ts`
  is within 6 h (7 days for the wallets store). If not, health shows "none found". For the
  paper store the banner uses the newer of that and the open positions' newest book event,
  because in quiet hours the paper run writes only books.
- A refresh first re-reads the last event it folded. If the store holds another event at that
  seq (the store was replaced), the store is read whole again. The recording works the same.
- The page re-renders only when the paper data changed: new events, bids, fresh books or notes.
  Sorting and scroll are kept. With `--refresh-seconds 0` it shows "refresh off" instead of
  the stale banner.

**G1 `signals`: disposition observer.** `SignalEngine(..., observer=None)`. When it is set, the
engine calls it once per (order, following) with `Disposition(following, order_id, disposition,
signal_id | None)`. Behaviour and `counts` are unchanged.

Tests:
- One order, three followings (not in set, rank-filtered, signalled) → three calls, matching
  `counts`.
- No observer → identical outputs.

**G2 `explorer`: signals view (pure).** New `explorer/signals.py`. It joins dispositions with
the stored chain: signal → intent (`causation_id`) → `risk.decision` (`intent_id`) → fill or
rejection. Each row has the order (wallet, rank, market · outcome, side, VWAP, notional, fill
time, seen time, lag) and an outcome, one of:
- `rule:<reason>` / `rank_filtered` / `unknown_market`
- `held` (the following claimed the token) or `strategy skip`
- `blocked:<reasons>` or `resized:<reasons> → filled`
- `rejected:no_book|no_liquidity`
- `filled` (with the trade's result once closed)

It lists orders from wallets in the following's active set (X6), with a toggle for all.

Tests (table of single orders):
- SELL → `rule:side`.
- Seen 5 min before kickoff → `rule:too_late`.
- VWAP 0.93 → `rule:price_band`.
- $20 under @1 → `rule:small`.
- Second buy of the same market → `rule:repeat`.
- Opposite outcome → `rule:two_sided`.
- Blocked `per_market` → `blocked:per_market`.
- `no_book` rejection → `rejected:no_book`.
- Fill then settle at 1 → `filled · won`.
- Derived signal ids equal the stored `signal.smart_flow` ids. A mismatch is counted and shown,
  never hidden.

**G3 `explorer`: Signals tab.**
- At load, replay the stored inputs through a `SignalEngine` built from the paper config's
  followings, with the observer. Refreshes feed only the new events to the same engine.
- Route: `/api/strategy/<name>/signals?outcome=&wallet=&from=&to=&limit=` (default 500, newest
  first, with counts by outcome). The tab shows the counts as a funnel plus the table.

Tests:
- Funnel counts equal the sum of row outcomes.
- Filtering by outcome `rule:small` returns only those rows.
- `limit` caps the rows but not the counts.

**W1 `explorer`: wallets and markets in strategy context (pure).** In `views.py` and
`strategies.py`:
- **Smart wallets rows** for a strategy: rank, score with its unit (ROI % for @1, $ for @2),
  markets, P&L on resolved bets in the window (the existing tally), last order seen (newest
  `wallet.trade_seen`), orders seen, signals, copied (filled entries), and the copied trades'
  realized P&L.
- **Wallet page extras:** the strategies that include the wallet, with its rank (newest stored
  set, within `max_rank`), and a `copied_by` marker on each bet the paper run filled, with the
  strategy and result.
- **Market page extras:** each strategy's paper positions and trades on the market, both
  outcomes, so holding both sides shows. The price is the mark of an open token, otherwise the
  result or kickoff close.

Tests:
- A wallet at rank 25 is in `follow1-pnl1-all` (all) but not in `follow1-pnl2-top20`.
- A bet whose token was filled for `f1` shows `copied_by=[f1, won]`. A bet that was only
  signalled and then rejected shows no marker.
- A market held on both outcomes by one strategy lists two positions.

**L1 `explorer`: live prices for markets we hold no book for (X9 a).** New
`explorer/prices.py`, a background price cache fed by public Polymarket endpoints
(`docs/polymarket/market-prices.md`). Price source, in order:
1. The paper store's own books (`stored_marks`, M1), for tokens the paper run holds. Paper
   positions always use this, so the UI matches what the paper run trades on.
2. The recorder's stored books, when fresh (same freshness rule as marks).
3. Otherwise, the API cache:
   - Gamma `/markets?condition_ids=` in batches of 100, every 5 min, for every market the UI lists:
     `outcomePrices`, `bestBid`/`bestAsk` (they refer to `clobTokenIds[0]`), `closed`,
     `resolutionStatus`.
   - CLOB batch midpoints (or `/price`; `side=BUY` is the best bid) every 30 s for rows on screen.
   - A CLOB 404 falls back to Gamma.

Each price carries its source and age. The page shows the state, never a frozen quote:
- **Live:** the bid or midpoint.
- **Game over, awaiting resolution:** the price, tagged.
- **Resolved** (`closed` and `resolutionStatus = "resolved"`): `Won · $1.00` or `Lost · $0.00`.
  Never show Gamma's frozen `bestBid`/`bestAsk`, and never use `active`.
- **Void** (0.5/0.5): `Void · $0.50`.

The HTTP client is injected. Requests are read-only GETs and POSTs to public price endpoints
only, with a generic User-Agent, within the rate limits in `cloud-access.md`.

Tests:
- Use recorded JSON fixtures and never touch the network.
- Source order: a paper book wins over the recorder, and the recorder over the API.
- Gamma's token-0 mapping.
- A CLOB 404 falls back to Gamma.
- The resolved, void and awaiting states, parametrised.
- A failed fetch keeps the last good value and marks it stale.
- Batches are split at 100 (Gamma) and 500 (CLOB).

**W2 `explorer`: wallet and market pages.**
- Routes: `/api/strategy/<name>/wallets`. `/api/wallet` and `/api/market` gain the extras.
- Page: the Smart wallets tab, plus breadcrumbs through wallet and market, carrying the
  strategy context (`#s=f1/w=0x…/m=0x…`). The Paper Trading tab stays (X7 a).

Tests:
- A route test per new field on the fixture stores.
- An unknown wallet within a strategy → 400.

**P1 `explorer`: public-safe mode (needed before any public link).** `--public` makes these
changes:
- Every wallet address in JSON is shortened to `0x6ac5…4b6e`, and that short form is accepted
  back. If it is ambiguous → 400.
- POST `/api/reload` returns 404. Store paths and the kill-file path are left out.
- `as_of` is fixed to today and `scope=all` is off, which bounds CPU use and the set cache.

It always binds 127.0.0.1 (a proxy fronts it later). Nothing writes to any store, in any mode.

Tests:
- With `--public`, no response from any GET route on the fixture contains `0x[0-9a-f]{40}`.
- A short id resolves to its wallet.
- Reload → 404.
- `as_of=2026-12-01` is ignored.

As built (2026-12-24):
- Every response (values, keys and 400 messages) passes through one scrub: any `0x` + exactly
  40 hex becomes `0x6ac5…4b6e`; condition ids (64 hex) stay. A `wallet` param may be short (`…`,
  `...` or still percent-encoded) or full; it is resolved against the wallets store's wallets and
  every stored set (wallets store and paper store). Two matches → 400; none → left as is
  (`/api/wallet` then says unknown, Signals shows no rows).
- The Polymarket profile link is omitted on the wallet page (it needs the full address).
- Since 7b there is no `as_of` param: the stored set is fixed to the current one (`set`
  dropped; `/api/meta` lists only the current set per scorer and `public: true`). `scope` and
  Signals `orders` are dropped. `limit`, `rank_from` and `rank_to` are capped at 500, parsed as
  the route parses them (`+9`, ` 9`, `9_000` are capped too). A `start`..`end` window over 90
  days → 400. Every list in a response is cut at 2,000 items; a dict names its cut lists in
  `truncated` (the top-level `/api/wallets` and `/api/markets` lists are cut silently). Signals
  `from`/`to` are not bounded (they only filter rows already held; `limit` caps the rows).
- Live prices stay on, on a budget: at most 200 new markets and 400 new tokens fetched a minute
  (token buckets), at most 50 new markets per page view, at most 2,000 markets and 2,000 tokens
  watched (least recently shown dropped), and a request never waits for a fetch. Over budget, a
  price shows as cached or unknown. A rejected CLOB batch is marked stale instead of being read
  token by token.
- Requests: at most 8 API requests at once (503 "busy" beyond), a 15 s socket timeout. Every
  response carries a CSP (the page's inline script by its sha256, computed at startup from the
  page served; `connect-src 'self'`; `frame-ancestors 'none'`), `X-Content-Type-Options:
  nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and `Server: explorer`.
  JSON 200s are `Cache-Control: public, max-age=30`; errors and local mode stay `no-store`.
- **Open (operator decision):** short ids do not really anonymise. Rows still carry the
  condition id, token id, exact time and size of each order, and the leaderboard is public, so a
  wallet can be found on-chain from one bet. Left as is for now.
- No local paths: Paper's `store` is null, and the paper/replay "missing" reasons are replaced
  by "no paper data in this snapshot" / "no signal replay in this snapshot" (they can name files
  or quote exceptions); configured store, kill-file and config paths are replaced if they appear
  anywhere else. POST and GET `/api/reload` → 404.
- The page hides Reload, the "Include" (scope) control and Signals' "Orders" select, drops the
  "Reload data" hints, and shows one line: "A read-only research snapshot: wallet addresses are
  shortened." A startup log line states public mode. The host stays 127.0.0.1.

## 5. PRs (one area each, ~400–700 lines incl. tests)
| PR | Steps | Size | Can start | Parallel with |
|---|---|---|---|---|
| **1 Strategies preview** | N1, N2, E1, E2 | ~600 | now | M1, G1 |
| 2 Fast and fresh reads | M1, M2 | ~450 | M1 now; M2 after PR 1 | M1 runs alongside PR 1 |
| 3 Signals tab | G1, G2, G3 | ~550 | G1, G2 now; G3 after PR 2 | G1 and G2 alongside PRs 1–2 |
| 4 Wallets and markets in context | W1, W2 | ~650 | W1 after PR 1 | W1 alongside PR 3 |
| 4b Live prices | L1 | ~450 | now (pure module) | alongside PRs 1–3; wired in with W2 |
| 5 Public-safe mode | P1 | ~300 | after PR 4 | – |

- PR 1 is the fastest usable preview. It keeps today's mark path, so the first load still takes
  minutes until PR 2.
- M2, G3, W2 and P1 all edit `explorer_cli.py` and `index.html`, so they merge one after
  another. The pure modules (M1, G1, G2, W1) can be built in parallel worktrees.
- Each PR is sent for review as soon as it is ready.

**Can start now without touching the running paper process:** all of Part A. The explorer opens
every store read-only and without the lock (existing behaviour). Preview from a **separate
worktree with its own `.venv`**, not the main checkout. `polymake` is installed editable, so
running `git pull` or `uv sync` under the live `polymake-paper run` could change modules it
imports later.

## 6. Fixtures needed
- Extend `tests/explorer/paper_events.py` with three followings, `wallet.smart_set` events
  (one with more than 20 wallets), `wallet.trade_seen` orders covering every skip reason,
  blocked and resized risk decisions, `no_book` and `no_liquidity` rejections, and a market held
  on both outcomes.
- Band streams for M1: generated in the test (snapshots, deltas, gaps, runs, feed breaks). No
  recorded file is needed.
- No network or API fixtures: nothing new calls Polymarket.

## 7. Operator decisions, Part A (picked 2026-12-24: X1 b, X2 b, X3 a, X4 a+d, X5 b, X6 a, X7 a (was b), X8 a)
| # | Decision | Options | Recommendation |
|---|---|---|---|
| X1 | Where strategy names and descriptions live | **a** free text per following in `paper.toml`; **b** generated by each rule and scorer module from its pinned constants (registry `describe(ref)`), with the title built from them plus `max_rank`; **c** a tracked mapping file `config/strategies.toml` keyed by ref | **b**: the text is versioned with the definition and can't drift (hard rule 6). A config `title` override can be added later if wanted |
| X2 | Backtest headline on Strategies | **a** omit; **b** one footer line linking `docs/results.md` finding 1; **c** per-following text in a tracked notes file; **d** run the backtest at load | **b**: only `follow1-pnl1-all` has published numbers (hold −7.8%, sell before kickoff −8.6% at 170 s, US fees); d is far too slow |
| X3 | "Why didn't it copy that?" (rule skips are not stored) | **a** derive at read time: replay the stored inputs through `SignalEngine` with an observer (exact, covers 12-23 onward); **b** store `signal.disposition` events going forward (a paper-run change, only after 12-28; earlier history lacks them); **c** a now, b later | **a** |
| X4 | Fast marks for the UI | **a** read from the newest snapshot (M1; same marks as `status`); **b** the newest `book_event.best_bid` (approximate: ignores gap rules, snapshots carry none); **c** the paper run writes a periodic mark event (after 12-28); **d** compute in the background and serve the last result | **a + d** |
| X5 | Freshness | **a** manual Reload only (today); **b** background refresh: paper every 60 s incremental, wallets and recording when changed (checked every 10 min) | **b** (needed for public mode, where reload is off) |
| X6 | Orders listed in Signals | **a** wallets in the following's active set (incl. rank-filtered); **b** every polled order (most are `not_in_set` for some following) | **a**, with an "all" toggle |
| X7 | Old Paper tab | **a** keep; **b** redirect to Strategies once PR 4 lands | **a**: kept and renamed "Paper Trading" (operator, 2026-12-24; was b) |
| X8 | Wallet ids in public mode | **a** short form everywhere, mapped back on the server; **b** full addresses (public on-chain anyway) | **a** (as in `docs/results.md`) |
| X9 | Prices for markets with no stored book (added 2026-12-24) | **a** paper positions keep the paper run's saved books; recorder books where fresh; public APIs only for the rest; **b** live API prices for everything, paper positions included | **a** (picked by the operator 2026-12-24) |

## 7b. Wallets tab revisions (operator, 2026-12-24)
Approved 2026-12-24; built before W1/W2 on the existing Wallets and Markets tabs.
1. **Stored sets, not rescoring.** Each scorer's current set is its newest stored
   `wallet.smart_set` in the wallets store (by `as_of`, the later written on a tie); a dropdown
   lists its previous stored sets, newest first, by `as_of` (UTC). The "as of" date picker and
   in-memory rescoring are gone (rescoring today's pool at past dates gave survivorship bias).
   Wallets, Markets and the wallet page's ranks all use the selection; a scorer with no stored
   set shows an empty table with a note. Rank range and "all wallets" stay.
2. **Results for all markets.** The recording's winner first. Otherwise one verdict per
   market from every wallet's latest stored position rows: `current_price` exactly 1 votes won,
   exactly 0 votes lost, from any run. A CLOSED row can hold a frozen pre-result price, so any
   conflict (two tokens at 1, a token at both 1 and 0) or any 0.5 leaves the market pending;
   "half" comes only from the recording (voids from positions are not verified). Bets and the
   Markets tab use the same verdict. Real store, 2026-12-24: of 684,760 latest CLOSED rows,
   1,328 are not at 0 or 1 and 534 are at 0.5; no market had conflicting votes. A Gamma fallback
   through `explorer/prices.py` comes when the live-price cache is wired (W2); no network calls
   until then.
3. **Whole bets.** A bet is in the date range when its first buy is; every fill from that buy
   on counts, also after the range (sales before it do not). Tokens with no buy in the range
   are not bets in it. A bet that sold more than it bought (older shares) shows "partial
   history" and no P&L of ours. The Markets tab uses the same bets and results.
4. **Polymarket P&L.** Each bet shows the latest stored position's `total_pnl`, summed per
   wallet row and in the wallet summary, beside our P&L. No stored position: blank.
5. **Capped badge.** Wallets whose fetch hit the page cap show "capped" (row and page), with
   a tooltip that their trade history may be incomplete.
6. **Wallet page.** A Polymarket profile link beside the id (new tab, `noopener noreferrer`),
   and "In wallet sets: sports_pnl@1 #12 · sports_pnl@2 —" from the selected stored sets.

Added the same day (operator naming pick c, part a): markets outside the recording are named
from their slugs ("NBA · LAL vs BOS · 20 Dec · Spread home 3.5"), with side names only for the
slug shapes whose outcome order the recorded fixtures confirm, else "outcome N"; the raw slug
shows on hover. The Markets tab gets a one-line description.

## 8. Risks and open questions
- **Snapshot frequency** decides how much M1 saves. A busy token with no snapshot for 2 h still
  needs its whole window read. Whether `book` is re-sent mid-stream is open in
  `docs/polymarket/clob-market-websocket.md`. Measure it on our own store instead of guessing
  (read-only, safe while `run` writes):
  ```
  sqlite3 -readonly /Volumes/poly/polymake-paper/paper.sqlite "SELECT token_no, count(*), sum(is_snapshot) FROM book_event WHERE ts_us > (strftime('%s','now') - 7200) * 1000000 GROUP BY token_no ORDER BY 2 DESC LIMIT 20"
  ```
  If snapshots are rare, add option X4 c after 12-28.
- **Replay cost** for G3: one pass over all stored orders at load (tens of thousands per day,
  pure Python, no book reads). It is expected to take seconds; measure it in PR 3.
- **Gaps:** orders placed while `run` was down for more than 15 min were never stored, so the
  Signals tab cannot explain them. The tab shows the store's downtime gaps (no stored order for
  over 15 min).
- **Explorer memory:** it loads the whole wallets store (about 40 s). The RSS is unmeasured
  (this matters for Part B sizing).

## 9. Part B: always-on hosting (decide later; separate PR 6 after 2026-12-28)
Operator direction: one cloud box on AWS, as simple as possible.
- **Setup:** one instance runs the recorder, `polymake-paper run` and the explorer
  (`--public`, on 127.0.0.1) as systemd services. A systemd timer runs the daily wallets
  `fetch` and then `score` (this replaces the cron line that stops after 12-28). The SQLite
  stores sit on the instance's own disk. Caddy reverse-proxies HTTPS to the explorer.
- **Why not more AWS services:** long-lived WebSockets plus SQLite files want one box. No
  ECS, Lambda, RDS or S3 pipelines.
- **Polymarket access from AWS:** reachability and permission from AWS regions are being
  researched separately in `docs/polymarket/cloud-access.md`; that file is not written yet.
  Region choice waits on it.
- **Secrets and rule 1:** no secrets are needed (public APIs; the SSH key stays with the
  operator). The units never set `POLYMAKE_LIVE`, and a test checks that no file under
  `deploy/` mentions it.

**Sizing** (measured where noted; prices are from memory, so verify them):
- Recorder: about 1 GB/day of books at P30D (peak 3.2), plus trades kept forever → **30–45 GB**.
  The runbook's older 7–12 GB figure came from a quieter run.
- Paper store: about 1 GB/day of books and **no retention today**. With P7D (B7) it is about
  7–10 GB; without retention it grows by about 30 GB a month.
- Wallets store: about 450 MB after the first fetch. **Its current size is unknown**; run
  `du -sh ~/polymake-data`.
- OS, repo and venv: about 6 GB.
- Total: about 50–65 GB, plus headroom.
- RAM is **unverified**: an estimate of 0.3–0.5 GB recorder, 0.3–1 GB paper, 1–3 GB explorer,
  plus a daily `score` peak. Measure now with `ps -o rss=,%cpu= -p <pid>` for each process.

| # | Decision (later) | Options | Leaning |
|---|---|---|---|
| B1 | Host | **a** Lightsail (fixed monthly price; disk, static IP, firewall and snapshots bundled); **b** EC2 + gp3 EBS + Elastic IP (~t4g.medium $24 + 100 GB $8 + IPv4 ~$4 ≈ $36/mo) | a: simplest |
| B2 | Size | **a** Lightsail 4 GB / 80 GB (~$20) plus a 64 GB disk (~$6); **b** Lightsail 8 GB / 160 GB (~$40), one disk | b, unless the measured RSS is under ~2.5 GB; both are burstable, so check sustained CPU |
| B3 | Region | per `docs/polymarket/cloud-access.md` | – |
| B4 | HTTPS | **a** Caddy with automatic TLS on an own domain (~$10–15/yr; Lightsail DNS is free); **b** an `sslip.io` name (free, ugly on a resume); **c** a Lightsail load balancer (~$18/mo) | a |
| B5 | Public surface | **a** the live explorer in `--public` mode behind Caddy; **b** a static JSON snapshot served by Caddy | a (P1 makes it read-only and address-safe); b only if abuse appears |
| B6 | Migration after 12-28 | **a** stop on the Mac and `rsync` each store (`.sqlite` with `-wal` and `-shm`) from `/Volumes/poly` and `~/polymake-data`, then start on the box: paper restores, the recorder rehydrates; **b** fresh stores on the box, with the Mac stores kept as an archive | a (report cuts by date) |
| B7 | Paper book retention | **a** none; **b** P7D; **c** P30D | b (restore and marks need only recent books) |
| B8 | Backups | **a** Lightsail automatic daily snapshots (keep 7; SQLite WAL is crash-safe); **b** none | a |

**PR 6 (~400) steps:**
- R1 `paper_run`: hourly retention of band events with `book_retention`, reusing
  `delete_book_before` and refusing durations under 1 day. Test: events older than the cutoff
  are gone, newer ones and non-band events are kept, and restore is unchanged.
  As built (2026-12-24, its own PR, to merge before the deploy PR): `book_retention` is unset by
  default. It runs at startup and then every hour (`RETENTION_EVERY`); a failed pass is logged
  and retried at the next one. Runbook: `docs/runbook-paper.md`, "Book retention".
- D1 `deploy/`: units with `Restart=on-failure`, `RestartPreventExitStatus=2` (config error or
  refused start) and `TimeoutStopSec=180` (graceful drain), a timer with `Persistent=true`, a
  Caddyfile, and `setup.sh` (user, folders, uv).
- `docs/runbook-server.md`, which also caps journald (`SystemMaxUse`) for log rotation.

**What the operator does (runbook outline for B1 a):**
1. Create the instance and attach a static IP. The firewall allows 80/443, and SSH only from
   your IP. Turn on automatic snapshots.
2. Point the domain's A record at the instance.
3. Run `setup.sh`, then clone and `uv sync --frozen`. Copy the local configs and set the paths
   to `/srv/polymake/...`.
4. After 12-28: Ctrl-C the paper run and stop the recorder on the Mac, `rsync` the stores, then
   `systemctl enable --now` the recorder, paper and explorer services and the wallets timer.
5. Deploy: `git pull && uv sync --frozen && systemctl restart polymake-explorer`. Restart the
   recorder or paper only when their code changed: an outage over 15 min misses orders.
6. Check: `systemctl status`, `journalctl -u ...`, `/api/health`, and the stale banner.

**Operator picks (2026-12-24):** B1 a (Lightsail), B2 b (8 GB / 160 GB), B3 us-east-1 (the
probe passed, `docs/polymarket/cloud-access.md` section 0), B4 a (Caddy, `polymake.<domain>`),
B5 a, B6 a, B7 b, B8 a. Deploys are pull-based (picked after review, replacing an SSH push from
GitHub Actions): the box polls `main` and deploys a commit once its CI passed. The explorer
restarts on every deploy, and the recorder and the paper run only when their code changed.

As built (2026-12-24; runbook `docs/runbook-server.md`):
- R1 is its own PR (`paper-retention`, #145) and merges first; this branch is stacked on it.
  `config/server/paper.toml` sets `book_retention = "P7D"`, which the paper config refuses
  without R1.
- Pull deploy: `polymake-deploy.timer` runs `deploy/deploy.sh --run` as `deploy` every 2 min.
  - It fetches `origin/main` over public HTTPS (no key or token; it works once the repo is
    public).
  - For a new sha, it asks the public check-runs API, without a token, only while the sha is
    new. It deploys only when there is at least one run and every run is completed `success`
    (`deploy/ci_status.py`; a cancelled run counts as pending).
  - `.github/workflows/ci.yml` (new) runs the checks on pushes to `main` and on pull requests,
    with `uv sync --locked` on Python 3.12 (the server's).
  - State lives in `/srv/polymake/state`:
    - `deployed`: the sha the services run.
    - `status`: the last result and its time.
    - `skip`: a sha not tried again until removed by hand or replaced by a newer push, so a
      bad commit can't restart the paper run every 2 min. Reasons: CI failed, precheck failed,
      uv sync failed 3 ticks in a row (`sync-attempts`), rolled back as unhealthy, or cut off
      while its services restarted.
    - `trying`: the sha whose services are being restarted.
    - `deploy.log`.
  - A HEAD that differs from `deployed` is put back on `deployed` before any fetch (a failed
    fetch never leaves an unvetted tree). If it equals `trying`, it is skipped.
  - No deploy starts while the wallets job runs: each of its steps holds the deploy lock
    shared (`flock -s`); the deploy takes it exclusively without waiting.
  - A failed uv sync or precheck goes back to `deployed` and restarts nothing. A failed health
    check after the restart rolls back and restarts again.
- Restart policy: `deploy/restart_policy.py` (stdlib only), using `git diff --no-renames`. It
  restarts a service when any module its entry point imports changed (it parses `src/`, imports
  inside functions included), or a non-Python file beside one, its server config, or a shared
  path (events/, contracts/, store/, `pyproject.toml`, `uv.lock`). The recorder and the paper
  run restart only if they were running before the deploy. A rollback restarts them even if
  they failed in between.
- Root installs nothing the deploy user can write.
  - `setup.sh` runs only from exactly `/root/polymake-setup`, a root-owned clone at a reviewed
    commit.
  - It installs units by an explicit name list, from regular root-owned files (no symlinks).
  - It shows the `git diff` of `deploy/` since the last installed commit and asks before
    installing; without a terminal it needs `ASSUME_YES=1`.
  - It creates folders under `/srv/polymake` only if missing, and refuses a symlink there.
  - A deploy reports a change to units, the Caddyfile or sudoers, but never applies it.
- The deploy user cannot log in. Sudo allows it exactly `systemctl restart` of the three
  services. No inbound port beyond 22 (the operator's IP only), 80 and 443, all IPv4.
- SSH: setup turns password and keyboard-interactive logins off (already off on a stock
  Lightsail image) and checks the result with `sshd -T`.
- Setup enables only Caddy. The explorer is enabled in Phase A once the stores are copied. The
  deploy timer is enabled once the repo is public. The recorder, the paper run and the wallets
  timer are enabled in Phase B: enabled earlier, a reboot would start a second paper run beside
  the Mac's.
- Caddy:
  - Built as an unprivileged user with xcaddy; xcaddy, Caddy and `caddy-ratelimit` (by commit,
    no tags) are pinned.
  - Admin API off: a config change needs a restart.
  - 120 API and 60 other requests per IP a minute.
  - GET only, bodies of at most 1 KB, HTTP/1.1 and 2 only (no UDP).
- uv is installed from its release tarball and checked against a sha256 pinned in `setup.sh`
  for x86_64 (Lightsail), overridable with `UV_SHA256`. The release's own `.sha256` is checked
  too; on other architectures it is the only check.
- `OOMScoreAdjust`: paper and recorder −500, explorer 300, wallets job 500 (plus `MemoryHigh`).

## 10. Not built
The `status` command is not changed. Also not built: writes from the UI, controls (kill switch,
reload in public mode), new strategies, per-following backtest runs, the Polymarket US venue,
and splitting the explorer into processes.

## 11. Hard-rule check
1. **Paper default:** nothing reads or sets `POLYMAKE_LIVE`, and the deploy files are tested
   for it.
2. **No secrets:** public APIs only.
3. **Offline tests:** fixtures and generated streams only.
4. **Bus-only coupling:** the explorer stays a top-level read-only tool over shared event types.
   It replays `SignalEngine` through its public constructor, as `paper.py` does, and no
   component imports another's internals.
5. **Order placement:** no order path is touched.
6. **Pluggable smart-money logic:** descriptions sit beside each versioned definition and are
   looked up by ref. Nothing is hard-coded in the pipeline.
