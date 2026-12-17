"""S10: the ``polymake-wallets`` job end to end, offline (plan docs/plans/phase2-wallets.md, S10).

``HttpDataApiClient`` runs over ``httpx.MockTransport`` serving the recorded fixtures in
``tests/fixtures/data_api/`` (see its README). The recorded paged lists are pages 1 and 2 of
longer lists, so the terminal pages (empty, no cursor) are built here and are SYNTHETIC.
The recorded positions are for one wallet W; the mock serves them for every seeded wallet.

Assumed CLI seam (follows Phase 1 ``runner.main`` plus injection kwargs):
``polymake.wallets_cli.main(argv, *, transport=None, clock=None, sleep=None) -> int`` with
subcommands ``fetch --config PATH`` and ``score --config PATH [--as-of ISO] [--no-save]``.
``sleep`` replaces the client's pacing sleep so the test never waits. The config file is flat
TOML keys of ``WalletsConfig`` (an optional ``config_version`` key is tolerated).
No network, no real clock.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from polymake.events import (
    DEFAULT_LEAGUE_CODES,
    Component,
    EventBase,
    MarketDiscovered,
    MarketDiscoveredPayload,
    MarketInfo,
    OutcomeToken,
    Side,
    Sport,
)
from polymake.events.book import (
    BandDelta,
    BandDeltaPayload,
    BandSnapshot,
    BandSnapshotPayload,
    PriceLevel,
    SideLevel,
)
from polymake.events.feed import FeedReason, FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.wallet import (
    ClosesResolved,
    SmartWalletSet,
    WalletPositionsFetched,
    WalletTradesFetched,
)
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets_cli import load_config, main
from tests.conftest import FixedClock, t

# After every as-of used below (score_all rejects an as_of later than now).
NOW = datetime(2026, 12, 21, tzinfo=UTC)
FIX = Path(__file__).parent.parent / "fixtures" / "data_api"
REPO = Path(__file__).parent.parent.parent

LB_P1 = json.loads((FIX / "v2_leaderboard_sports_p1.json").read_text())
LB_P2 = json.loads((FIX / "v2_leaderboard_sports_p2.json").read_text())
TRADES_P1 = json.loads((FIX / "v2_trades_user_p1.json").read_text())
TRADES_P2 = json.loads((FIX / "v2_trades_user_p2.json").read_text())
# SYNTHETIC: last pages (no cursor), absent from the recordings.
TERMINAL: dict[str, object] = {
    "data": [],
    "pagination": {"limit": 5, "offset": 0, "has_more": False, "next_cursor": None},
}


def _load(name: str) -> dict[str, object]:
    return json.loads((FIX / f"{name}.json").read_text())


class Api:
    """Mock Data API; records every request's query params."""

    def __init__(self, fail_user: str | None = None, fail_trades_user: str | None = None) -> None:
        self.fail_user = fail_user
        self.fail_trades_user = fail_trades_user
        self.closed_fixture: str | None = None  # override the first CLOSED page (no start)
        self.requests: list[dict[str, str]] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        q = dict(request.url.params)
        self.requests.append({"path": request.url.path, **q})
        if self.fail_user is not None and q.get("user") == self.fail_user:
            return httpx.Response(422, json={"error": "unprocessable"})
        if (
            self.fail_trades_user is not None
            and request.url.path == "/v2/trades"
            and q.get("user") == self.fail_trades_user
        ):
            return httpx.Response(422, json={"error": "unprocessable"})
        body: object = TERMINAL
        if request.url.path == "/v2/leaderboard":
            if "cursor" not in q:
                body = LB_P1
            elif q["cursor"] == LB_P1["pagination"]["next_cursor"]:
                body = LB_P2
        elif request.url.path == "/v2/trades":
            if "cursor" not in q:
                body = TRADES_P1
            elif q["cursor"] == TRADES_P1["pagination"]["next_cursor"]:  # type: ignore[index]
                body = TRADES_P2
        elif request.url.path == "/v2/positions" and "cursor" not in q:
            status = q["status"]
            if status == "CLOSED":
                body = _load(
                    "v2_positions_closed_since"
                    if "start" in q
                    else self.closed_fixture or "v2_positions_closed_p1"
                )
            else:
                body = _load(
                    "v2_positions_redeemable_lost"
                    if status == "REDEEMABLE_LOST"
                    else "v2_positions_redeemable"
                )
        elif (
            request.url.path == "/v2/positions"
            and q["status"] == "CLOSED"
            and "start" not in q
            and q["cursor"] == _load("v2_positions_closed_p1")["pagination"]["next_cursor"]  # type: ignore[index]
        ):
            body = _load("v2_positions_closed_p2")
        return httpx.Response(200, json=body)

    def closed(self) -> list[dict[str, str]]:
        return [r for r in self.requests if r.get("status") == "CLOSED" and "cursor" not in r]


async def _nosleep(_: float) -> None:
    return None


def _write_cfg(tmp_path: Path, extra: str = "") -> Path:
    cfg = tmp_path / "wallets.toml"
    cfg.write_text(
        f'store_path = "{tmp_path / "wallets.sqlite"}"\n'
        'seed_periods = ["month"]\nseed_top_n = 6\n' + extra
    )
    return cfg


def run(api: Api, cfg: Path, *args: str, now: FixedClock | None = None) -> int:
    return main(
        [args[0], "--config", str(cfg), *args[1:]],
        transport=api.transport,
        clock=now or FixedClock(NOW),
        sleep=_nosleep,
    )


async def _events(tmp_path: Path) -> list[EventBase]:
    store = await SqliteEventStore.open(tmp_path / "wallets.sqlite", clock=FixedClock(t(0)))
    try:
        return [se.event async for se in store.replay()]
    finally:
        await store.close()


def events(tmp_path: Path) -> list[EventBase]:
    return asyncio.run(_events(tmp_path))


def smart_sets(evs: list[EventBase]) -> list[SmartWalletSet]:
    return [e for e in evs if isinstance(e, SmartWalletSet)]


def fetched(evs: list[EventBase]) -> list[WalletPositionsFetched]:
    return [e for e in evs if isinstance(e, WalletPositionsFetched)]


def n_rows(evs: list[EventBase]) -> int:
    return sum(len(e.payload.positions) for e in fetched(evs))


def test_fetch_then_score_stores_one_event_per_wallet_and_a_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    caplog.set_level(logging.INFO)
    assert run(api, cfg, "fetch") == 0
    assert run(api, cfg, "score", "--as-of", "2026-12-20T00:00:00Z") == 0
    assert "store: duplicate_conflicts=0" in caplog.text
    evs = events(tmp_path)
    assert len(fetched(evs)) == 6  # 3 + 3 leaderboard wallets
    assert len({e.payload.wallet for e in fetched(evs)}) == 6
    (s,) = smart_sets(evs)
    assert (s.payload.definition_id, s.payload.version) == ("sports_pnl", "1")
    assert s.payload.candidates == 6


def test_second_fetch_sends_start_on_closed_only_and_skips_unchanged(tmp_path: Path) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    first_rows = n_rows(events(tmp_path))
    assert first_rows > 0
    assert all("start" not in r for r in api.requests)

    api.requests.clear()
    assert run(api, cfg, "fetch") == 0
    positions = [r for r in api.requests if r["path"] == "/v2/positions"]
    closed = [r for r in positions if r["status"] == "CLOSED" and "cursor" not in r]
    assert len(closed) == 6 and all("start" in r for r in closed)
    assert all("start" not in r for r in positions if r["status"] != "CLOSED")
    # Same rows served again: nothing new is stored.
    assert n_rows(events(tmp_path)) == first_rows


def test_score_no_save_appends_nothing_and_prints_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    before = events(tmp_path)
    capsys.readouterr()
    assert run(api, cfg, "score", "--as-of", "2026-12-20T00:00:00Z", "--no-save") == 0
    out = capsys.readouterr().out
    assert "sports_pnl" in out
    assert len(events(tmp_path)) == len(before)
    assert smart_sets(events(tmp_path)) == []


def test_earlier_as_of_honours_the_cut_end_to_end(tmp_path: Path) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    # RQ10b: fetched after every fixture row, yet earlier as-ofs must not see them.
    assert run(api, cfg, "fetch", now=FixedClock(datetime(2026, 12, 17, tzinfo=UTC))) == 0
    for as_of in ("2026-12-20T00:00:00Z", "2026-12-12T12:00:00Z", "2026-12-13T12:00:00Z"):
        assert run(api, cfg, "score", "--as-of", as_of) == 0
    full, before_any, one_row = smart_sets(events(tmp_path))
    assert full.payload.candidates == 6
    # Earliest row (a REDEEMABLE loser, end_date 2026-12-11) is known at 2026-12-13T00:00Z.
    assert before_any.payload.candidates == 0
    assert one_row.payload.candidates == 6
    assert before_any.payload.as_of.isoformat().startswith("2026-12-12T12:00:00")


def test_unknown_scorer_config_returns_2_and_opens_no_store(tmp_path: Path) -> None:
    api = Api()
    bad = _write_cfg(
        tmp_path,
        '[[scorers]]\nkind = "wallet_scorer"\ndefinition_id = "nope"\nversion = "1"\n',
    )
    assert run(api, bad, "score") == 2
    assert run(api, bad, "fetch") == 2
    assert not (tmp_path / "wallets.sqlite").exists()
    assert api.requests == []


def test_committed_default_config_loads() -> None:
    cfg = load_config(REPO / "config" / "wallets.toml")
    assert cfg.store_path.name == "wallets.sqlite"
    assert cfg.scorers[0].definition_id == "sports_pnl"


def test_fetch_report_prints_rows_per_league(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    assert "nba=" in capsys.readouterr().out


def test_one_wallet_failing_exits_1_and_stores_the_others(tmp_path: Path) -> None:
    bad = LB_P1["data"][0]["user_id"]
    api, cfg = Api(fail_user=bad), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 1
    wallets = {e.payload.wallet for e in fetched(events(tmp_path))}
    assert len(wallets) == 5
    assert bad not in wallets


@pytest.mark.parametrize(
    "extra",
    [
        'recording_store_path = "{store}"\n',
        "config_version = true\n",
        "config_version = 1.0\n",
    ],
)
def test_config_conflicts_return_2_and_open_no_store(tmp_path: Path, extra: str) -> None:
    api = Api()
    cfg = _write_cfg(tmp_path, extra.format(store=tmp_path / "wallets.sqlite"))
    assert run(api, cfg, "fetch") == 2
    assert not (tmp_path / "wallets.sqlite").exists()
    assert api.requests == []


def test_score_as_of_after_now_exits_1(tmp_path: Path) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    assert run(api, cfg, "score", "--as-of", "2026-12-22T00:00:00Z") == 1
    assert smart_sets(events(tmp_path)) == []


# --- S11d: trades and closes in ``fetch`` (plan phase2-wallets, S11d, C6) -----------------
# The trades fixtures (v2_trades_user_p1/_p2) hold tokens TOK_A (cond COND_A), TOK_B (cond
# COND_B) and others. The recording store is built here: two discovered games, one band
# snapshot on TOK_A just before its kickoff. The recording store events are SYNTHETIC
# (golden-shaped); the trades are recorded.

TOK_A = "59696351802415643207233298367568112759578445177753626914910093670617424343073"
COND_A = "0x885c9e698f22e28d05c342c39582191a578d267ae173280c5d4589fa86d1827e"
TOK_B = "106982357145839728444156144517469532798946773083495324407818393422131535785721"
COND_B = "0x4a0fbd7e547c8ab78dd61c3c10cd090c9def26d9ea1e2b579cd81f10fa65a88a"
K_A = datetime(2026, 12, 16, 0, 0, tzinfo=UTC)
K_B = datetime(2026, 12, 15, 23, 0, tzinfo=UTC)  # the earliest kickoff
RUN = UUID(int=100)
# Latest trade in the fixtures (1797392586): the trades watermark after the first fetch.
LAST_TRADE_EPOCH = 1797392586
DAY = 86400
BOTH_SCORERS = (
    '[[scorers]]\nkind = "wallet_scorer"\ndefinition_id = "sports_pnl"\nversion = "1"\n'
    '[[scorers]]\nkind = "wallet_scorer"\ndefinition_id = "pre_kickoff"\nversion = "1"\n'
)


def _market(n: int, cond: str, token: str, sibling: str, start: datetime) -> MarketDiscovered:
    return MarketDiscovered(
        event_id=UUID(int=n),
        ts=start - timedelta(days=1),
        source=Component.DISCOVERY,
        payload=MarketDiscoveredPayload(
            market=MarketInfo(
                market_id=f"m{n}",
                condition_id=cond,
                slug=None,
                question="Game?",
                sport=Sport.SOCCER,
                outcomes=(
                    OutcomeToken(token_id=token, outcome="Yes"),
                    OutcomeToken(token_id=sibling, outcome="No"),
                ),
                game_start_at=start,
                liquidity=None,
                event_slug=None,
                accepting_orders=None,
                neg_risk=None,
            ),
            raw=None,
        ),
    )


def _snapshot(ts: datetime) -> BandSnapshot:
    """TOK_A book: best bid 0.50, best ask 0.52, so the mid is 0.51."""
    return BandSnapshot.create(
        ts,
        BandSnapshotPayload(
            token_id=TOK_A,
            condition_id=COND_A,
            run_id=RUN,
            local_seq=1,
            exchange_timestamp_ms=None,
            exchange_epoch=None,
            exchange_seq=None,
            band_width=Decimal("0.05"),
            bids=(
                PriceLevel(price=Decimal("0.48"), size=Decimal("200")),
                PriceLevel(price=Decimal("0.5"), size=Decimal("100")),
            ),
            asks=(
                PriceLevel(price=Decimal("0.55"), size=Decimal("100")),
                PriceLevel(price=Decimal("0.52"), size=Decimal("150")),
            ),
        ),
    )


def _disconnect(ts: datetime) -> FeedStatus:
    return FeedStatus(
        ts=ts,
        source=Component.MARKETDATA,
        payload=FeedStatusPayload(
            run_id=RUN,
            kind=FeedStatusKind.DISCONNECTED,
            connection_id="s0.c1",
            token_ids=tuple(sorted((TOK_A, "sibA"))),
            reason=FeedReason.SERVER_CLOSE,
            detail="1006",
        ),
    )


def _heartbeat(ts: datetime) -> FeedStatus:
    """A non-breaking feed status: proof the recorder was alive at ``ts``."""
    return FeedStatus(
        ts=ts,
        source=Component.MARKETDATA,
        payload=FeedStatusPayload(
            run_id=RUN,
            kind=FeedStatusKind.CONNECTED,
            connection_id="s0.c1",
            token_ids=tuple(sorted((TOK_A, "sibA"))),
        ),
    )


def _recording(
    tmp_path: Path,
    *,
    disconnect: bool = False,
    alive: bool = True,
    extra: Sequence[EventBase] = (),
) -> Path:
    """``alive`` adds an event 1 min before K_A; without it the last event before K_A is more
    than 5 min old (recorder dead, no status), so band sources must be skipped."""
    path = tmp_path / "recording.sqlite"
    evs: list[EventBase] = [
        _market(1, COND_A, TOK_A, "sibA", K_A),
        _market(2, COND_B, TOK_B, "sibB", K_B),
        _snapshot(K_A - timedelta(hours=1)),
    ]
    if disconnect:
        evs.append(_disconnect(K_A - timedelta(minutes=30)))
    evs.extend(extra)
    if alive:
        evs.append(_heartbeat(K_A - timedelta(minutes=1)))

    async def seed() -> None:
        store = await SqliteEventStore.open(path, clock=FixedClock(t(0)))
        try:
            await store.append_many(evs)
        finally:
            await store.close()

    asyncio.run(seed())
    return path


def _rec_cfg(tmp_path: Path, rec: Path, extra: str = "") -> Path:
    return _write_cfg(tmp_path, f'recording_store_path = "{rec}"\n' + extra)


def _last_seq(path: Path) -> int:
    async def go() -> int:
        store = await SqliteEventStore.open(path, clock=FixedClock(t(0)))
        try:
            return await store.last_seq()
        finally:
            await store.close()

    return asyncio.run(go())


def trades_events(evs: list[EventBase]) -> list[WalletTradesFetched]:
    return [e for e in evs if isinstance(e, WalletTradesFetched)]


def closes_events(evs: list[EventBase]) -> list[ClosesResolved]:
    return [e for e in evs if isinstance(e, ClosesResolved)]


def trade_requests(api: Api) -> list[dict[str, str]]:
    return [r for r in api.requests if r["path"] == "/v2/trades" and "cursor" not in r]


def test_fetch_stores_trades_per_wallet_and_a_band_mid_close(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec = _recording(tmp_path)
    api, cfg = Api(), _rec_cfg(tmp_path, rec)
    assert run(api, cfg, "fetch") == 0
    evs = events(tmp_path)
    assert len(trades_events(evs)) == 6
    assert len({e.payload.wallet for e in trades_events(evs)}) == 6
    (closes,) = closes_events(evs)
    by_token = {c.token_id: c for c in closes.payload.closes}
    assert by_token[TOK_A].source == "band_mid"
    assert by_token[TOK_A].price == Decimal("0.51")
    assert by_token[TOK_A].kickoff_at == K_A
    # Traded, kickoff known, no band and no trade near kickoff: stored as "none".
    assert by_token[TOK_B].source == "none"
    first = trade_requests(api)
    assert len(first) == 6
    floor = int((K_B - timedelta(days=1)).timestamp())
    assert all(int(r["start"]) == floor for r in first)
    assert "band_mid" in capsys.readouterr().out  # closes printed by source


def test_second_fetch_resolves_no_closes_and_starts_from_watermark(tmp_path: Path) -> None:
    rec = _recording(tmp_path)
    api, cfg = Api(), _rec_cfg(tmp_path, rec)
    assert run(api, cfg, "fetch") == 0
    api.requests.clear()
    assert run(api, cfg, "fetch") == 0
    evs = events(tmp_path)
    assert len(closes_events(evs)) == 1  # nothing new for already resolved tokens
    second = trade_requests(api)
    assert len(second) == 6
    assert all(int(r["start"]) == LAST_TRADE_EPOCH - DAY for r in second)


def test_fetch_leaves_the_recording_store_unchanged(tmp_path: Path) -> None:
    rec = _recording(tmp_path)
    before = _last_seq(rec)
    assert before > 0
    api, cfg = Api(), _rec_cfg(tmp_path, rec)
    assert run(api, cfg, "fetch") == 0
    assert run(api, cfg, "fetch") == 0
    assert _last_seq(rec) == before


def test_score_with_both_refs_appends_two_sets_in_config_order(tmp_path: Path) -> None:
    rec = _recording(tmp_path)
    api, cfg = Api(), _rec_cfg(tmp_path, rec, BOTH_SCORERS)
    assert run(api, cfg, "fetch") == 0
    assert run(api, cfg, "score", "--as-of", "2026-12-20T00:00:00Z") == 0
    sets = smart_sets(events(tmp_path))
    assert [s.payload.definition_id for s in sets] == ["sports_pnl", "pre_kickoff"]
    assert all(s.payload.version == "1" for s in sets)  # the pre_kickoff set may be empty


def test_no_recording_store_skips_trades_and_closes(tmp_path: Path) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    assert [r for r in api.requests if r["path"] == "/v2/trades"] == []
    evs = events(tmp_path)
    assert trades_events(evs) == []
    assert closes_events(evs) == []
    assert len(fetched(evs)) == 6  # positions are fetched as before


def test_feed_disconnect_before_kickoff_makes_the_close_fall_through(tmp_path: Path) -> None:
    rec = _recording(tmp_path, disconnect=True)
    api, cfg = Api(), _rec_cfg(tmp_path, rec)
    assert run(api, cfg, "fetch") == 0
    (closes,) = closes_events(events(tmp_path))
    by_token = {c.token_id: c for c in closes.payload.closes}
    assert by_token[TOK_A].source != "band_mid"
    assert by_token[TOK_A].source in ("band_sibling", "data_api_trade", "none")
    assert by_token[TOK_A].price != Decimal("0.51")


def test_dead_recorder_before_kickoff_makes_the_close_fall_through(tmp_path: Path) -> None:
    rec = _recording(tmp_path, alive=False)  # last event 1 h before kickoff, no status
    api, cfg = Api(), _rec_cfg(tmp_path, rec)
    assert run(api, cfg, "fetch") == 0
    (closes,) = closes_events(events(tmp_path))
    by_token = {c.token_id: c for c in closes.payload.closes}
    assert by_token[TOK_A].source in ("data_api_trade", "none")
    assert by_token[TOK_A].price != Decimal("0.51")


def test_committed_default_config_lists_pre_kickoff() -> None:
    cfg = load_config(REPO / "config" / "wallets.toml")
    refs = [(r.definition_id, r.version) for r in cfg.scorers]
    assert ("pre_kickoff", "1") in refs
    assert ("sports_pnl", "1") in refs


def test_old_kickoff_token_is_resolved_without_books(tmp_path: Path) -> None:
    # K_A is 28 d 23 h 30 min old (books kept); K_B, one hour earlier, is 29 d 0 h 30 min old.
    rec = _recording(tmp_path)
    api, cfg = Api(), _rec_cfg(tmp_path, rec)
    now = FixedClock(K_A + timedelta(days=29) - timedelta(minutes=30))
    assert run(api, cfg, "fetch", now=now) == 0
    (closes,) = closes_events(events(tmp_path))
    by_token = {c.token_id: c for c in closes.payload.closes}
    assert by_token[TOK_A].source == "band_mid"
    assert by_token[TOK_B].source in ("data_api_trade", "none")


def test_unopenable_recording_store_exits_1_and_keeps_positions(tmp_path: Path) -> None:
    rec = tmp_path / "recording.sqlite"
    rec.write_bytes(b"this is not a polymake store" * 100)
    api, cfg = Api(), _rec_cfg(tmp_path, rec)
    assert run(api, cfg, "fetch") == 1
    evs = events(tmp_path)
    assert len(fetched(evs)) == 6
    assert closes_events(evs) == []


def test_one_wallet_trades_failure_exits_1_and_stores_the_rest(tmp_path: Path) -> None:
    rec = _recording(tmp_path)
    bad = LB_P1["data"][0]["user_id"]
    api, cfg = Api(fail_trades_user=bad), _rec_cfg(tmp_path, rec)
    assert run(api, cfg, "fetch") == 1
    evs = events(tmp_path)
    assert len(fetched(evs)) == 6  # positions were not affected
    assert len(trades_events(evs)) == 5
    assert bad not in {e.payload.wallet for e in trades_events(evs)}


def test_liveness_from_own_band_events_alone(tmp_path: Path) -> None:
    # No event row in [K-5m, K) other than a band delta (stored in the book tables) at K-2m.
    delta = BandDelta.create(
        K_A - timedelta(minutes=2),
        BandDeltaPayload(
            token_id=TOK_A,
            condition_id=COND_A,
            run_id=RUN,
            local_seq=2,
            exchange_timestamp_ms=None,
            exchange_epoch=None,
            exchange_seq=None,
            best_bid=Decimal("0.48"),
            best_ask=Decimal("0.52"),
            changes=(SideLevel(side=Side.BUY, price=Decimal("0.5"), size=Decimal("0")),),
            entered=(),
        ),
    )
    rec = _recording(tmp_path, alive=False, extra=[delta])
    api, cfg = Api(), _rec_cfg(tmp_path, rec)
    assert run(api, cfg, "fetch") == 0
    (closes,) = closes_events(events(tmp_path))
    by_token = {c.token_id: c for c in closes.payload.closes}
    assert by_token[TOK_A].source == "band_mid"
    assert by_token[TOK_A].price == Decimal("0.50")


# --- store_leagues (default drops non-league rows) and fetch --full ----------------------


def _slugs(evs: list[EventBase]) -> set[str]:
    return {p.event_slug for e in fetched(evs) for p in e.payload.positions}


def test_default_config_drops_non_league_positions_and_trades(tmp_path: Path) -> None:
    api = Api()
    api.closed_fixture = "v2_positions_closed_nongame"
    rec = _recording(tmp_path)
    assert run(api, _rec_cfg(tmp_path, rec), "fetch") == 0
    evs = events(tmp_path)
    assert _slugs(evs) and "next-ceo-of-nvidia" not in _slugs(evs)
    trade_slugs = {t.event_slug for e in trades_events(evs) for t in e.payload.trades}
    assert trade_slugs and not any(s.startswith("nhl-") for s in trade_slugs)


def test_star_keeps_every_league(tmp_path: Path) -> None:
    api = Api()
    api.closed_fixture = "v2_positions_closed_nongame"
    cfg = _write_cfg(tmp_path, 'store_leagues = ["*"]\n')
    assert run(api, cfg, "fetch") == 0
    assert "next-ceo-of-nvidia" in _slugs(events(tmp_path))


def test_full_sends_no_start_and_backfills_after_widening(tmp_path: Path) -> None:
    api = Api()
    api.closed_fixture = "v2_positions_closed_nongame"
    cfg = _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    assert "next-ceo-of-nvidia" not in _slugs(events(tmp_path))

    api.requests.clear()
    wide = _write_cfg(tmp_path, 'store_leagues = ["*"]\n')
    assert run(api, wide, "fetch") == 0  # incremental: from the watermark
    assert all("start" in r for r in api.closed())
    assert "next-ceo-of-nvidia" not in _slugs(events(tmp_path))

    api.requests.clear()
    assert run(api, wide, "fetch", "--full") == 0
    closed = api.closed()
    assert len(closed) == 6 and all("start" not in r for r in closed)
    assert "next-ceo-of-nvidia" in _slugs(events(tmp_path))


def test_committed_config_documents_store_leagues() -> None:
    text = (REPO / "config" / "wallets.toml").read_text()
    assert "store_leagues" in text and '"*"' in text and "--full" in text
    assert load_config(REPO / "config" / "wallets.toml").store_leagues == DEFAULT_LEAGUE_CODES
