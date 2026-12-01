# Plan: Phase 1 Market Discovery (`discovery/`)

Status: **APPROVED by operator 2026-11-29**
Author: planner, 2026-11-28. Revised 2026-11-29: the operator's decisions OD1 to OD13 and the facts settled by spike run `20261129T201328Z` are folded in.
Architecture refs: `docs/architecture.md` (component 1, Data sources, Build phase 1), `CLAUDE.md` hard rules 1 to 6.
Foundation refs: `docs/plans/phase1-foundation.md` (O1 to O12, CF1 to CF7; this plan resolves **CF5** and follows **CF3** and **CF6**).
Research refs: `docs/polymarket/gamma-sports-markets.md`, `docs/polymarket/lifecycle-and-ws-sequencing.md`, `docs/polymarket/sports-kickoff-resting-orders.md`, `docs/polymarket/clob-market-websocket.md`.
Spike refs: `data/spike/20261129T201328Z/` (`manifest.json`, `report.md`, `gamma/*.json`; read-only, gitignored).

---

## 0. Decisions

### 0.1 Operator decisions

| # | Decision | Where it lands |
|---|---|---|
| D7 | **Operator decision (2026-11-28): A+C.** The operator runs a spike capture of live Gamma and WebSocket data for NBA, NFL and soccer (`scripts/spike_capture.py`, output in `data/spike/<run>/`), and this discovery plan is written in parallel. Fixtures are curated from the spike output, not invented. | S2, section 4, every criterion that cites a settled fact `F-*` |
| OD1 | **Operator decision (2026-11-29): A.** Soccer leagues default to `epl, lal, bun, sea, fl1, ucl`. The league list must stay configurable (`DiscoveryConfig`), so leagues can be added or removed without a code change. | S2, S3 |
| OD2 | **Operator decision (2026-11-29): B.** Market types default to the main lines: moneyline, spreads and totals (exact `sportsMarketType` strings from F-TYPE). No props. Configurable via `DiscoveryConfig.market_types`. S14 is needed only if F-COMP shows spreads/totals live only in companion events. | S3, S5, S14 |
| OD3 | **Operator decision (2026-11-29): B.** Discovery horizon defaults to 7 days. Configurable. | S3, S8 |
| OD5 | **Operator decision (2026-11-29): B.** `watching` starts 48 h and `entry_window` 12 h before kickoff by default. Configurable. | S3, S7 |
| OD4 | **Operator decision (2026-11-29): hourly.** Gamma is polled once an hour by default (configurable). Prices, books and trades come from the WebSocket, not this poll, and time-based transitions still fire on time (S13). Late kickoff changes are rare and are not optimised for; no carry-forward note. | S3, S13 |
| OD6 | **Operator decision (2026-11-29): A.** `in_play` is set by the clock at the scheduled `gameStartTime`, designed so a later plan can add an observed start signal (book wipe or sports WebSocket) as a bus event (CF10). | S7, S8 |
| OD7 | **Operator decision (2026-11-29): B (two-step).** On `closed`, emit a same-state update with `accepting_orders=False`; emit `RESOLVED` once exactly one outcome is priced at 1, or as `unknown` after `resolution_timeout` (default 7 days). | S6, S8 |
| OD8 | **Operator decision (2026-11-29): A + L7.** Relax L4 so "kickoff was T, now unknown" can be expressed (counts as a change under L3); discovery demotes `entry_window` to `watching` when the kickoff becomes unknown. Add L7: `to_state=RESOLVED` requires `accepting_orders` to be `False` or `None`. | S1, S8 |
| OD10 | **Operator decision (2026-11-29): A.** On startup, discovery rebuilds its state by folding past `market.discovered` and `market.lifecycle_changed` events from the event store (lookback default 30 days). It takes an iterable of events and never imports the store (hard rule 4). | S3, S10 |
| OD11 | **Operator decision (2026-11-29): A.** `raw` on Gamma-sourced events holds the single market object, re-serialised compactly in its original key order (documented interpretation of CF3 for Gamma). Clock-driven lifecycle events have `raw=None`. | S9 |
| OD9 | **Operator decision (2026-11-29): B.** Query both v1 and v2 markets, and add optional `MarketInfo.protocol_version` so downstream can tell them apart. | S1, S11 |
| OD12 | **Operator decision (2026-11-29): A, with research now.** The International-to-US mapper is not in this plan; it gets its own Phase 5 plan with `PolymarketUSVenue` (still in `discovery/`). `polymarket-researcher` researches the Polymarket US API now (docs only). If US coverage differs from International, OD1 and OD2 are revisited. | none in this plan |
| OD13 | **Operator decision (2026-11-29): A.** The composition root (running program) gets its own small `phase1-runner` plan after discovery and market data land. This plan proves the wiring in its S15 integration test. | none in this plan |
| OD14 | **Operator decision (2026-11-30): C.** When a closed market's result is final (S6): the winner comes from the prices only. `Final(NORMAL)` requires exactly one outcome priced at 1 and the rest at 0, **whatever `umaResolutionStatus` says**. A market with `umaResolutionStatus="resolved"` whose prices are not 1/0 (for example 0.5/0.5) stays `Pending` until F-50 is settled in spike run 2. At that point the `resolved` status plus 50/50 prices can become `fifty_fifty` without any other change. S6 criterion 8 is therefore omitted. | S6 |
| OD15 | **Operator decision (2026-11-30): gate on spike run 2.** Until F-ID is settled, a market that leaves the `closed=false` listing before discovery sees it closed gets only clock-driven steps, so it stays `in_play` and never resolves. No temporary safety rule is added. Instead, discovery must not run for real (the `phase1-runner` plan, OD13) until spike run 2 settles F-ID **and** S12 parses the by-id re-fetch, so criterion 7 passes. See CF19. | S12, runner plan |
| OD16 | **Operator decision (2026-11-30): accept.** If the bus closes between a new market's `market.discovered` and its first lifecycle event, that `first_seen` event is not published later. The market reaches its correct state on a later tick through the next transition, which matches restart behaviour. S12 criterion 11 is amended to match. | S12 |
| OD17 | **Operator decision (2026-11-30): keep the clock pass.** When `get_sports` fails, a poll makes no Gamma-driven changes, but tracked markets still get their clock-only steps (the same rule as a failed league), so time-based transitions fire on time. S12 criterion 10 is amended to match. | S12 |
| OD18 | **Operator decision (2026-12-01): add a staleness timeout.** This closes the rare cases where a game could otherwise stay `in_play` forever after F-ID: its league was removed from config, its market type was narrowed, or Gamma stopped returning the id. **Rule (stateless, restart-safe):** during a **poll**, a tracked `IN_PLAY` market that could not be observed at all resolves `RESOLVED`, `resolution_kind=UNKNOWN`, `accepting_orders=False`, reason `stale_unobserved` (new constant), with `from_observation=False`, once `now >= game_start_at + stale_after`. "Could not be observed" means it was missing from its listing and its by-id re-fetch omitted it, rejected it, or was skipped because its league is unconfigured. `stale_after` defaults to 24 h and is a `DiscoveryConfig` field. `evaluate()` (clock-only) never applies it, so a market that is observed at polls is never resolved this way. A market whose re-fetch batch **failed** (`GammaError`, an unparseable body, or a truncated page) is not treated as unobservable for that poll. A market with no known kickoff is never stale-resolved. | S3, S8, S12 |
| OD18b | **Operator decision (2026-12-01): yes.** A tracked market that appears in its listing but is rejected there as `market_type_excluded` (for example after `market_types` was narrowed in config) also counts as unobservable for OD18. So the 24 h staleness rule covers the "market type narrowed" case even while the game's event stays in the open listing. | S12 |
| OD18c | **Operator decision (2026-12-01): B. Every game should be resolved within the day.** (1) A market that is already closed-pending (`closed_since` set) is **exempt** from OD18's staleness rule, so one bad poll cannot turn a pending winner into `unknown`. (2) OD7's `resolution_timeout` default changes from 7 days to **24 h** (`DiscoveryConfig.resolution_timeout`, still configurable). A closed market whose prices have not settled to 1/0 within 24 h of closing resolves as `unknown`. The operator accepts that a disputed game (UMA dispute, usually several days) loses its real winner. | S3, S8, OD7 |

Inherited and binding: O1 to O12 and CF1 to CF7 from the foundation plan. Most relevant here: O6/CF3 (`raw` on externally sourced events), O7 (duplicate `event_id` is a no-op in the store), O8 (UTC only), O9 (Decimal or str only), O11 (single terminal `RESOLVED`, `resolution_kind`, `accepting_orders`, previous/new game start), CF5 (resolved by this plan, see OD8), CF6 (shutdown order).

**How the settled facts apply to OD2's S14 condition.** F-COMP shows that some spreads and totals live only in companion events. Those companion events are returned by the league tag listing as separate events, though (section 4.2). The mapper therefore picks up companion main-line markets from the listing, grouped by `gameId`, and no extra per-game fetch is needed. **S14 is dropped**, and `list_game_events` is removed from `GammaSource`.

### 0.2 Open decisions

All 13 were decided by the operator on 2026-11-29; see 0.1. The background below is kept only for the record.

<details>
<summary>Background: options that were considered (not binding)</summary>

- OD1: A (big five plus UCL) / B (plus `uel`, `mls`) / C (every soccer row). Picked A.
- OD2: A (moneyline only) / B (main lines) / C (everything with a `sportsMarketType`). Picked B.
- OD3: A (2 d) / B (7 d) / C (no limit). Picked B.
- OD4: the draft offered 30 s, 60 s or adaptive; the operator picked hourly and rejected any fast or hot-tier polling.
- OD5: A (24 h / 6 h) / B (48 h / 12 h) / C (from discovery / 24 h). Picked B.
- OD6: A (clock) / B (a Gamma field) / C (clock plus sports-WS confirmation later). Picked A, with C kept possible (CF10).
- OD7: A (resolve on `closed`) / B (two-step with timeout) / C (wait for a `umaResolutionStatus` value). Picked B.
- OD8: A (relax L4) / B (reason string) / C (a new `kickoff_status` field), plus L7 yes/no. Picked A + L7.
- OD9: A (v1 only) / B (both, with `protocol_version`) / C (both, unrecorded). Picked B.
- OD10: A (rebuild from the store) / B (fresh start) / C (a snapshot file). Picked A.
- OD11: A (the market object) / B (the whole page) / C (the parent event). Picked A.
- OD12: A (out of this plan) / B (stub now). Picked A, with Polymarket US research now.
- OD13: A (separate runner plan) / B (`scripts/` dev runner here). Picked A.
</details>

### 0.3 Carry-forward notes (binding on later plans)

- **CF8, consuming lifecycle events.** Consumers (market data, signals, watchers) act on `to_state`, `accepting_orders`, `game_start_at` / `new_game_start_at` and `resolution_kind` only. `reason` is informational and **must not** be branched on; its vocabulary (section 2.4) is discovery-internal and may change. Suggested use for market data: subscribe a market's tokens on entering `watching` (or later), unsubscribe on `RESOLVED`.
- **CF9, at most one `market.discovered` per market.** Within the rehydrate lookback (OD10), discovery publishes `market.discovered` once per `market_id`. Consumers must still treat a repeat as an idempotent update, because a market older than the lookback can be re-discovered (R4).
- **CF10, in-play confirmation.** If a later plan adds an observed start signal (OD6: a book wipe or the sports WebSocket), it arrives as a new bus event that discovery subscribes to. Discovery stays the only producer of `market.lifecycle_changed`.
- **CF19, the runner is gated on F-ID (OD15).** *Status 2026-12-01: F-ID was settled by spike run 2. The F-ID follow-up parses the by-id re-fetch (S12 criterion 7 now passes) and adds OD18's staleness timeout (with OD18b and OD18c) for the remaining rare cases. Once that is merged, this gate is lifted. One known residual remains: an `IN_PLAY` market whose `gameStartTime` Gamma later nulls has no kickoff, so OD18 skips it. It is very rare, and visible in the store as a `kickoff_unknown` lifecycle event (not in `TickReport.warnings`).* The `phase1-runner` plan must not run discovery against live Gamma until two things hold. First, spike run 2 has settled F-ID (the request and response shape for fetching markets by id), and the F-ID tripwire in `test_gamma_client.py` has been resolved. Second, S12's re-fetch parses the by-id response, so S12 criterion 7 passes without its xfail. Until then a finished game that leaves the listing stays `in_play` indefinitely.
- **CF11, running discovery.** Whoever builds the composition root (OD13, `phase1-runner`) must rehydrate discovery from the store before its first tick (OD10) and stop discovery first in the CF6 order: `discovery.stop()` (and other feeds), then `bus.close(drain=True)`, then `recorder.stop()`, then `store.close()`.
- **CF12, subscription volume (for the market-data plan).** Discovery publishes **every** in-scope main-line market (OD2), and it does not cap or rank them.
  - The spike counted about 1,629 open main-line markets within a 96 h window. NFL averages about 56 main-line markets per game (many alternate spread and total lines); soccer has a median of 11 per game. The 7-day horizon (OD3) will be larger.
  - Subscribing every market's tokens on `watching` therefore means thousands of tokens, two per binary market.
  - The market-data plan **must** decide subscription scope (for example all main lines, or a filter such as main line only or a liquidity threshold, applied in market data, not discovery). It must also decide connection sharding (tokens per connection and number of connections; the limits are undocumented, see `clob-market-websocket.md`).

---

## 1. Goal

Build architecture component 1, **Market Discovery** (`src/polymake/discovery/`), plus a small, justified change to the shared event types in `src/polymake/events/market.py`.
- Discovery polls the public Gamma API (no auth) **hourly** for NBA, NFL and the six configured soccer leagues. It selects game markets of type `moneyline`, `spreads` and `totals`, from main and companion events alike, maps them to `MarketInfo`, and publishes `market.discovered` and `market.lifecycle_changed` events on the bus.
- It owns each market's lifecycle `discovered → watching → entry_window → in_play → resolved`. That covers kickoff changes, unknown kickoffs (CF5), suspension, and two-step resolution (`normal`, `fifty_fifty`, `unknown`). Clock-driven transitions fire exactly at window boundaries between polls, without calling Gamma.
- Polling the same thing twice, or restarting, publishes no duplicate events.
- I/O stays at the edges:
  - a thin `httpx` Gamma client behind a small `GammaSource` interface
  - pure functions from raw Gamma JSON to domain values
  - a pure lifecycle state machine
  - a poller that wires them to the `EventBus` with an injected `Clock`
- Tests are offline and use real Gamma responses curated from the spike (D7).

Out of scope: CLOB and sports WebSockets, wallets, and anything that places orders.

---

## 2. Contracts (define and merge these first)

**Merge gate:** S1 must be merged to `main` before any `discovery/` step starts in a parallel worktree. The market-data plan also reads `MarketInfo`, so it waits for S1 too.

No new `contracts/` Protocol is needed. `GammaSource` is used only inside `discovery/`, so it lives there (2.3). Discovery depends on `EventBus` and `Clock` from `contracts/`, and on `events/`.

### 2.1 Changes to `src/polymake/events/market.py` (S1)

`MarketInfo` gains optional fields, all defaulting to `None`:

| Field | Type | Source | Why it is needed |
|---|---|---|---|
| `league` | `str \| None` | the `/sports` `sport` code the market was listed under (e.g. `"epl"`) | `Sport` is too coarse; per-league behaviour (matching delay, liquidity) is per league |
| `game_id` | `str \| None` | Gamma **event** `gameId` (a JSON number, converted to its decimal string; F-GID) | groups the main-line markets of one game across the main and companion events (F-COMP), for per-game exposure |
| `sports_market_type` | `str \| None` | Gamma market `sportsMarketType`, verbatim (F-TYPE) | downstream must know moneyline from spread without parsing `raw` |
| `protocol_version` | `str \| None` | Gamma market `version` (`"v1"` / `"v2"`) | OD9: market data must know which protocol a token belongs to |

The values are not constrained to an enum. `sportsMarketType` has about 70 values (F-TYPE), and the v2 value set is unsettled (F-V2).

`LifecyclePayload` rule changes (OD8):
- **L3 (amended).** A game start change now also counts when `previous_game_start_at is not None and new_game_start_at is None` ("kickoff now unknown").
- **L4 (removed).** `previous_game_start_at` set with `new_game_start_at=None` is allowed.
- **L7 (new).** `to_state == RESOLVED` requires `accepting_orders` to be `False` or `None`.

`schema_version` stays `1`. Justification:
- No production events exist yet. The spike recorded raw Gamma and WebSocket data, not POLYMAKE events.
- Removing L4 only accepts more payloads.
- Every existing fixture already satisfies L7.

The added `MarketInfo` fields change `dump_event` output (they appear as `null`), so the golden files and the sample stream are regenerated in S1.

### 2.2 Discovery-internal domain values (`src/polymake/discovery/model.py`)

All frozen (pydantic, `extra="forbid"`), Decimal and UTC rules as in O8/O9.

- `LeagueRef`: `code: str`, `sport: Sport`, `tag_id: int`.
- `MarketObservation`: one market as seen in one Gamma response.
  - `info: MarketInfo`
  - `active: bool | None`, `closed: bool`, `archived: bool`
  - `outcome_prices: tuple[Decimal, ...] | None`
  - `uma_resolution_status: str | None` (verbatim, F-RES)
  - `kickoff_unparseable: bool` (true when `gameStartTime` was present but not in the F-K form)
  - `raw: str` (OD11)
- `Rejected`: `market_id: str | None`, `reason: Literal["not_game_market", "market_type_excluded", "outcome_token_mismatch", "missing_field", "unparseable"]`.
- `Resolution`: `Final(kind: ResolutionKind, winning_token_id: str | None, winning_outcome: str | None)`, `Pending`, `NotClosed`.
- `Track`: discovery's state for one market. Fields: `info: MarketInfo`, `state: LifecycleState`, `game_start_at: UtcDatetime | None`, `accepting_orders: bool | None`, `closed_since: UtcDatetime | None`, `last_event_id: UUID | None`.
- `DiscoveryState`: `tracks: Mapping[str, Track]` keyed by `market_id`.
- Step outputs: `DiscoveredOut(info, raw)` and `TransitionOut` (the `LifecyclePayload` fields minus `raw`, plus `from_observation: bool`).

### 2.3 Gamma source interface (`src/polymake/discovery/gamma_client.py`)

```python
@dataclass(frozen=True)
class GammaResponse:
    url: str  # full URL with query string
    status: int
    text: str  # verbatim body


class GammaError(RuntimeError): ...  # transport or HTTP failure after retries


class GammaSource(Protocol):
    async def get_sports(self) -> GammaResponse: ...
    async def list_events(
        self, *, tag_id: int, after_cursor: str | None, end_date_max: datetime | None
    ) -> GammaResponse: ...
    async def get_markets(self, *, market_ids: Sequence[str]) -> GammaResponse: ...

    # get_markets: closed=any; 1 to 100 ids, else ValueError before any request.
    # DiscoveryService batches larger sets.
```

Implementations: `HttpGammaClient` (S11, `httpx`) and, in tests, a `ScriptedGammaSource` that returns fixture texts. The client returns text only. All parsing is in pure functions (S4, S5).

`end_date_max` is sent as the Gamma `end_date_max` filter, which the spike used successfully (`manifest.json`). It keeps far-future futures events (for example "NBA: 2027 Champion") out of the listing pages, so pages are not used up on markets the mapper rejects anyway. The horizon itself is still applied to `gameStartTime` in S8. The listing uses no `end_date_min`: tracked markets that drop out of the listing are re-fetched by id instead (S12).

### 2.4 Reason vocabulary (discovery-internal, informational only, CF8)

`"first_seen"`, `"time_window"`, `"kickoff_time"`, `"kickoff_changed"`, `"kickoff_unknown"`, `"suspended"`, `"resumed"`, `"closed_pending_resolution"`, `"reopened"`, `"resolved"`, `"resolution_timeout"`, `"stale_unobserved"` (OD18), `"archived"`. Defined as constants in `discovery/lifecycle.py`. When one event has several causes, the reason is the one for the state change, or `kickoff_changed` for a same-state event.

**Exceptions (added 2026-11-30 after the S8 review).** Two reasons win over every other cause, because S10 rebuilds `Track.closed_since` from them and a restart must not lose that state:
- `closed_pending_resolution` is used on the first closed-and-pending observation, even when the clock also moves the state in the same step. The event goes to the clock's target state.
- `reopened` (new) is used on the first not-closed observation of a track whose `closed_since` is set. It always emits exactly one event, even if nothing else changed. That event carries `accepting_orders` as observed, falling back to the track's value. S10 clears `closed_since` on `reopened`. Without this, a reopened market restarted after the resolution timeout would be resolved `unknown` for good.

---

## 3. Steps

Conventions (as in the foundation plan):
- Tests mirror `src/` under `tests/`; discovery tests live in `tests/discovery/`.
- Time comes from `FixedClock` / `StepClock` in `tests/conftest.py`. Tests never sleep or read the real clock. `T0 = 2026-11-27T12:00:00+00:00`.
- Lifecycle tests use explicit config values, not defaults: horizon `H = 7d`, watch lead `W = 48h`, entry lead `E = 12h`, poll `P = 1h`, resolution timeout `R = 7d`.
- **Settled facts.** `F-*` refers to section 4.2. Facts marked *settled* there are binding now. Facts marked *S2* are read off the capture during S2 and written into `tests/fixtures/gamma/README.md`. Facts marked *run 2* are not in the capture. Criteria that depend on a *run 2* fact are marked `xfail(strict=True, reason="F-x unsettled")` until it is settled.
- Done means `uv run ruff check . && uv run pyright && uv run pytest` passes.

Dependencies: S1 first (merge gate), then D0 (below). S7, S8, S9, S10 and S13 need D0 and use synthetic inputs. S4, S5, S6, S11, S12 and S15 need D0 and S2.

**D0 (added 2026-11-29 during implementation).** Sections 2.2 to 2.4 are "defined and merged first", but no step owned them. Batch D0 creates them together with S3: `discovery/model.py` (2.2), the interface part of `discovery/gamma_client.py` (`GammaResponse`, `GammaError`, `GammaSource`; S11 adds `HttpGammaClient`), and the reason constants in `discovery/lifecycle.py` (2.4; S7 and S8 add the functions). D0 is a second merge gate: S7, S8, S9, S10 and S13 start after D0; S4, S5, S6, S11 and S12 start after D0 and S2.

### S1. events: `MarketInfo` fields and CF5 lifecycle rules
Files: `src/polymake/events/market.py`, `tests/events/test_market_discovered.py`, `tests/events/test_market_lifecycle.py`, `tests/fixtures/events/golden/*.json` (regenerated), `tests/fixtures/events/golden/market.lifecycle_changed.kickoff_unknown.json` (new), `tests/fixtures/events/phase1_sample_stream.jsonl` (regenerated), `tests/fixtures/README.md`, `tests/events/test_registry.py` (golden list).
Behaviour: as in 2.1 (OD8, OD9).
Acceptance criteria:
1. `MarketInfo` built without the new fields (as in `tests/conftest.py::make_discovered`) has `league`, `game_id`, `sports_market_type` and `protocol_version` all `None`.
2. `MarketInfo(..., league="epl", game_id="90001", sports_market_type="moneyline")` keeps all three values unchanged.
3. `protocol_version="v2"` is kept. Omitting it gives `None`.
4. `from_state=WATCHING, to_state=WATCHING, previous_game_start_at=T0, new_game_start_at=None` builds (kickoff now unknown).
5. `from_state=ENTRY_WINDOW, to_state=WATCHING, previous_game_start_at=T0, new_game_start_at=None` builds.
6. A same-state event with `previous_game_start_at=None, new_game_start_at=None, accepting_orders=None` still raises (L3).
7. A same-state event with `previous=T0, new=T0, accepting_orders=None` still raises (L3).
8. (L7) `to_state=RESOLVED, resolution_kind=UNKNOWN, accepting_orders=True` raises. The same with `accepting_orders=False` or `None` builds.
9. Foundation S4 criterion 9's second half (`previous=T0, new=None` raises) is updated to the new expectation (criterion 4). All other foundation S4 criteria pass unchanged.
10. Every golden file, including the new `kickoff_unknown` one, parses to the expected class and re-dumps byte-identically. Every line of the regenerated sample stream satisfies `dump_event(parse_event(line)) == line`.
11. `schema_version` of both market events is still `1`.

**MERGE GATE: merge S1 before starting S3 or later in parallel worktrees.**

### S2. fixtures: curate Gamma fixtures from the spike (tests only)
Files: `tests/fixtures/gamma/*.json` (section 4.1), `tests/fixtures/gamma/README.md`, `tests/discovery/test_gamma_fixtures.py`.
Behaviour: the tester (with the operator, who owns the spike output) copies selected responses from `data/spike/20261129T201328Z/gamma/` into `tests/fixtures/gamma/`. Curation rules:
- Only whole array elements may be removed (to keep files small). Field values are never edited. Every removal is noted in the README.
- Each file is the response body only. No headers are kept.
- The README records, per file: the request path and params (from `manifest.json`), the run id, the capture time (UTC), and the trimming notes.
- The README holds the facts table from section 4.2. *Settled* facts are copied as given. *S2* facts are filled from the files. *Run 2* facts are marked `UNSETTLED`.
- `polymarket-researcher` copies the settled facts into `docs/polymarket/gamma-sports-markets.md`, citing the run and its date.
Acceptance criteria:
1. Every file listed in the README exists and parses as JSON, and every JSON file in `tests/fixtures/gamma/` is listed in the README.
2. Each README entry has a path with params, the run id `20261129T201328Z`, a capture time ending in `Z`, and a trimming note (possibly "none").
3. `sports.json` has a row for each of `nba, nfl, epl, lal, bun, sea, fl1, ucl`.
4. Each `events_<league>_p1.json` is `{"events": [...]}`, plus `next_cursor` when more pages follow (F-PAGE). Each non-empty listing (`nba, nfl, epl, lal, bun, fl1`; `sea` and `ucl` were empty at capture time) contains at least one market with non-null `gameStartTime`, an event-level integer `gameId`, and a `sportsMarketType` in `{"moneyline", "spreads", "totals"}`. At least one listing file also contains a companion event (a slug with a suffix after the date) and a market whose `sportsMarketType` is `null`.
5. For both `events_nfl_p1.json`/`events_nfl_p2.json` and `events_epl_p1.json`/`events_epl_p2.json`, p1's `next_cursor` is a non-empty string equal to the `after_cursor` param of p2's request in the README. p2 has no `next_cursor` key (absent means last page).
6. The closed listing kept as a fixture (`closed_nba.json`, trimmed) has at least one market with `closed: true`.
7. No file contains the case-insensitive strings `authorization`, `cookie`, `set-cookie`, `api_key`, `apikey`, `secret` or `passphrase` as JSON keys.
8. Each file is at most 300 KB after trimming. `closed_nba.json` is about 3 MB raw, so it must be trimmed.
9. Every fact in section 4.2 has a value or `UNSETTLED` in the README.

### S3. discovery: config
Files: `src/polymake/discovery/config.py`, `tests/discovery/test_config.py`
Behaviour: frozen pydantic models `LeagueConfig(code: str, sport: Sport)` and `DiscoveryConfig`. No environment variables are read. Defaults:

| Field | Type | Default | Source |
|---|---|---|---|
| `leagues` | `tuple[LeagueConfig, ...]` | `nba`→NBA, `nfl`→NFL, `epl`, `lal`, `bun`, `sea`, `fl1`, `ucl`→SOCCER | OD1 |
| `market_types` | `frozenset[str]` | `{"moneyline", "spreads", "totals"}` | OD2, F-TYPE |
| `horizon` | `timedelta` | 7 d | OD3 |
| `watch_lead` | `timedelta` | 48 h | OD5 |
| `entry_lead` | `timedelta` | 12 h | OD5 |
| `poll_interval` | `timedelta` | 1 h | OD4 |
| `resolution_timeout` | `timedelta` | 7 d | OD7 |
| `rehydrate_lookback` | `timedelta` | 30 d | OD10 |
| `listing_end_slack` | `timedelta` | 1 d (`end_date_max = now + horizon + slack`) | 2.3 |
| `versions` | `tuple[Literal["v1", "v2"], ...]` | `("v1", "v2")` | OD9 |
| `page_limit` | `int` | 50 (used by the spike; the maximum is unsettled, F-PAGE) | F-PAGE |
| `max_pages` | `int` | 20 per league per poll | planner |
| `base_url` | `str` | `https://gamma-api.polymarket.com` | research note |
| `request_timeout` | `float` (s) | 10.0 | planner |

Acceptance criteria:
1. `DiscoveryConfig()` equals the defaults table above field by field, and `{l.code for l in leagues}` is exactly `{nba, nfl, epl, lal, bun, sea, fl1, ucl}` (no `uel`, no `mls`).
2. `entry_lead > watch_lead` raises. `watch_lead > horizon` raises. Any lead `<= 0` raises.
3. `poll_interval < 5s` raises (guard against hammering Gamma). `poll_interval = 1h` and `= 5s` are accepted.
4. Empty `leagues`, duplicate league codes, or a league with `sport=OTHER` raises. A custom config that adds `LeagueConfig("mls", SOCCER)` is accepted (leagues stay configurable).
5. Empty `versions` or a duplicate version raises. `versions=("v3",)` raises.
6. `page_limit < 1` or `max_pages < 1` raises. An empty `market_types` raises.
7. `rehydrate_lookback < horizon + resolution_timeout` raises, so a market cannot be forgotten while it is still live (R4).
8. `DiscoveryConfig.model_validate({...})` from a plain dict works (with `timedelta` from ISO 8601 duration strings such as `"PT1H"`), and the model is frozen.

### S4. discovery: Gamma parsing helpers (pure)
Files: `src/polymake/discovery/gamma_parse.py`, `tests/discovery/test_gamma_parse.py`
Behaviour: pure functions. JSON is parsed with stdlib `json.loads` (default float handling). Exact numbers are read only from string-typed fields.
- `parse_json_list(value) -> tuple[str, ...]` for the JSON-in-a-string fields `outcomes`, `outcomePrices` and `clobTokenIds`.
- `parse_kickoff(value) -> datetime | None`. It accepts **exactly** the F-K form `YYYY-MM-DD HH:MM:SS+00` (a space separator and a `+00` offset) and returns aware UTC.
- `parse_decimal_str(value) -> Decimal | None`.
- `parse_page(text) -> Page(items: tuple[Mapping, ...], next_cursor: str | None)` for the F-PAGE envelope.
- `parse_sports(text) -> Mapping[str, int]` (sport code to `primaryTagId`).
- `GammaParseError(ValueError)`.
Acceptance criteria:
1. `parse_json_list('["Yes", "No"]') == ("Yes", "No")` and `parse_json_list('["Saints", "Bengals"]') == ("Saints", "Bengals")`. `'[]'` gives `()`. A malformed string (`'["Yes",'`) or a non-string raises `GammaParseError`.
2. `parse_kickoff("2026-11-29 16:15:00+00") == datetime(2026, 11, 29, 16, 15, 0, tzinfo=UTC)`, and the result's `utcoffset()` is zero.
3. `parse_kickoff(None)` and `parse_kickoff("")` give `None`.
4. Each of these raises `GammaParseError`, because none is the observed form:
   - `"2026-11-29T16:15:00+00:00"`
   - `"2026-11-29 16:15:00+00:00"`
   - `"2026-11-29 16:15:00"` (naive)
   - `"2026-11-29 16:15:00Z"`
   - `"2026-11-29 16:15:00+01"`
   - `"2026-11-29 16:15+00"`
   - `"1795983220"`
5. Every `gameStartTime` value in every curated listing fixture parses without error (a sweep test over the fixtures).
6. `parse_decimal_str("186869.14618") == Decimal("186869.14618")` exactly. A float input, `None`, or `"abc"` gives `None`.
7. `parse_page(events_nfl_p1.json)` gives the file's events and a `next_cursor` equal to the `after_cursor` used for `events_nfl_p2.json`. `parse_page(events_nfl_p2.json).next_cursor is None` (the key is absent; `null` or `""` are treated the same). A body without an `events` key, or non-JSON input, raises `GammaParseError`.
8. `parse_sports(sports.json)` maps `nba` to `745`, `nfl` to `450` and `epl` to `306` (the values in the research note). If the fixture differs, the fixture wins and the researcher note is updated in S2.
9. All functions are pure: calling twice gives equal results, and input mappings are not mutated.

### S5. discovery: market mapper (pure)
Files: `src/polymake/discovery/mapping.py`, `tests/discovery/test_mapping.py`
Behaviour:
- `map_market(market, *, event, league: LeagueRef, cfg) -> MarketObservation | Rejected`.
- `extract_observations(event_items, *, league, cfg) -> ExtractResult(observations, rejected: Counter[str], warnings: Counter[str])`.
- **Main and companion events are mapped the same way.** Every event in a listing page (main events, and companions such as `-more-markets`, `-player-props`, `-total-corners`, `-exact-margin`) contributes its markets. The markets of one game are linked by the parent **event's** `gameId`, which main and companion events share (F-COMP, F-GID).
- A market is a game market only if `sportsMarketType` is a non-empty string. Otherwise it gets `Rejected("not_game_market")`; this covers the roughly 1,363 companion markets with a `null` type. It is in scope only if its type is in `cfg.market_types`.
- `MarketInfo` fields:
  - `market_id` is Gamma `id` as `str`; `condition_id` is `conditionId`
  - `slug`, `question`, and `event_slug` (the slug of the event the market came in: the companion's slug for companion markets)
  - `sport` and `league` come from the league the listing was for
  - `outcomes` zips `outcomes` with `clobTokenIds` by index
  - `game_start_at` comes from `gameStartTime` via S4. If the value is present but unparseable: `None`, `kickoff_unparseable=True`, and a warning `unparseable_kickoff`. The market is not rejected.
  - `liquidity` comes from the string `liquidity` (F-LIQ)
  - `accepting_orders` comes from `acceptingOrders`
  - `game_id` is `str(event["gameId"])` taken from the parent event (market-level `gameId` is almost always null), or `None` if the event has none
  - `sports_market_type` is copied verbatim
  - `protocol_version` comes from `version`
- `raw` follows OD11: `json.dumps(market, ensure_ascii=False, separators=(",", ":"))`, keeping key order.
Acceptance criteria:
1. For the first `moneyline` market in `events_nfl_p1.json`, every `MarketInfo` field equals the value read directly from the fixture dict (field-by-field comparison). In particular, `sport=NFL`, `league="nfl"`, the outcome names are the two team names in fixture order, and `protocol_version="v1"`.
2. For one soccer game in `events_epl_p1.json`, the `moneyline` markets of that game (same event `gameId`) give exactly 3 observations (home, draw, away), each with outcomes `("Yes", "No")` and two distinct tokens.
3. A market with `sportsMarketType: null` gives `Rejected("not_game_market")`. In the capture, null-typed markets appear only in non-game "leader" events with no `gameId` (e.g. `fantasy-football-2026-27-week-12-te-points-leader-ppr` in `events_nfl_p1.json`), never in game companions.
4. A real market with a type outside the main lines (e.g. `first_half_spreads` or a player prop, whichever the fixture has) gives `Rejected("market_type_excluded")` under the default config.
5. A `spreads` or `totals` market taken from a **companion** event in a listing fixture is accepted. Its `game_id` equals the main event's markets' `game_id`, and its `event_slug` is the companion slug.
6. A copy of a real game market with one token removed from `clobTokenIds` gives `Rejected("outcome_token_mismatch")`. A copy with `conditionId` removed, or with `clobTokenIds = "[]"`, gives `Rejected("missing_field")`.
7. A copy with `gameStartTime` set to `"2026-11-29T16:15:00Z"` is accepted with `game_start_at=None` and `kickoff_unparseable=True`, and `warnings["unparseable_kickoff"] == 1`.
8. `json.loads(obs.raw)` equals the original market dict, and its key order is the same.
9. `closed`, `archived`, `active` and `uma_resolution_status` are copied. `outcome_prices` is the Decimal tuple from `outcomePrices`, or `None` if that field is missing or malformed.
10. `extract_observations` over a list where the same market `id` appears in two events gives one observation (the first).
11. Accepted plus rejected counts equal the number of distinct markets in the input.
12. Pure: same input twice gives equal output. Input dicts are not mutated.

### S6. discovery: resolution derivation (pure)
Files: `src/polymake/discovery/resolution.py`, `tests/discovery/test_resolution.py`
Behaviour: `derive_resolution(obs: MarketObservation) -> Final | Pending | NotClosed` (OD7).
- If not `closed` and not `archived`, the result is `NotClosed`.
- `Final(NORMAL)` only when exactly one outcome price equals `1` (Decimal comparison) and every other price equals `0`. The winner is the token at that index.
- `FIFTY_FIFTY` is returned only for the representation recorded in F-50. While F-50 is `UNSETTLED`, nothing maps to `FIFTY_FIFTY`.
- Everything else is `Pending`.
Synthetic observations here are copies of a real closed market from `closed_nba.json` with only `outcomePrices`, `closed` or `archived` changed.
Acceptance criteria:
1. `closed=false, archived=false` gives `NotClosed`, whatever the prices.
2. `closed=true`, prices `["1","0"]` gives `Final(NORMAL, token[0], outcome[0])`. `["0","1"]` gives the index-1 token. A 3-outcome `["0","0","1"]` gives the index-2 token.
3. `["1.000","0.000"]` counts as final (Decimal equality).
4. `["0.97","0.03"]` gives `Pending`. `["1","1"]` gives `Pending`, never `NORMAL`.
5. `["0.5","0.5"]` gives `Pending` while F-50 is `UNSETTLED`. Once settled, the F-50 representation gives `Final(FIFTY_FIFTY, None, None)` (xfail until then).
6. Missing or malformed `outcomePrices` with `closed=true` gives `Pending`.
7. For each closed market kept in `closed_nba.json` whose prices are one `1` and the rest `0` (per F-RES), the result is `Final(NORMAL)`, with the winner being the token at the index of the `1`.
8. ~~Status-gated finality~~ **Omitted by OD14 (C):** final 1/0 prices give `Final(NORMAL)` whatever `umaResolutionStatus` says. A `resolved` market with prices that are not 1/0 gives `Pending` (F-50, run 2).

### S7. discovery: time-window target state (pure)
Files: `src/polymake/discovery/lifecycle.py`, `tests/discovery/test_target_state.py`
Behaviour: `target_state(*, current: LifecycleState | None, kickoff: datetime | None, now: datetime, cfg) -> LifecycleState` (OD5, OD6). Resolution is not handled here.
- `RESOLVED` stays `RESOLVED`, and `IN_PLAY` stays `IN_PLAY` (no backward moves).
- If `kickoff` is known:
  - `now >= kickoff` gives `IN_PLAY`
  - else `now >= kickoff - E` gives `ENTRY_WINDOW`
  - else `now >= kickoff - W` gives `WATCHING`
  - else `DISCOVERED`
- If `kickoff` is unknown: `ENTRY_WINDOW` becomes `WATCHING`. `WATCHING` and `DISCOVERED` stay as they are. `None` (a new market) gives `DISCOVERED`.
Acceptance criteria (W = 48h, E = 12h, now = T0):
1. `kickoff=T0+49h` gives `DISCOVERED`. `T0+48h` gives `WATCHING` (inclusive boundary). `T0+48h+1µs` gives `DISCOVERED`.
2. `kickoff=T0+12h` gives `ENTRY_WINDOW`. `T0+12h+1µs` gives `WATCHING`.
3. `kickoff=T0` gives `IN_PLAY`. `T0+1µs` gives `ENTRY_WINDOW`. `T0-3h` gives `IN_PLAY`.
4. `kickoff=None` with current `None`, `DISCOVERED`, `WATCHING`, `ENTRY_WINDOW`, `IN_PLAY` gives, in order, `DISCOVERED`, `DISCOVERED`, `WATCHING`, `WATCHING`, `IN_PLAY`.
5. current `IN_PLAY` with `kickoff=T0+5h` gives `IN_PLAY`.
6. current `ENTRY_WINDOW` with `kickoff=T0+30h` gives `WATCHING`. With `T0+100h` it gives `DISCOVERED`.
7. current `RESOLVED` gives `RESOLVED` for any kickoff.
8. A non-UTC aware `now` gives the same answer as the equivalent UTC `now`.

### S8. discovery: lifecycle step (pure)
Files: `src/polymake/discovery/lifecycle.py`, `tests/discovery/test_lifecycle_step.py`
Behaviour: `step(track: Track | None, obs: MarketObservation | None, *, now, cfg) -> StepResult(track: Track | None, outputs: tuple[DiscoveredOut | TransitionOut, ...], warnings: tuple[str, ...])`.

**New market (`track is None`, `obs` given):**
- It is not discovered (no outputs) if `obs` is closed or archived, or if its kickoff is known and later than `now + H`.
- Otherwise the outputs are, in order:
  - `DiscoveredOut`
  - `TransitionOut(None→DISCOVERED, reason="first_seen", accepting_orders=obs value, new_game_start_at=kickoff)`
  - if the target state is not `DISCOVERED`, `TransitionOut(DISCOVERED→target, reason="time_window"` or `"kickoff_time")`

**Tracked market:**
- First compare the observed kickoff (by instant) and `accepting_orders` with the track.
- Then compute resolution (S6) and the target state (S7).
- At most **one** `TransitionOut` per step. It carries:
  - previous/new game start, iff the kickoff changed
  - on a state change, the current `accepting_orders`; on a same-state event, `accepting_orders` only iff it changed
- Resolution (OD7):
  - `Final` gives `→RESOLVED` with the kind and winner, and `accepting_orders=False` (L7).
  - `Pending` on the first closed observation gives a same-state update with `accepting_orders=False`, `reason="closed_pending_resolution"`, and sets `closed_since=now`.
  - `Pending` at `now >= closed_since + R` gives `→RESOLVED(UNKNOWN, reason="resolution_timeout")`.
  - `archived` with a non-final result gives `→RESOLVED(UNKNOWN, reason="archived")`.
- `obs=None` (the market was not seen this time, or this is a clock-only evaluation, S13) applies only clock-driven changes. Kickoff and `accepting_orders` are never inferred from absence.
- An observation with `kickoff_unparseable=True` on a track that has a known kickoff does **not** count as "kickoff unknown". The track keeps its kickoff and a warning `unparseable_kickoff` is returned, so a format change at Gamma cannot demote markets wholesale.
- If a tracked market's outcome tokens differ from the observed ones, there is no output and a warning `identity_conflict`.
- A `RESOLVED` track never produces outputs.

Acceptance criteria (W = 48h, E = 12h, H = 7d, R = 7d; observations come from a factory that copies a real mapped observation and overrides fields):
1. New obs, `kickoff=T0+24h`, `accepting_orders=True`, now T0. Outputs: `[DiscoveredOut, None→DISCOVERED (accepting True, new_game_start_at=T0+24h), DISCOVERED→WATCHING]`. Track state is `WATCHING`.
2. The same obs again at the same `now` gives no outputs, and the track is unchanged (idempotent).
3. The same obs at `now=T0+12h` gives `[WATCHING→ENTRY_WINDOW]`. A further identical call gives nothing.
4. New obs with `kickoff=T0+7d+1s` gives no outputs and `track None`. With `kickoff=None` it gives `[DiscoveredOut, None→DISCOVERED]`, and the state stays `DISCOVERED` on later steps until a kickoff appears.
5. New obs that is already closed gives no outputs.
6. New obs with `kickoff=T0-10min` gives `[DiscoveredOut, None→DISCOVERED, DISCOVERED→IN_PLAY]`.
7. Tracked `WATCHING`, kickoff moves `T0+24h` to `T0+26h`: `[WATCHING→WATCHING, previous=T0+24h, new=T0+26h, accepting_orders=None, reason="kickoff_changed"]`.
8. Tracked `ENTRY_WINDOW` (kickoff `T0+6h`), kickoff moves to `T0+30h`: one event, `ENTRY_WINDOW→WATCHING` with previous/new.
9. Tracked `WATCHING` (kickoff `T0+24h`), kickoff moves to `T0-1min`: one event, `WATCHING→IN_PLAY` with previous/new.
10. Tracked `ENTRY_WINDOW`, the observed `gameStartTime` becomes `null`: `[ENTRY_WINDOW→WATCHING, previous=K, new=None, reason="kickoff_unknown"]`. Tracked `WATCHING`, kickoff becomes `null`: a same-state event with previous=K, new=None. Afterwards, while the kickoff is unknown, no step outputs `ENTRY_WINDOW`.
11. Tracked `ENTRY_WINDOW` with kickoff K, obs with `kickoff_unparseable=True`: no outputs, the track keeps K, and `warnings == ("unparseable_kickoff",)`.
12. Tracked `IN_PLAY`, kickoff moves to `T0+2h`: a same-state `IN_PLAY` event with previous/new. The state stays `IN_PLAY`.
13. Tracked `ENTRY_WINDOW`, `accepting_orders` goes `True` to `False` (not closed): `[same-state, accepting_orders=False, reason="suspended"]`. Back to `True`: `[same-state, accepting_orders=True, reason="resumed"]`.
14. Kickoff change and `accepting_orders` change in the same step, with the state unchanged: one same-state event carrying both.
15. `obs=None`, track `ENTRY_WINDOW` with kickoff `T0`, now `T0`: `[ENTRY_WINDOW→IN_PLAY, reason="kickoff_time"]`, with no kickoff or `accepting_orders` change. `obs=None` with no boundary crossed gives nothing.
16. Tracked `IN_PLAY`, obs `closed` with prices `["1","0"]`: `[IN_PLAY→RESOLVED, NORMAL, winner token[0], accepting_orders=False]`.
17. Tracked `IN_PLAY`, obs `closed` with Pending prices at T1: `[same-state, accepting_orders=False, reason="closed_pending_resolution"]`, and `closed_since=T1`. The same obs at T2 gives nothing. Final prices at T3 give `IN_PLAY→RESOLVED NORMAL`.
18. As 17 but still Pending at `T1+7d`: `IN_PLAY→RESOLVED`, `UNKNOWN`, `reason="resolution_timeout"`. At `T1+7d-1µs`, nothing. With `obs=None` at `T1+7d`, the same timeout transition fires.
19. Tracked `WATCHING`, obs closed and Pending: a same-state `accepting_orders=False` update. Later final prices give `WATCHING→RESOLVED`.
20. Tracked any state, obs `archived=true`, prices not final: `→RESOLVED`, `UNKNOWN`, `reason="archived"`.
21. Every `RESOLVED` output has `accepting_orders=False`, even when the obs says `acceptingOrders: true` (L7).
22. A `RESOLVED` track with any obs, or with `obs=None`, gives no outputs.
23. Tracked market whose obs has different token ids: no outputs, the track is unchanged, and `warnings == ("identity_conflict",)`.
24. Every `TransitionOut` produced in criteria 1 to 21 builds a valid `LifecyclePayload` (L1 to L7).

### S9. discovery: event builder (pure apart from the clock)
Files: `src/polymake/discovery/emit.py`, `tests/discovery/test_emit.py`
Behaviour: `build_events(outputs, *, track_before: Track | None, obs: MarketObservation | None, clock: Clock) -> tuple[EventBase, ...]`.
- `DiscoveredOut` becomes `MarketDiscovered`. `TransitionOut` becomes `MarketLifecycleChanged`.
- `source=Component.DISCOVERY` and `ts=clock.now()` for each event. `event_id` is a fresh `uuid4`.
- `causation_id` is the previous event's `event_id` for the same market: within the batch, or `track_before.last_event_id` for the first event.
- `raw` is `obs.raw` for outputs caused by an observation, and `None` for clock-driven outputs (OD11).
Acceptance criteria:
1. With `StepClock(T0)`, the three outputs of S8 criterion 1 give `[MarketDiscovered, MarketLifecycleChanged, MarketLifecycleChanged]` with `ts` `T0`, `T0+1µs`, `T0+2µs`, all `source=DISCOVERY`.
2. Event 2's `causation_id` is event 1's `event_id`, and event 3's is event 2's. With `track_before.last_event_id = U`, the first event's `causation_id` is `U`.
3. `MarketDiscovered.payload.raw == obs.raw` and `payload.market == DiscoveredOut.info`.
4. A clock-driven transition (S8 criterion 15) has `raw is None`. An observation-driven one has `raw == obs.raw`.
5. Every built event satisfies `parse_event(dump_event(e)) == e`.
6. Two calls with identical inputs give events with different `event_id`s.

### S10. discovery: rehydrate state from past events (pure)
Files: `src/polymake/discovery/rehydrate.py`, `tests/discovery/test_rehydrate.py`
Behaviour: `rehydrate(events: Iterable[EventBase]) -> tuple[DiscoveryState, RehydrateReport]` folds events in input order (OD10).
- `MarketDiscovered` creates a track from its `MarketInfo`.
- `MarketLifecycleChanged` updates the track:
  - `state` becomes `to_state`
  - the kickoff becomes `new_game_start_at` when the event carries a kickoff change (including to `None`) or is the first `DISCOVERED` event
  - `accepting_orders` is updated when it is not `None`
  - `closed_since` is set to the event `ts` on `reason="closed_pending_resolution"`
  - `last_event_id` is set to the event's `event_id`
- Other event types are ignored. A lifecycle event for an unknown market is counted in `report.orphans` and ignored.
Acceptance criteria:
1. Folding the events produced by S8 criteria 1 and 7 (through S9) gives a track equal to the one `step` returned.
2. For every S8 scenario (1, 3, 7 to 10, 12 to 20), rehydrating the produced events and then calling `step` with the same last obs and `now` gives no outputs. This is restart idempotency.
3. A `closed_pending_resolution` event at T1 gives `closed_since == T1`. A later `step` at `T1+7d` with Pending gives `RESOLVED UNKNOWN`, so the timeout survives a restart.
4. A `RESOLVED` track stays `RESOLVED`, and later steps give nothing.
5. A lifecycle event whose market has no `MarketDiscovered` in the input gives `report.orphans == 1` and no track.
6. Book and trade events in the input are ignored.
7. Folding `tests/fixtures/events/phase1_sample_stream.jsonl` gives one track, `m1`, in `RESOLVED`.

### S11. discovery: Gamma HTTP client
Files: `src/polymake/discovery/gamma_client.py`, `tests/discovery/test_gamma_client.py`
Behaviour: `HttpGammaClient(cfg, *, transport: httpx.AsyncBaseTransport | None = None, sleep=asyncio.sleep)` implements `GammaSource` with `httpx.AsyncClient`.
- `list_events` sends `tag_id`, `closed=false`, `limit=cfg.page_limit`, one `version=` param per entry in `cfg.versions`, `end_date_max` (ISO 8601 UTC with `Z`, as the spike sent it) when given, and `after_cursor` when given. It never sends `offset`.
- `get_markets` sends `closed=any` with 1 to 100 market ids in one request, using the id parameter syntax from F-ID. 0 ids, or more than 100, raises `ValueError` before any request.
- Retries on transport errors, 429 and 5xx: 3 tries, waiting 0.5 s then 1 s through the injected `sleep`. Any other 4xx raises `GammaError` at once.
- Generic `User-Agent: polymake/<version>`. No auth headers, no cookies, no environment reads.
- Tests use `httpx.MockTransport` (no sockets).
Acceptance criteria:
1. `get_sports()` requests `GET {base_url}/sports` and returns `GammaResponse` with the body text verbatim, status 200 and the full URL.
2. `list_events(tag_id=450, after_cursor=None, end_date_max=datetime(2026,12,7,20,0,tzinfo=UTC))` with the default config sends exactly this query (multiset equality): `tag_id=450`, `closed=false`, `limit=50`, `version=v1`, `version=v2`, `end_date_max=2026-12-07T20:00:00Z`. It sends no `offset` and no `after_cursor`. With `after_cursor=<the opaque cursor from events_nfl_p1.json>`, that string is sent unchanged as `after_cursor`.
3. `get_markets` with 100 ids makes one request carrying all 100 ids and `closed=any`. With 101 ids, or 0, it raises `ValueError` and makes no request. (xfail until F-ID is settled.)
4. A 503 then a 200 returns the 200 body, and `sleep` is called once with `0.5`. A 429 then a 200 behaves the same way.
5. Three 503s raise `GammaError`, and `sleep` calls are `[0.5, 1.0]`.
6. A 422 raises `GammaError` after one request. The message contains `422` and at most 500 characters of the body.
7. An `httpx.ConnectError` raised by the mock transport is retried like a 5xx.
8. Every request has a `User-Agent` starting `polymake/`, and none has `Authorization` or `Cookie` headers.
9. `request_timeout` from config is applied to the client.
10. A `@pytest.mark.live` test fetches `/sports` once and checks it parses with `parse_sports`. It is excluded by default (hard rule 3).

### S12. discovery: poller tick
Files: `src/polymake/discovery/service.py`, `tests/discovery/test_service_tick.py`
Behaviour: `DiscoveryService(source: GammaSource, bus: EventBus, clock: Clock, cfg, *, state: DiscoveryState | None = None)` with two entry points:
- **`async poll() -> TickReport`, the Gamma poll.** In order:
  1. On the first poll, or after a failed `/sports` fetch, resolve the configured leagues through `get_sports`. If a configured code is missing from `/sports`, raise `DiscoveryConfigError` before any publish.
  2. For each league, page through `list_events(tag_id, after_cursor, end_date_max=now + horizon + listing_end_slack)` until `next_cursor is None` or `max_pages` is reached.
  3. Map every event in every page (main and companion) with S5.
  4. Re-fetch tracked, non-resolved markets not seen in this poll with `get_markets`, in batches of 100.
  5. Read `now = clock.now()` once and call `step` for every market. Markets are ordered by (`game_start_at`, `market_id`), with unknown kickoffs last.
  6. Build and publish the events one at a time. A market's track is committed only after its events were all published.
  A failure for one league is reported and does not stop the others. For markets in a failed league, `step` gets `obs=None`.
- **`async evaluate() -> TickReport`, the clock-only pass.** It calls `step(track, None, now=clock.now())` for every non-resolved track and publishes the results. It makes **no** `GammaSource` calls.
`TickReport` fields: `markets_seen`, `rejected` by reason, `warnings` by name (including `unparseable_kickoff` and `identity_conflict`), `events_published`, `errors`, `truncated`, `gamma_calls`.
Tests use `ScriptedGammaSource` over S2 fixtures, `FixedClock`, and a fake bus that records published events.
Acceptance criteria:
1. First poll over `sports.json` and the curated listing pages for all eight leagues: `get_sports` is called once. Exactly one `MarketDiscovered` is published per in-scope market in the fixtures (count computed by the test from the fixtures and the default `cfg` and `now`), and each is followed by its lifecycle events, in S8 order.
2. Companion main-line markets in the listing fixtures are among those discovered (count of discovered markets whose `event_slug` is a companion slug is greater than 0), and `list_events` is the only listing call. There is no per-game call.
3. A second poll with the same responses and the same `now` publishes nothing, and `get_sports` is not called again.
4. A config with a league code missing from `sports.json` raises `DiscoveryConfigError` on the first poll, and nothing is published.
5. Two-page listings: for NFL (`events_nfl_p1.json`, `events_nfl_p2.json`) and EPL (`events_epl_p1.json`, `events_epl_p2.json`), both pages are requested, the second with p1's `next_cursor` as `after_cursor`. For EPL, in-scope markets from both pages are discovered. NFL p2 holds only `first_touchdowns` markets in the capture, so under the default config nothing from it is discovered. Assert that its markets are rejected as `market_type_excluded`, which proves the page was read.
6. `max_pages=1` with the two-page EPL listing (NFL p2 has no in-scope markets): `report.truncated is True`, a WARNING is logged, and tracked EPL markets that were only on page 2 (for example `epl-tot-ful-2026-12-03` and its `-more-markets` companion) are re-fetched with `get_markets`, so they are not treated as missing.
7. A tracked market missing from the listing whose re-fetch shows it closed with final prices: a `→RESOLVED NORMAL` event is published (F-ID settled by spike run 2).
8. With 150 tracked markets missing from the listing, `get_markets` is called twice, with 100 and 50 ids.
9. `GammaError` on the NBA listing, with NFL fine: NFL is processed, `report.errors` has one entry, and tracked NBA markets get only clock-driven transitions.
10. `GammaError` on `get_sports` on the first poll: no Gamma-driven event is published, `report.errors` has one entry, and the next poll calls `get_sports` again. With tracked markets in state, only their clock-driven transitions are published (OD17).
11. A fake bus that raises `BusClosedError` on the second publish: `poll` raises `BusClosedError`, and the state holds the first event's market only up to that event. A later poll on a working bus publishes nothing already published and brings the market to its correct state. If only `market.discovered` was published, the market's `first_seen` lifecycle event is not published later, and the next transition comes from `discovered` (OD16).
12. Published events for a market come out in `step` order, and markets come out in the documented order.
13. `evaluate()` with the clock moved past a tracked market's `kickoff - E` publishes only that market's `WATCHING→ENTRY_WINDOW` event, and `report.gamma_calls == 0`.
14. Every `end_date_max` sent equals `clock.now() + horizon + listing_end_slack`.

### S13. discovery: run loop, wake-up scheduling and stop
Files: `src/polymake/discovery/service.py`, `src/polymake/discovery/schedule.py`, `tests/discovery/test_service_run.py`, `tests/discovery/test_schedule.py`
Behaviour: OD4 gives an hourly poll, and time-based transitions still fire exactly on time **without extra Gamma polls**.
- `next_boundary(state, *, now, cfg) -> datetime | None` (pure) is the earliest future time boundary of any non-resolved track: `kickoff - W`, `kickoff - E`, `kickoff`, and `closed_since + R`. An overdue boundary counts as `now`.
- `async run(*, sleep=asyncio.sleep)` loops:
  1. `poll()` at start-up.
  2. Then repeatedly wake at `min(next_poll_at, next_boundary)`.
  3. If the wake is a poll time (`now >= next_poll_at`), it calls `poll()` and sets `next_poll_at = now + P`. Otherwise it calls `evaluate()` only.
- There is no fast, adaptive or per-market polling. Gamma is listed at most once per `poll_interval`.
- `async stop()` is idempotent. It makes `run` return after the current poll or evaluation, without waiting out the sleep.
- Exceptions:
  - `BusClosedError` ends `run` cleanly (CF6, CF11).
  - `DiscoveryConfigError` propagates.
  - Any other exception is logged at ERROR on `polymake.discovery`, and the loop continues at the next scheduled wake.
Acceptance criteria (P = 1h):
1. `next_boundary` with no tracks is `None`, and the loop then sleeps until `next_poll_at`.
2. With a `WATCHING` track whose `kickoff - E` is `now + 10min`, `next_boundary` is `now + 10min`. An overdue boundary gives `now`. A `RESOLVED` track contributes nothing. A `closed_since + R` boundary is included.
3. With a fake `sleep` that advances a `FixedClock` by the requested time:
   - one track with `kickoff - E = T0 + 10min`
   - `run` started at T0 and stopped once the clock reaches `T0 + 2h`
   The calls are, in order:
   - `poll` at T0
   - `evaluate` at T0+10min, which publishes `WATCHING→ENTRY_WINDOW` at exactly T0+10min
   - `poll` at T0+1h
   - `poll` at T0+2h
   `GammaSource` listing calls happen only inside the three polls.
4. A kickoff boundary at `T0 + 1h + 30s`, between polls, produces `ENTRY_WINDOW→IN_PLAY` with event `ts == T0 + 1h + 30s` from `evaluate()`, not from a poll.
5. Over a simulated 24 h with tracks whose boundaries fall at many times, `get_sports` plus `list_events` first-page calls happen at most 25 times (one per hour plus start-up), whatever the number of boundaries.
6. A `poll` that raises `RuntimeError` once: ERROR is logged, and the loop continues with the next scheduled wake.
7. `poll` or `evaluate` raising `BusClosedError`: `run` returns with no error.
8. `stop()` before `run()`: `run` returns without polling. Calling `stop()` twice raises nothing.
9. `stop()` called while `run` is in a long sleep: `run` returns within one event-loop turn (checked with `asyncio.wait_for(..., timeout=1)` as a hang guard). Nothing is published after `stop()` returns.

### S14. (dropped)
Companion "more markets" events are returned by the league tag listing (F-COMP), so S5 and S12 already cover them and no per-game fetch exists. The step number is kept so references stay stable.

### S15. integration: discovery through the real bus, recorder and SQLite store (tests only)
Files: `tests/integration/test_discovery_record.py`
Behaviour: wires `DiscoveryService` (with `ScriptedGammaSource`), `InProcessBus`, `Recorder` and `SqliteEventStore` in `tmp_path`, following CF6/CF11. The only wiring is in the test.
Acceptance criteria:
1. One poll over the S2 fixtures, then shutdown in CF6 order (`service.stop()`, `bus.close(drain=True)`, `recorder.stop()`, `store.close()`). The store's `market.discovered` count equals the in-scope market count, and every lifecycle event in the store passes `parse_event`.
2. Restart: reopen the store, call `rehydrate` on `store.replay(types=[MarketDiscovered, MarketLifecycleChanged])`, start a new bus, recorder and service with the same fixtures and the same `now`, and poll. Nothing is published, and `last_seq()` is unchanged.
3. Restart with the clock moved past a WATCHING market's `kickoff - E`, then `evaluate()`: the events added are exactly what a clock-only `step(track, None, now=later)` gives for the rehydrated tracks, and no Gamma call is made. Those events include `WATCHING→ENTRY_WINDOW` for every WATCHING market whose `kickoff - E` has passed (the market's companions share its kickoff), plus any other boundary that was due by then. Each new event chains its `causation_id` from that market's last stored event. (Clarified 2026-11-30 during S15. With the real fixtures, "only that market's event" cannot hold, because companions share a kickoff and earlier in-play boundaries fall first.)
4. `duplicate_conflicts == 0` throughout.

---

## 4. Fixtures needed

All Gamma fixtures are real responses from spike run `20261129T201328Z` (D7), curated in S2. Synthetic variants are built in test code by copying a real fixture dict and overriding named fields. They are never written as new fixture files, and never use a format the facts do not show. Lifecycle-only tests (S7 to S10, S13) use synthetic domain values and need no Gamma files.

### 4.1 Files (`tests/fixtures/gamma/`, curated from `data/spike/20261129T201328Z/gamma/`)

| Curated file | Spike file and request (`manifest.json`) | Used by |
|---|---|---|
| `sports.json` | `sports.json`, `GET /sports` (may be trimmed to the eight configured rows plus one unconfigured row) | S4, S11, S12 |
| `sports_market_types.json` | `sports_market_types.json`, `GET /sports/market-types` | S2 (F-TYPE) |
| `events_nba_p1.json` | `events_nba_p1.json`, `/events/keyset?tag_id=745&closed=false&limit=50&end_date_min=…&end_date_max=…` | S5, S12 |
| `events_nfl_p1.json`, `events_nfl_p2.json` | same for `tag_id=450`; p2 uses p1's `after_cursor` (two-page listing) | S4, S5, S11, S12 |
| `events_epl_p1.json`, `events_epl_p2.json` | same for EPL (two-page listing) | S5 (3-way moneyline), S12 |
| `events_lal_p1.json`, `events_bun_p1.json`, `events_sea_p1.json`, `events_fl1_p1.json`, `events_ucl_p1.json` | same per league | S12 (all configured leagues), S4 kickoff sweep |
| `event_<slug>.json` (e.g. `event_nfl-no-cin-2026-11-29.json`, `event_bun-dor-b04-2026-11-29-more-markets.json`) | `/events/slug/<slug>` | S2 cross-check that companions in the listing match the per-slug body; not used by service code |
| `companions_<slug>.json` (e.g. `companions_nfl-no-cin-2026-11-29.json`) | `/events/keyset?game_id=<gameId>&limit=50` | S2 evidence for F-COMP (the listing already holds the same companion events); not used by service code |
| `closed_nba.json` (trimmed), and optionally `closed_nfl.json` / `closed_epl.json` | `/events/keyset?tag_id=…&closed=true&limit=10&end_date_min=…&end_date_max=…` | S6, S8 factories (F-RES) |

Not curated: `events_mls_p1.json`, `events_uel_p1.json` and their `event_*` / `companions_*` files (OD1 excludes those leagues), and `ws.jsonl` / `samples.json` (for the market-data plan).

**Spike run 2 checklist** (the facts the first run could not settle; for the operator's `scripts/spike_capture.py`):
- `GET /markets/keyset` with an id filter and `closed=any` for a few open and a few closed game markets, plus one request with 101 ids (F-ID).
- A league listing with `version=v2` only (F-V2).
- The same handful of NBA, NFL and EPL game markets re-captured hourly from about 3 h before kickoff until after settlement (F-AO, F-RES pending state, kickoff changes).
- `polymarket-researcher` looks for a historical 50-50 sports market (F-50) and a postponed game (F-PP).

### 4.2 Facts

| Id | Fact | Status |
|---|---|---|
| F-K | `gameStartTime` is `"YYYY-MM-DD HH:MM:SS+00"`, e.g. `"2026-11-29 16:15:00+00"`: a space separator and a `+00` offset (not `+00:00`). | **settled** (2026-11-29). Whether every game market has one: S2 sweep |
| F-PAGE | The keyset envelope is `{"events": [...], "next_cursor": <opaque string>}`. On the last page the `next_cursor` key is **absent** (corrected in S2, 2026-11-29). Parsers treat absent, `null` and `""` as "no more pages". The `game_id` companion responses have no `next_cursor` either. `after_cursor` takes `next_cursor` back. An empty listing is `{"events":[]}`. Multi-page listings exist (NFL, EPL). `limit=50` works; the maximum `limit` is unknown. | **settled**, except the maximum `limit` (run 2 / researcher) |
| F-TYPE | `sportsMarketType` takes about 70 values (e.g. `moneyline`, `spreads`, `totals`, `first_half_spreads`, `q1_totals`, player props, `soccer_exact_score`). About 1,363 companion markets have it `null`. The OD2 main lines are exactly `moneyline`, `spreads`, `totals`. | **settled** |
| F-GID | `gameId` is on the **event**, as a JSON integer (161 events), and is shared by a game's main and companion events. Market-level `gameId` is null on 14,362 of 14,365 markets. 46 events have no `gameId`, mostly `-total-corners` props. (Corrected 2026-11-29 after rechecking the capture; the first revision said "market-level string".) | **settled** |
| F-OUT | NFL/NBA moneylines have team-name outcomes (e.g. `["Saints","Bengals"]`). Soccer moneylines are three separate Yes/No markets (home, draw, away). | **settled** |
| F-COMP | Companion events (slug suffix after the date: `-more-markets`, `-player-props`, `-total-corners`, `-exact-margin`) are returned by the league tag listing as separate events. Main-line markets are mostly in the main event (spreads 707 main / 160 companion; totals 536 / 144; moneyline 104 / 0), so some spreads and totals exist only in companions. They are linked by `gameId`. | **settled**; S14 dropped |
| F-V2 | Every market seen (14,365) is `version: "v1"`. The capture never passed `version=v2`, so whether v2 sports markets exist is unknown. | **unsettled** (run 2) |
| F-VOL | Within 96 h there are about 1,629 open main-line markets; NFL has about 56 per game and soccer a median of 11 per game. | **settled**; see CF12 |
| F-LIQ | Whether `liquidity` is a string on game markets. | S2 (read from the listings) |
| F-RES | In a closed game market: `closed`, `umaResolutionStatus(es)`, `outcomePrices`, `acceptingOrders`; whether markets in `closed=true` listings are already settled. | S2 for settled markets (`closed_*.json`); the pending state needs run 2 |
| F-ENDDATE | How an event's `endDate` relates to its markets' `gameStartTime` (to confirm `listing_end_slack = 1d` is enough). | S2 (compare in the listings) |
| F-50 | How a 50-50 resolution appears. | **unsettled** (researcher) |
| F-PP | How a postponement appears. | **unsettled** (researcher / run 2) |
| F-AO | How `acceptingOrders` and `gameStartTime` behave around kickoff. | **unsettled** (run 2) |
| F-ID | `GET /markets/keyset` with a **repeated** `id=` (a comma list gives 422), `closed=any` and `limit` equal to the number of ids returns `{"markets": [...]}`, open and closed alike, sorted by id. Without `closed=any`, closed markets are silently omitted. Unknown ids are silently omitted. More than 100 ids gives 422. `next_cursor` appears only when the ids exceed `limit`. Each market carries its parent event as `events[0]` (integer `gameId`, `slug`). Closed markets carry their final `outcomePrices` and `umaResolutionStatus`. | **settled** (spike run 2, `run2-gamma-id-20261201T015841Z`) |

WebSocket facts from the same run, for the market-data plan only:
- `price_change.size` is the absolute new level size, and `"0"` removes the level. This answers foundation Q6 and confirms A5.
- Unprompted mid-stream `book` snapshots are common (1,704 in 15 minutes).
- Levels are sent worst-first: bids ascending, asks descending.

---

## 5. Risks and open questions

### 5.1 Questions for `polymarket-researcher`
None of these block plan approval. Criteria that depend on them are xfail until they are answered.
- **RQ1 (F-K), mostly answered.** The format is settled. Is `gameStartTime` present on every game market, and is the offset ever other than `+00`? S2 sweeps the capture; a change shows up as `unparseable_kickoff` warnings (R10).
- **RQ2 (F-PAGE), mostly answered.** What is the maximum `limit`? Do keyset endpoints share the `/events` and `/markets` rate-limit buckets? With hourly polling this is low risk.
- **RQ3, answered for listing; one detail open.** League tag listings return game and companion events. Open: the semantics of `end_date_max` relative to `gameStartTime` (F-ENDDATE).
- **RQ4 to RQ5: answered** (F-TYPE, F-OUT, F-GID).
- **RQ6 (F-RES, F-50).** How long between `closed=true` and settlement for game markets? What values does `umaResolutionStatus` take? Does `resolution_status` apply to v1? How does 50-50 show in `outcomePrices`?
- **RQ7 (F-PP).** How are postponed or cancelled games represented: `gameStartTime` nulled, moved, or the market closed and replaced?
- **RQ8 (F-AO).** Does `acceptingOrders` flip at kickoff (`clearBookOnStart`)?
- **RQ9 (F-V2).** Are sports markets ever v2? Do v2 tokens use the same CLOB WebSocket?
- **RQ10 (F-ID).** The by-id fetch with `closed=any`: parameter syntax, envelope, the 100-value limit, and the behaviour for deleted or archived markets.
- **OD12 follow-up.** Polymarket US API research is under way in parallel. If US sports coverage differs from International, OD1 and OD2 are revisited (outside this plan).

### 5.2 Engineering risks
- **R1, stale kickoff.** With OD6 A and hourly polling (OD4), a game moved earlier is marked `in_play` up to an hour late. A game postponed without a Gamma update is marked `in_play` at the old time and stays there (no backward moves). The operator accepted this (OD4). CF10 leaves room for an observed start signal.
- **R2, early starts.** The book may be cleared before discovery's `in_play`. This is a watcher concern (Phase 4).
- **R3, closed but never settled.** With OD7 B, a market stuck in `closed_pending_resolution` becomes `RESOLVED UNKNOWN` after 7 days. If settlement takes longer, the winner is lost. The timeout is config.
- **R4, rehydrate lookback.** A market discovered longer ago than 30 days and still open would be re-discovered after a restart (CF9). S3 criterion 7 keeps the lookback at least horizon plus timeout (14 d).
- **R5, listing truncation or gaps.** A truncated or failed listing must never read as "the market vanished". S12 re-fetches by id (pending F-ID), and `obs=None` never infers attribute changes. Until F-ID is settled, a tracked market that leaves the listing gets only clock-driven transitions and its resolution is not seen. This is the main reason spike run 2 matters.
- **R6, identity changes.** If Gamma ever changes a market's tokens or outcomes, discovery logs `identity_conflict` and publishes nothing. A human must investigate.
- **R7, contract churn.** S1 changes a merged contract. The market-data plan must be written against the post-S1 `MarketInfo`.
- **R8, raw fidelity.** With OD11 A, `raw` is a faithful re-serialisation, not byte-exact. If byte-exact raw is later required, only S5 changes.
- **R9, no discovery health event.** Gamma poll failures are only logged and reported in `TickReport`, not recorded in the store. A later plan can add an event type if replay needs it.
- **R10, strict kickoff format.** `parse_kickoff` accepts only the observed `+00` form. If Gamma changes the format:
  - new markets are discovered with an unknown kickoff and stay `discovered`
  - tracked markets keep their last kickoff (S8 criterion 11)
  - `unparseable_kickoff` warnings make the change visible
  It fails safe, but it needs a code change.
- **R11, volume.** The first poll publishes `MarketDiscovered` plus at least one lifecycle event for a few thousand markets. The bus blocks by default (O3) and the recorder batches (S16 of the foundation plan), so this is a burst, not a stall. The subscription load is the market-data plan's concern (CF12).

---

## 6. Out of scope

- The CLOB market WebSocket, books and trades (market-data plan, see CF12), and the sports WebSocket.
- Wallets, the Data API, signals, strategy, risk, watchers, and anything that places or cancels orders.
- The International-to-US market mapper (OD12: its own Phase 5 plan in `discovery/`; US research runs in parallel).
- The composition root and a runnable program (OD13: the `phase1-runner` plan).
- Any fast, adaptive or per-market Gamma polling (rejected under OD4).
- Per-game companion fetches (S14 dropped, F-COMP).
- Liquidity or price updates after discovery (only the value at discovery is recorded; books come from market data).
- An event type for discovery poll health (R9) and for identity conflicts (R6).
- A config file loader (only the `DiscoveryConfig` model exists).
- The spike capture script itself (operator-owned, D7).

---

## 7. Hard-rule check

| Rule | Compliance |
|---|---|
| 1. Paper default | No order or live code. `POLYMAKE_LIVE` is never read or written. The foundation guard S18.5 still applies. |
| 2. No secrets | Gamma is public. The client sends no credentials and reads no environment variables (S11 criterion 8). Fixtures keep no headers or cookies (S2 criterion 7). |
| 3. Offline tests | All tests use curated fixtures, `httpx.MockTransport` and injected clocks and sleeps. The only network test is marked `@pytest.mark.live` (S11 criterion 10). The session network block from the foundation still applies. The spike data under `data/` is never read by tests. |
| 4. Bus-only coupling | `discovery/` imports only `events/`, `contracts/` and itself. It publishes through `EventBus`, and rehydration takes plain events, so it never imports `store/` (S10). Only tests wire components (S15). |
| 5. Execution-only orders | Discovery calls only Gamma read endpoints. No `place_order` anywhere (S18.4 guard). |
| 6. Pluggable smart money | Not touched. Discovery has no scoring or signal logic. |
