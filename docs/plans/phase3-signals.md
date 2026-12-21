# Plan: Phase 3 signals and backtest (`signals/`, `backtest/`, plus a thin Phase 4 slice)

Status: **Approved 2026-12-20** (operator picks PD1 to PD13, section 7). Scope approved by the operator on 2026-12-19: signal engine and backtest, with a minimal pluggable fixed-size strategy, the simulated venue and a results report. Nothing here blocks on research. The picks changed two things in the draft: G2 now builds two rule versions (PD5), and the live poller L1/L2 is in scope now (PD9 a).
Author: planner. Drafted against `main` at `0c7856d`.
Refs:
- `CLAUDE.md` hard rules 1 to 6; `docs/architecture.md` components 4, 5, 7, 10, and D1 to D4
- `docs/plans/phase2-wallets.md` (cited as **P2-Sn**; CF-W1 to CF-W3)
- `docs/polymarket/phase3-signals-backtest.md` (cited as **R3**, with the prices-history retention addendum)
- `docs/polymarket/data-api-wallets.md` (cited as **DA**)

## What it does (plain language)

Phase 3 asks one question: **if we copy smart sports wallets, does it still pay after the delay between their trade and the moment we see it?**

- `polymake-backtest --config config/backtest.toml` is a command you run whenever you want. It reads the wallets store and the recording store, both read-only, and writes nothing to either.
- For each smart wallet's trade it pretends we saw the trade `delay` seconds later (0, 60, 170 and 300 s). The measured delay is about 158 s at the median (R3).
- It runs two versions of one signal rule side by side: `follow@1` (orders of $25 or more) and `follow@2` (orders of $1,000 or more). Each copies a smart wallet's pre-kickoff moneyline BUY when it is big enough and inside a price band, unless the wallet has already bought the other side of that market.
- A fixed-size strategy, `fixed@1`, buys $100 at the recorded best ask at that moment and sells into the recorded bids 2 minutes before kickoff. The same entry is also scored as if held to the result.
- A simulated venue in `execution/` does the fills. The only prices it sees are our recorded books from before that moment.
- It prints one table by rule, delay, sport and wallet subset. The table gives counts, the return gross and net of each fee model, and a 95% interval. A thin sample shows as thin. A funnel line shows where every smart trade went, so lost data is visible.
- The same rule code runs live. A small poller (`polymake-signals shadow`) sees smart trades about 170 s after they happen and feeds them to the engine in shadow mode, with no orders. It records the real delay (PD9 a: built now).

Not included: a risk gate, watchers, real sizing, a paper-trading service, the Polymarket US venue, a UI, and any extra price downloads (trade tape or prices-history; PD1).

---

## 1. Goal and size

Build component 4, **Signal Engine** (`signals/`): it joins wallet-attributed trades with the active `SmartWalletSet`, runs `SignalRule` plugins and emits `SmartFlowSignal`. Build component 10, **Backtest** (`backtest/`): a deterministic replay driver and the report. Add a thin slice of component 5 (`strategy/`, fixed size only) and component 7 (`execution/`: a small OMS and `execution/venues/simulated.py`). A top-level composition root, `src/polymake/backtest_cli.py`, wires them as `polymake-backtest`. It follows the `wallets_cli.py` pattern: only the root imports `store/` and other components' modules.

`wallets/` gets two small changes. `closes.py` reuses the shared book fold. A new scorer version, `sports_pnl@2`, scores the same wallets by robust profit (N1: rank by robust profit, not ROI). The kickoff logic in `wallets/closes.py` and the no-lookahead cut in `wallets/history.py` are reused, not rebuilt.

### 1.1 Module estimate (not a gate)

| Module | ~Lines | Why it must exist |
|---|---|---|
| `events/signal.py`, `events/order.py` (+ registry) | 220 | The bus types between engine, strategy and OMS (rule 4). |
| `events/market.py` `MarketIndex`, `events/book.py` `book_at` / `complement` | 120 | Market context and book state **as known at time t**, shared like `BandBook`. Moved from `wallets/closes.py`, not rebuilt. |
| `contracts/plugins.py`, `venue.py`, `handler.py` | 120 | The final `SignalRule`, a `Strategy` plugin, `Quote`/`QuoteSource`, `EventHandler`. |
| `wallets/` (closes delegates; `sports_pnl@2`) | 35 | Robust-profit ranking as a scorer version (rule 6). |
| `signals/engine.py`, `signals/rules/` (`follow@1`, `follow@2`) | 270 | Component 4. |
| `strategy/engine.py`, `strategy/fixed.py` | 165 | Entry and exit intents (the Phase 4 slice). |
| `execution/oms.py`, `execution/venues/simulated.py` | 210 | The only fill code (rule 5). |
| `backtest/replay.py`, `backtest/report.py`, `backtest/config.py` | 400 | Replay driver, ledger, fees, confidence intervals, funnel. |
| `backtest_cli.py` | 230 | Composition root: read-only stores, in-memory sets, the recorded `QuoteSource`. |
| `wallets/poll.py`, `signals_cli.py` (L1, L2) | 270 | The live shadow poller (PD9 a). |
| **Total** | **~2,040** | |

---

## 2. Contracts (merge first; gate for every later step)

All models are frozen with `extra="forbid"`. Prices and sizes are `Decimal`, and datetimes are UTC-aware. Module docstrings hold the purpose, the invariants and one plan link. Decision ids stay in this file.

### 2.1 `events/signal.py` (C1)

```python
class WalletTradeSeenPayload(BaseModel):        # one ORDER of a wallet, as we saw it
    wallet: WalletAddress
    fills: tuple[WalletTrade, ...]              # non-empty; same tx_hash, token_id, side
                                                # (and same `at` when tx_hash == "")
    seen_at: UtcDatetime                        # >= max(f.at)
    # properties: token_id, condition_id, side, at (= max f.at), size (sum), vwap

class WalletTradeSeen(EventBase):               # "wallet.trade_seen", v1; ts == seen_at
    payload: WalletTradeSeenPayload             # source WALLETS (live poller) or BACKTEST

def group_fills(trades: Iterable[WalletTrade]) -> list[tuple[WalletTrade, ...]]: ...
    # group key (tx_hash, token_id, side), plus `at` when tx_hash == ""; sorted by `at`

class SetRef(BaseModel):
    definition_id: str; version: str; as_of: UtcDatetime

class SmartFlowSignalPayload(BaseModel):
    rule_id: str; rule_version: str             # (events/ cannot import contracts' PluginRef)
    wallet_set: SetRef
    wallet: WalletAddress; wallet_score: ExactDecimal; wallet_rank: int   # rank >= 1
    token_id: str; condition_id: str; side: Side
    strength: ExactDecimal; reason: str
    trade_at: UtcDatetime; trade_vwap: Price; trade_size: PositiveSize
    seen_at: UtcDatetime

class SmartFlowSignal(EventBase):               # "signal.smart_flow", v1; ts == seen_at
    payload: SmartFlowSignalPayload
```

### 2.2 `events/order.py` (C1)

```python
class ExitPlan(BaseModel):
    exit_at: UtcDatetime | None                 # None = hold to resolution

class OrderIntentPayload(BaseModel):
    purpose: Literal["entry", "exit"]
    strategy_id: str; strategy_version: str
    token_id: str; condition_id: str; side: Side
    size: PositiveSize                          # shares; 2 dp on entry; exit = filled size
    limit_price: Price
    exit_plan: ExitPlan | None                  # required iff purpose == "entry"
    closes: UUID | None                         # entry intent's event_id; required iff "exit"

class OrderIntent(EventBase): ...               # "strategy.order_intent", v1; causation = signal

class FillLevel(BaseModel): price: Price; size: PositiveSize

class OrderFilledPayload(BaseModel):
    intent_id: UUID; venue: str; token_id: str; side: Side
    requested_size: PositiveSize
    levels: tuple[FillLevel, ...]               # non-empty; sum(size) <= requested_size
    quote_source: Literal["own_book", "sibling_book"]
    # properties: filled_size, avg_price

class OrderFilled(EventBase): ...               # "execution.order_filled", v1

class OrderRejectedPayload(BaseModel):
    intent_id: UUID; venue: str; token_id: str
    reason: Literal["no_book", "no_liquidity", "retention"]

class OrderRejected(EventBase): ...             # "execution.order_rejected", v1
```

All five are registered in `events/registry.py` and exported from `polymake.events`.

### 2.3 Shared folds (C2), pure, in `events/`

- `events/market.py`: `MarketContext(condition_id, token_ids, kickoff_at | None, sport, league, market_type)` and `MarketIndex` with `apply(event)`, `context(cid) -> MarketContext | None`, `token(token_id) -> MarketContext | None` and `outcome(cid) -> Literal["won:<token>", "half"] | None` from `RESOLVED` lifecycle events. The kickoff rules are those of `kickoffs_from` (L3, unknown removes it). It is **incremental**: a query answers with what has been applied so far, so time order gives no-lookahead.
- `events/book.py`: `book_at(band_events, *, at, feed_events) -> BandBook | None` is the CF21 fold now inside `wallets/closes.band_mid` (2 h lookback, events with `ts < at`, a reset on a `local_seq` break, a new run or a breaking feed status). `complement(book) -> (bids, asks)` gives the other outcome's book of a binary market: price `1 − p`, sides swapped.

### 2.4 `contracts/` (C3)

```python
# plugins.py: final; "provisional" header removed
PluginRef.kind: Literal["wallet_scorer", "signal_rule", "strategy"]

@dataclass(frozen=True)
class SmartTrade:                                # what a rule sees
    order: WalletTradeSeenPayload; set_ref: SetRef
    score: Decimal; rank: int; market: MarketContext   # market as known at seen_at

@dataclass(frozen=True)
class RuleSkip: reason: str

class SignalRule(Protocol):
    definition_id / version
    def evaluate(self, trade: SmartTrade) -> SignalProposal | RuleSkip: ...  # stateful; seen_at order
    def reset(self) -> None: ...

@dataclass(frozen=True)
class EntryOrder: size: Decimal; limit_price: Decimal; exit_plan: ExitPlan

class Strategy(Protocol):
    definition_id / version
    def entry(self, signal: SmartFlowSignalPayload, market: MarketContext) -> EntryOrder | RuleSkip: ...

# venue.py: still provisional for Phases 4/5; additions only
Fill = FillLevel                                 # alias of events.order.FillLevel
OrderAck.fills: tuple[Fill, ...] = ();  OrderAck.reason: str | None = None   # rejection reason
OrderAck.quote_source: Literal["own_book", "sibling_book"] | None = None      # for OrderFilled

@dataclass(frozen=True)
class Quote: bids: tuple[PriceLevel, ...]; asks: tuple[PriceLevel, ...]   # best last
             source: Literal["own_book", "sibling_book"]
@dataclass(frozen=True)
class NoQuote: reason: Literal["no_book", "retention"]
class QuoteSource(Protocol):
    async def quote(self, token_id: str, at: datetime) -> Quote | NoQuote: ...

# handler.py: new
class EventHandler(Protocol):
    @property
    def accepts(self) -> tuple[type[EventBase], ...]: ...
    async def handle(self, event: EventBase) -> Sequence[EventBase]: ...  # outputs ts >= event.ts
```

`SignalProposal` is unchanged. The old `evaluate(TradeObserved, wallet_scores, now)` is removed, because WS trades carry no wallet (DA). CF-W3 is superseded by `SmartTrade.score` and `rank`. CF-W2 (the fuzzy WS join) is superseded by the per-user poll (R3 implication 6).

---

## 3. Steps

Conventions are as in Phase 2: `tests/` mirrors `src/`, with `FixedClock` and `T0 = 2026-12-19T12:00:00Z`; `K` is a kickoff. "Done" means `uv run ruff check . && uv run pyright && uv run pytest` is green. Band, feed and market test events are copies of the goldens in `tests/fixtures/events/golden/` with fields overridden. Use parametrised tables and a few tests per behaviour.

**Order and parallelism (operator-reviewable batches).**
- **Batch 1 (the gate):** C1 and C2 in parallel, then C3.
- **Batch 2, after the gate merges:** parallel worktrees W1 · G1 · G2 · T1 · E1 · B1 · B2 · L1. All of them depend on contracts only.
- **Batch 3:** B3 and L2 in parallel (both need G1 and G2 merged), then the first real runs (by the operator).

### C1. events: signal and order events
Files: `events/signal.py`, `events/order.py`, `events/registry.py`, `events/__init__.py`, `tests/events/test_signal_order_events.py`, five goldens.
Acceptance:
1. Each new golden parses to its class, and `dump_event` reproduces it byte for byte.
2. `WalletTradeSeenPayload` raises for no fills, for fills that differ in token, side or `tx_hash`, and for `seen_at < max(at)`. Fills `100 @ 0.40` and `300 @ 0.44` give `size == 400` and `vwap == Decimal("0.43")`.
3. `group_fills` on rows A and B (same tx, token and side) and C (another tx) gives `[(A, B), (C,)]`. Two rows with `tx_hash == ""` group only when token, side and `at` all match.
4. An entry intent without `exit_plan`, or an exit intent without `closes` (or with an `exit_plan`), raises. A float price raises.
5. `OrderFilledPayload` raises if the level sizes sum above `requested_size`. Levels `0.49×100, 0.50×150` give `avg_price == Decimal("0.496")`.

### C2. events: `MarketIndex`, `book_at`, `complement` (pure)
Files: `events/market.py`, `events/book.py`, `tests/events/test_market_index.py`, `tests/events/test_book_at.py`.
Acceptance:
1. `discovered(kickoff T)` gives `T`. After `lifecycle_changed(T → T2)` is applied it gives `T2`, and a query before that event was applied still gave `T`. A later "start unknown" event gives `kickoff_at is None`.
2. `RESOLVED` with `NORMAL` and a winner gives `outcome == "won:<token>"`. `FIFTY_FIFTY` gives `"half"`. `UNKNOWN`, or no resolution, gives `None`.
3. `book_at`: a snapshot at `t−12m` (bid 0.47, ask 0.49) and a delta at `t−1m` (ask 0.50) give a best ask of 0.50. A delta at exactly `t` is ignored.
4. `book_at` gives `None` after a breaking feed status, or after a `local_seq` gap, that falls between the snapshot and `t`, and also when there is no snapshot within 2 h.
5. `complement` of bids `[0.47×100]` and asks `[0.49×50]` gives bids `[0.51×50]` and asks `[0.53×100]`.

### C3. contracts: final `SignalRule`, `Strategy`, `QuoteSource`, `EventHandler`
Files: `contracts/plugins.py`, `contracts/venue.py`, `contracts/handler.py`, `tests/contracts/test_plugin_shapes.py` (rewrite the rule tests).
Acceptance:
1. Under strict pyright, a toy rule (BUY gives a proposal, SELL gives `RuleSkip("side")`) is a `SignalRule`, and a toy strategy is a `Strategy`. Both return what is expected.
2. `PluginRef(kind="strategy", …)` builds; `kind="other"` raises.
3. The `WalletScorer` tests pass unchanged.

**MERGE GATE: C1 to C3 are merged before any later step starts.**

### W1. wallets: closes reuse `book_at`; `sports_pnl@2`
Files: `wallets/closes.py`, `wallets/scorers/sports_pnl.py` (or `sports_pnl_v2.py`), `wallets/scorers/__init__.py`, `tests/wallets/test_sports_pnl.py`.
Behaviour: `band_mid` becomes the mid of `book_at(...)`. `sports_pnl@2` makes the same selection as @1 (same constants), with `score = robust` PnL (total minus the best market), quantised to `0.01`.
Acceptance:
1. `tests/wallets/test_closes.py` passes **unchanged**.
2. Parametrised over P2-S8 cases 1 to 8: `sports_pnl@2` selects exactly the wallets @1 selects. The case 1 wallet gets `score == Decimal("2900.00")`.
3. Of two selected wallets, the one with the higher robust PnL comes first, even when its ROI is lower. `resolve(sports_pnl@2)` returns the scorer.

### G1. signals: engine
Files: `signals/engine.py`, `signals/rules/__init__.py` (registry, `resolve`, `UnknownRuleError`), `tests/signals/test_engine.py`.
Behaviour:
- `SignalEngine(followings)`. A `Following` is a rule ref, a set key `(definition_id, version)` and `max_rank: int | None` (from config, PD4).
- `accepts`: `SmartWalletSet`, `MarketDiscovered`, `MarketLifecycleChanged`, `WalletTradeSeen`.
- For each order and each following:
  1. **Active set:** the latest set with `as_of ≤ order.at − SET_LAG` (300 s). The same rule applies live and in the backtest.
  2. Wallet not in the set: `not_in_set`. Rank above `max_rank`: `rank_filtered`. No market context: `unknown_market`.
  3. Otherwise `rule.evaluate(SmartTrade(...))` is called with the `MarketIndex` context as applied so far. A `RuleSkip` counts as `rule:<reason>`. A proposal emits a `SmartFlowSignal` with `ts = seen_at` and `causation_id` = the order's event id.
- `counts[following]` is a `Counter`.

Acceptance (toy rule from C3):
1. Set S1 (`as_of = T0−1d`, wallet W at rank 1) and an order by W at `T0`, seen at `T0+170s`, give one signal. It carries S1's `SetRef`, rank 1, the rule id and version, and `ts == seen_at`.
2. Adding set S2 without W: with `as_of = T0−299s` S1 is still used and a signal is emitted. With `as_of = T0−300s` S2 is used and the order counts as `not_in_set`.
3. `max_rank=1` with W at rank 2 counts `rank_filtered` and emits no signal.
4. A lifecycle event that moves the kickoff, applied after the order, does not change the `MarketContext` the rule saw.
5. Five mixed orders and two followings: each following's counts sum to 5. Signals and counts are independent per following.
6. An unknown rule ref raises at construction.

### G2. signals: `follow@1` and `follow@2` rules
Files: `signals/rules/follow.py`, register it, `tests/signals/test_follow.py`.
Behaviour (parameters pinned in code per version, PD5). The two versions differ only in the minimum order notional: **$25 for `follow@1`, $1,000 for `follow@2`**. Use one class parametrised by version, not two copies.
- Proposes a BUY of the order's token when all of these hold:
  - `side == BUY` and `market_type == "moneyline"`
  - the kickoff is known and `seen_at ≤ K − 10 min`
  - `size × vwap ≥` the version's minimum (25 or 1,000 USDC)
  - `0.10 ≤ vwap ≤ 0.90`
- It skips:
  - `two_sided` if this wallet's earlier seen BUYs include another token of the same `condition_id`
  - `repeat` after it has already proposed for this (wallet, `condition_id`)
- `strength = size × vwap`, `reason = "follow"`. State is kept only from trades passed to `evaluate`, so it never holds a trade before it was seen.

Acceptance:
1. A qualifying order gives a proposal for its token with `strength == size × vwap`.
2. Parametrised skips:

   | Input | Skip reason |
   |---|---|
   | SELL | `side` |
   | `seen_at = K − 9m` | `too_late` |
   | no kickoff | `no_kickoff` |
   | notional 24.99 (@1) or 999.99 (@2) | `small` |
   | vwap 0.09 or 0.91 | `price_band` |
   | `market_type="spread"` | `market_type` |
3. W buys token A of a market, then token B: B is skipped as `two_sided`. Another wallet buying B is not affected.
4. W's second qualifying buy in the same market is skipped as `repeat`. After `reset()` it is proposed again.
5. `resolve(follow@1)` and `resolve(follow@2)` return rules with minimums 25 and 1,000. An order of $500 passes @1 and is skipped by @2 as `small`.

### T1. strategy: `fixed@1` and the strategy engine
Files: `strategy/fixed.py`, `strategy/engine.py`, `strategy/__init__.py` (registry), `tests/strategy/test_fixed.py`.
Behaviour:
- `fixed@1` (PD6): `limit = min(vwap + 0.03, 0.99)`, `size = floor_2dp(100 / limit)`, `exit_at = K − 2 min`. `vwap + 0.03` is rounded half-up to the 0.01 tick before the 0.99 cap.
- `StrategyEngine(ref)` accepts signals, market events, `OrderFilled` and `OrderRejected`.
  - One open or pending position per token: a further signal counts as `held`.
  - On an entry fill it emits the exit intent: SELL `filled_size`, `limit 0`, `ts = max(exit_at, fill ts)`, `closes` = the entry intent's id.
  - An entry rejection frees the token.

Acceptance:
1. A signal with vwap 0.40 gives a BUY intent with limit 0.43, size 232.55 and `exit_at = K−2m`, with `causation_id` = the signal's id. A signal with vwap 0.97 gives limit 0.99.
2. A second signal on the same token while it is open gives no intent and counts `held`. After the entry was rejected, a new signal gives an intent.
3. An entry fill of 200 at `K−30m` gives a SELL 200 intent with `ts = K−2m`. A fill after `K−2m` gives `ts` = the fill ts.
4. A signal whose market has no kickoff gives no intent and counts `no_kickoff`.

### E1. execution: simulated venue, recorded quotes, OMS
Files: `execution/venues/simulated.py`, `execution/oms.py`, `tests/execution/test_simulated.py`.
Behaviour:
- `quote_from(own_band, sibling_band, *, at, feed_events, recorder_alive_at) -> Quote | NoQuote` is pure. It uses `book_at` of the own token, else the `complement` of the sibling's book. It returns `NoQuote("no_book")` if there is no book or `recorder_alive_at` is missing or before `at − 5 min` (the `LIVENESS_WINDOW` rule of P2 C6).
- `SimulatedVenue(quotes, clock)`: `name "simulated"`, `mode PAPER`.
  - BUY walks the asks best first while `price ≤ limit`, up to `size`; SELL walks the bids while `price ≥ limit`.
  - Partial fills are allowed. With a `NoQuote` the ack is rejected with its reason (`no_book` or `retention`); with nothing within the limit, `no_liquidity`. Nothing rests. A fill ack carries `quote_source`.
- `Oms(venue)` accepts `OrderIntent` and calls `place_order`. It emits `OrderFilled` (its `quote_source` from the ack) or `OrderRejected` (its reason from the ack) with the intent's `ts` and `causation_id`. **It raises at construction if `venue.mode` is not `PAPER`** (rule 1 in this phase).

Acceptance:
1. Asks `0.49×100, 0.50×300`, BUY 250 with limit 0.50: fills `0.49×100, 0.50×150`. With limit 0.49: a partial fill of 100. With limit 0.48: `no_liquidity`. No quote: `no_book`.
2. SELL 150 into bids `0.47×100, 0.46×100` with limit 0: fills `0.47×100, 0.46×50`.
3. `quote_from` with no own band and a sibling at bid 0.51 / ask 0.53 gives best ask 0.49 and `source="sibling_book"`. With `recorder_alive_at = at − 6m` it gives `NoQuote("no_book")`.
4. The `Oms` with a fake LIVE-mode venue raises. With the simulated venue, `OrderFilled` has `causation_id` = the intent id and `requested_size` = the intent's size.

### B1. backtest: replay driver (pure apart from the handlers)
Files: `backtest/replay.py`, `tests/backtest/test_replay.py`.
Behaviour:
- `orders_seen(trades_by_wallet, *, delay, start, end) -> list[WalletTradeSeen]` groups fills with `group_fills` and sets `seen_at = at + delay`. It keeps orders with `start ≤ seen_at < end`, with source `BACKTEST`.
- `async run(inputs, handlers, *, clock: SimClock) -> list[EventBase]` keeps a heap ordered by `(ts, insertion order)`.
  - Before each dispatch it sets `clock` to the event's `ts`. Every handler whose `accepts` matches gets the event, and outputs go back on the heap.
  - An output with `ts` earlier than the current event raises `TimeTravelError`. This is the lookahead guard.

Acceptance:
1. With delay 170, a two-fill order at `T0` gives one event with `seen_at = T0+170s`. The window is inclusive at `start` and exclusive at `end`.
2. Events are dispatched in `ts` order whatever the input order. Equal `ts` keep input order.
3. A handler output at `+1h` is delivered after an input at `+30m`, which is how scheduled exits work.
4. An output at `ts − 1s` raises `TimeTravelError`. Inside a handler, `clock.now()` equals the event's `ts`.

### B2. backtest: ledger, fees and report (pure)
Files: `backtest/report.py`, `tests/backtest/test_report.py`.
Behaviour:
- `ledger(events, markets)` gives one row per entry fill: following, delay, sport, wallet, rank, entry levels, kickoff-exit levels or a flag, and the resolution outcome.
- Fee models (PD8): `gross`, `intl` (θ 0.05, rounded to 5 dp), `us` (θ 0.0695) and `us_rebate` (θ 0.02085). The US models round to the cent, half-even. Fees are per order, summed over its levels as `θ × size × p × (1−p)`, and both kickoff legs pay them. Resolution pays no fee.
- Return per $ = (proceeds − fees − cost) / (cost + entry fee).
- Kickoff exit: an unfilled remainder is valued at `max(best bid − 0.05, 0)` and flagged `exit_partial`. An exit with no book is left out of the kickoff stats and counted as `exit_no_book`.
- Resolution exit: a win pays 1, a loss 0 and `half` 0.5. With no outcome the row is left out and counted as `unresolved`.
- `summarise` groups by following × delay × sport (with `all`) × exit. Each row gives n positions, n markets, n wallets, the mean return under each fee model, the hit rate and a 95% interval (PD12). Rows with fewer than 30 markets are flagged `thin`.
- The funnel goes: orders seen → engine dispositions → signals → `held` / `no_kickoff` / intents → filled / `no_book` / `no_liquidity` / `retention`.

Acceptance:
1. Entry `100 @ 0.40` and exit `100 @ 0.45`:
   - gross return `0.125`
   - `intl`: entry fee 1.2, exit fee 1.2375
   - `us`: fees 1.67 and 1.72 (half-even to the cent)
   - The returns equal the hand-computed values.
2. Resolution parametrised over `won`, `lost`, `half` and `None`: payout 100 / 0 / 50, and `None` is excluded and counted `unresolved`.
3. An exit that fills 60 of 100, with best bid 0.45, values 40 at 0.40 and is flagged. An exit with no book is excluded from the kickoff rows but kept in the resolution rows.
4. In a synthetic run every funnel stage sums to its parent.
5. One market with every return 0.1 gives the interval [0.1, 0.1]. The same seed gives the same interval. 29 markets are flagged `thin` and 30 are not.

### B3. composition root: `polymake-backtest`
Files: `backtest/config.py`, `src/polymake/backtest_cli.py`, `pyproject.toml` (script), `config/backtest.toml` (no credentials), `tests/integration/test_backtest_job.py`.
Behaviour:
- **Config:** `wallets_config` (path), `recording_store_path`, optional `start`/`end` (default: the recording store's first and last event), `delays`, `followings`, `strategy` and an optional `csv` path. Unknown keys raise.
- **Smart sets (PD11):**
  - Open the wallets store read-only and `fold` it.
  - For each UTC midnight from `start − 1d` to `end`, run `score_all` for the scorers the followings name. Use `FixedClock(as_of)`, so each set gets `ts == as_of`. Nothing is stored.
- **Market and feed events:** open the recording store read-only. Read `MarketDiscovered`, `MarketLifecycleChanged` and `FeedStatus` events, all of them.
- **`RecordedQuoteSource`:**
  - reads `read_book` for the token and its binary sibling over `[t−2h, t)`
  - takes the feed statuses in that window and the liveness evidence (P2-S11d pattern), then calls `quote_from`
  - for `t < now − 29 d` it reads nothing and returns `NoQuote("retention")`
- **Runs:** one per delay × following, each with a fresh engine, strategy, venue, OMS and `SimClock`. Print the report and the funnel, and write the CSV ledger if asked.
- **Exit codes:** 0 ok, 1 on failure, 2 for a config error (no store is opened). The command reads no environment.

Acceptance (`tmp_path` stores built in the test):
1. One qualifying wallet (P2-S8 synthetic positions) makes a moneyline BUY at `K−1h`, with band books around it. At delay 170: one entry at the recorded ask at `seen_at`, one exit at the recorded bid at `K−2m`, and the expected gross return in the table.
2. At delay 300, `seen_at` falls in a recording gap (no book or liveness), and the funnel shows `no_book`.
3. A wallet whose qualifying positions are only `known_at` after the trade is not followed (`not_in_set`).
4. `last_seq` of both stores is unchanged afterwards. A config with an unknown rule returns 2 and opens no store.

### L1 and L2: live shadow poller (PD9 a)
- **L1, `wallets/poll.py`:** `async poll_once(source, wallets, max_ts, *, clock) -> list[WalletTradeSeen]` requests `/v2/trades?user=W&taker_only=false&start=max_ts−600&limit=100` for each wallet (R3). It dedupes on the P2-S1 trade key across polls, groups fills, and sets `seen_at` to the clock at the response. The existing client provides pacing.
  - Acceptance on `v2_trades_user_p1.json`: a first poll returns its orders. A repeat poll returns none. The `start` param is `max_ts − 600`. A `DataApiError` for one wallet does not stop the others.
- **L2, `signals_cli.py shadow`:**
  - The same `SignalEngine` on `InProcessBus`.
  - Sets are replayed from the wallets store (CF-W1). Market events are re-read from the recording store, read-only, every 10 min.
  - It appends `wallet.trade_seen` and `signal.smart_flow` to its own `signals.sqlite`. There are no orders.
  - It logs the p50 and p90 of `seen_at − at`.
  - Followings and the smart set come from a config file like the backtest's. A short runbook section says how to run it beside the recorder.
  - Acceptance: an integration test with `MockTransport` stores one order and one signal and writes nothing to the other stores.

---

## 4. Fixtures needed

- **No new recordings for C1 to B3.** WalletTrades are copies of rows in `v2_trades_user_p1.json` / `v2_trades_sample.json`. Band, feed, market and lifecycle events are copies of the existing goldens. Positions for the qualifying wallet in B3 use the P2-S8 synthetic builder.
- Goldens for the 5 new event types, built in C1.
- L1: the existing `v2_trades_user_p1/_p2.json`. The empty poll page is synthetic (`data: []`, `has_more: false`).

---

## 5. Risks and open questions

### 5.1 Reviewer focus: lookahead
1. **Time order is enforced.** Every handler sees events in `ts` order, and an output dated in the past raises (B1).
2. **Sets:** only `as_of ≤ order.at − 300 s` counts (G1). Sets are scored per row by `known_at` (P2 RQ10).
3. **Books:** only events with `ts < t`, CF21-valid and with the recorder alive (C2, E1). No fill reads a book after its own time.
4. **Kickoff and market type:** the values known at `seen_at` are used, not the final ones (C2 `MarketIndex`, G1 criterion 4).
5. **Rule state:** it holds only the trades already seen (G2). The two-sided check is therefore partial at entry. That is honest, but weaker than N1's whole-life 56%.
6. **Resolution outcomes:** only the report reads them, after the replay, never a handler.
7. **Selection bias (P2 R1):** today's leaderboard chose the candidates, so every result is optimistic. The report header says so.
8. **Delay 0 is an oracle.** It fills before the smart trade's own price impact. It is an upper bound, not a scenario. Whether the Data API `timestamp` is the match time or the settlement time (P2 RQ9) shifts every delay by that gap.

### 5.2 Reviewer focus: data loss
- Every smart order ends in exactly one funnel bucket (B2 criterion 4). `no_book` and `retention` are visible, not dropped.
- **Recording gaps:** about 1.5 days over three sessions so far. Fills in gaps are rejected. Only 774 smart trades from 42 wallets fall in recorded markets and hours, and fewer remain after the rules. Expect `thin` on most rows until a few weeks of continuous recording (running since 2026-12-19 18:55Z).
- **30-day book retention:** a window older than 29 days can no longer be re-run. The CSV ledger is the durable record. Extending retention is an operator call on disk, with no change now.
- **One-sided books:** binary non-neg-risk moneylines record one token (`both_books = "neg_risk"`, and trim P1 may set `"never"`), so `complement` is required, not optional.
- **Unresolved markets:** OD18 can resolve markets with an unknown outcome. They are counted and left out of the resolution rows.
- **A kickoff moved after entry:** the exit stays at the entry-time `K − 2m`. If the kickoff moved earlier, that exit is in-play. Such rows are flagged in the ledger.

### 5.3 For `polymarket-researcher` (none block approval)
- **PQ1.** Per-user `/v2/trades` indexing lag (R3: unknown). L2 measures it; otherwise a live spike during games.
- **PQ2 (P2 RQ9), answered.** The 2026-12-17 join-lag spike matched Data API rows to WS match-time fills within ±5 s for 92.5% of taker orders. So `timestamp` is the match time to within a few seconds, and the delay grid needs no shift.
- **PQ3, answered in part** (`sports-kickoff-resting-orders.md`). Resting orders are cancelled and the book is cleared at the official start, and an early start may not be cleared in time. The `K − 2 min` exit fits this. Kickoff exits in an early-start game are a known optimism; the per-market match delay (marketable orders wait about 1 s on EPL) is ignored.
- **PQ4.** The Polymarket US taker θ and rebate after 2026-12-31. The report shows both until then.

### 5.4 Other risks
- **The US venue is not modelled.** US fees are applied to International fills and books. US prices, ticks (0.01) and depth may differ, and the mapper is not built.
- **No market impact of our own.** $100 is small; a larger size needs depth checks (Phase 4 sizing).
- **Snipers stay in the set (operator).** The "score top-20" subset, mostly listing snipers (N1), measures them directly.

---

## 6. Not built

- risk gate, watchers, in-play exits, real sizing, a paper-trading service, the Polymarket US venue or mapper, UI
- trade-tape or prices-history fetchers (PD1 b and c); an on-chain listener (R3 RQ4)
- the fuzzy WS→wallet join (CF-W2, superseded by the per-user poll)
- maker or passive entries; rescheduling exits when the kickoff moves
- storing backtest results as events; a scheduler; config knobs for rule or strategy thresholds (they are pinned per version)

---

## 7. Operator decisions (one table; pick explicitly)

| # | Question | Options | Recommended |
|---|---|---|---|
| PD1 | Backtest price source | **a** recorded band books only · **b** a + per-market trade tape (`/v2/trades?condition=`) for unrecorded moneylines: last trades only, no bid/ask, costly backward paging · **c** a + `/v2/prices-history` (60 s buckets only ~8 days, 300 s after; cannot tell 60 s from 300 s) | **a**. The sample grows from continuous recording; revisit b if it stays thin after 2 to 3 weeks. |
| PD2 | Fill model | **a** cross at seen_at by walking the recorded band asks up to the limit (exit: walk the bids); the sibling's complement when the own book is missing · **b** last trade plus a modelled spread | **a** |
| PD3 | Exits reported | **a** kickoff only · **b** resolution only · **c** both from the same entry | **c**: kickoff exit at `K − 2 min` into the bids (D1), plus hold to resolution |
| PD4 | Wallet subsets (followings) | all `sports_pnl@1` · top 20 by `sports_pnl@1` score (mostly snipers) · top 20 by robust profit (`sports_pnl@2`, W1) · `pre_kickoff@1` (empty today) | **all four** (the last reports 0 until it has wallets) |
| PD5 | `follow@1` thresholds | BUY; moneyline; `seen_at ≤ K − 10 min`; order notional ≥ $100; vwap 0.10 to 0.90; skip if the wallet already bought another outcome of the market; once per wallet and market | Draft recommendation: as listed. **Picked: two versions, $25 and $1,000 (see 7.1).** |
| PD6 | `fixed@1` | $100 per entry; limit = smart vwap + 3¢ (cap 0.99); one position per token; exit lead 2 min | **as listed** |
| PD7 | Delay grid | 0 (oracle) / 60 / 170 / 300 s, optionally + 600 | **0 / 60 / 170 / 300** |
| PD8 | Fee models | gross · intl θ 0.05 · US API θ 0.0695 · US with 70% rebate θ 0.02085 (to 2026-12-31); taker on both kickoff legs | **report all four; headline US 0.0695** (the rebate is temporary) |
| PD9 | Live poller (L1, L2) | **a** now, in parallel (records true `seen_at` and lag from today) · **b** after B3, only if the 170 s row is positive net of US 0.0695 · **c** defer to Phase 4 | **b** |
| PD10 | Market types | moneylines only (the only books we record) · wider | **moneylines only** |
| PD11 | Smart sets in the backtest | **a** re-score in memory at each UTC midnight (root calls `score_all`; nothing stored) · **b** read stored sets (the operator runs `score --as-of` per day) | **a**, with set lag 300 s |
| PD12 | Interval | bootstrap clustered by market, 2,000 resamples, fixed seed, 95% percentile; `thin` below 30 markets · a plain t-interval | **cluster bootstrap** (signals in one market are correlated) |
| PD13 | Output | print table + funnel, optional CSV ledger; nothing written to any store | **as listed** |

### 7.1 Operator picks (2026-12-20)

| # | Pick |
|---|---|
| PD1 | **a** recorded band books only |
| PD2 | **a** cross the spread (walk asks / bids; sibling complement) |
| PD3 | **c** both exits from the same entry |
| PD4 | **all four** followings |
| PD5 | **two versions**: `follow@1` minimum $25, `follow@2` minimum $1,000; other conditions as listed. Data behind it (2026-12-19, `sports_pnl@1` BUY orders over 30 days, price 0.10 to 0.90, n = 27,204): median $31; ≥ $25 keeps 53% of orders and 99.5% of dollar volume; ≥ $1,000 keeps 7.5% and 89.8%. |
| PD6 | `fixed@1` as listed |
| PD7 | 0 / 60 / 170 / 300 s |
| PD8 | all four fee models; headline US 0.0695 |
| PD9 | **a** build the live shadow poller now (L1 in batch 2, L2 in batch 3) |
| PD10 | moneylines only |
| PD11 | **a** re-score in memory at each UTC midnight |
| PD12 | market-clustered bootstrap |
| PD13 | printed table and funnel, optional CSV ledger |

Maker (passive) entries were considered and not added (operator, 2026-12-20).

## 8. Hard-rule check

| Rule | Compliance |
|---|---|
| 1. Paper default | The only venue is `SimulatedVenue` (`PAPER`), and the `Oms` refuses any other mode. Nothing reads or writes the live flag. |
| 2. No secrets | No credentials anywhere; the Data API is public (L1). The configs have no credential fields and no environment is read. |
| 3. Offline tests | All steps use goldens, existing Data API fixtures and `tmp_path` stores. L1 uses `MockTransport`. No live test is needed. |
| 4. Bus-only coupling | Components exchange only `events/` types through `EventHandler.handle` (the replay driver here, `InProcessBus` in L2). Shared folds live in `events/`. Only the top-level roots import `store/`, `wallets/` scoring and other components. |
| 5. Execution-only orders | `place_order` is implemented only in `execution/venues/simulated.py` and called only by `execution/oms.py`. The root builds the `QuoteSource` from recorded books, which reads and places nothing. |
| 6. Pluggable smart money | Rules (`follow@1`, `follow@2`), scorers (`sports_pnl@2`) and the strategy (`fixed@1`) are chosen by `PluginRef` in config through registries, with parameters pinned per version. Followings (set and max rank) are config. |
