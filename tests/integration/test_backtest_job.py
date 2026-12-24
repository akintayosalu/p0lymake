"""B3: the ``polymake-backtest`` job end to end over ``tmp_path`` stores (plan phase3-signals).

Wallet W qualifies for ``sports_pnl@1`` from the P2-S8 synthetic positions; W2's positions
are only known after its trade. Both buy tokA at K - 1h. The recorded tokA book asks 0.45
until a snapshot at K - 59m asks 0.41; a feed disconnect at K - 57m breaks the book until a
snapshot at K - 5m bids 0.50. The recording store events are SYNTHETIC (golden-shaped).
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from polymake.backtest.report import ledger
from polymake.backtest_cli import SingleRun, load_job, main, replay_following
from polymake.events import (
    Component,
    EventBase,
    MarketDiscovered,
    MarketDiscoveredPayload,
    MarketInfo,
    OutcomeToken,
    Side,
    Sport,
)
from polymake.events.feed import FeedReason, FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.wallet import (
    WalletPositionsFetched,
    WalletPositionsPayload,
    WalletTrade,
    WalletTradesFetched,
    WalletTradesPayload,
)
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets.history import fold
from tests.conftest import FixedClock, make_band_snapshot
from tests.wallets.test_sports_pnl import pos

REPO = Path(__file__).parents[2]
K = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
LAST = datetime(2026, 12, 21, 1, 0, tzinfo=UTC)  # the recording store's last event
MIN = timedelta(minutes=1)
W = "0x" + "1" * 40
W2 = "0x" + "2" * 40
RUN = UUID(int=7)


def _trade(tx: str, at: datetime = K - 60 * MIN) -> WalletTrade:
    return WalletTrade(
        token_id="tokA",
        condition_id="0xcond1",
        outcome_index=0,
        side=Side.BUY,
        price=Decimal("0.40"),
        size=Decimal(100),
        at=at,
        event_slug="epl-ars-che-2026-12-20",
        tx_hash=tx,
    )


def _wallet_events(fetched: datetime = LAST, *extra: WalletTrade) -> list[EventBase]:
    late = K - 30 * MIN  # after the trade, before the window ends
    out: list[EventBase] = []
    for wallet, known in ((W, None), (W2, late)):
        rows = [pos(i) for i in range(30)]
        if known is not None:
            rows = [r.model_copy(update={"last_event_at": known}) for r in rows]
        out.append(
            WalletPositionsFetched(
                ts=K - timedelta(days=5),
                source=Component.WALLETS,
                payload=WalletPositionsPayload(
                    wallet=wallet, since=None, capped=False, positions=tuple(rows)
                ),
            )
        )
        trades = (_trade(f"0x{wallet[-1]}"), *(extra if wallet == W else ()))
        out.append(
            WalletTradesFetched(
                ts=fetched,
                source=Component.WALLETS,
                payload=WalletTradesPayload(wallet=wallet, since=None, capped=False, trades=trades),
            )
        )
    return out


def _market() -> MarketDiscovered:
    return MarketDiscovered(
        ts=K - timedelta(days=1),
        source=Component.DISCOVERY,
        payload=MarketDiscoveredPayload(
            market=MarketInfo(
                market_id="m1",
                condition_id="0xcond1",
                slug=None,
                question="Arsenal vs Chelsea?",
                sport=Sport.SOCCER,
                outcomes=(
                    OutcomeToken(token_id="tokA", outcome="Arsenal"),
                    OutcomeToken(token_id="tokB", outcome="Chelsea"),
                ),
                game_start_at=K,
                liquidity=None,
                event_slug=None,
                accepting_orders=None,
                sports_market_type="moneyline",
            )
        ),
    )


def _feed(ts: datetime, kind: FeedStatusKind, reason: FeedReason | None = None) -> FeedStatus:
    return FeedStatus(
        ts=ts,
        source=Component.MARKETDATA,
        payload=FeedStatusPayload(
            run_id=RUN,
            kind=kind,
            connection_id="s0.c1",
            token_ids=("tokA", "tokB"),
            reason=reason,
        ),
    )


def _recording_events() -> list[EventBase]:
    def snap(ts: datetime, seq: int, bids: tuple[tuple[str, str], ...], ask: str) -> EventBase:
        return make_band_snapshot(
            ts=ts, local_seq=seq, run_id=RUN, bids=bids, asks=((ask, "1000"),)
        )

    return [
        _market(),
        snap(K - 90 * MIN, 1, (("0.38", "500"),), "0.45"),
        snap(K - 59 * MIN, 2, (("0.39", "500"),), "0.41"),
        _feed(K - 57 * MIN, FeedStatusKind.DISCONNECTED, FeedReason.SERVER_CLOSE),
        snap(K - 5 * MIN, 3, (("0.49", "1000"), ("0.50", "1000")), "0.52"),
        _feed(LAST, FeedStatusKind.CONNECTED),
    ]


def _store(path: Path, events: list[EventBase]) -> Path:
    async def seed() -> None:
        store = await SqliteEventStore.open(path, clock=FixedClock(NOW))
        try:
            await store.append_many(events)
        finally:
            await store.close()

    asyncio.run(seed())
    return path


def _last_seq(path: Path) -> int:
    async def go() -> int:
        store = await SqliteEventStore.open_read_only(path, clock=FixedClock(NOW))
        try:
            return await store.last_seq()
        finally:
            await store.close()

    return asyncio.run(go())


def _config(tmp_path: Path, rule: str = "1", delays: str = "[170, 300]", extra: str = "") -> Path:
    wallets = tmp_path / "wallets.toml"
    wallets.write_text(f'store_path = "{tmp_path / "wallets.sqlite"}"\n')
    cfg = tmp_path / "backtest.toml"
    cfg.write_text(
        f'wallets_config = "{wallets}"\n'
        f'recording_store_path = "{tmp_path / "events.sqlite"}"\n'
        f"delays = {delays}\n"
        f'csv = "{tmp_path / "ledger.csv"}"\n'
        'strategy = { definition_id = "fixed", version = "1" }\n'
        f"{extra}"
        "[[followings]]\n"
        'name = "f1"\n'
        f'rule = {{ definition_id = "follow", version = "{rule}" }}\n'
        'set = { definition_id = "sports_pnl", version = "1" }\n'
    )
    return cfg


@pytest.fixture
def stores(tmp_path: Path) -> tuple[Path, Path]:
    return (
        _store(tmp_path / "wallets.sqlite", _wallet_events()),
        _store(tmp_path / "events.sqlite", _recording_events()),
    )


def _funnel(out: str, delay: str) -> str:
    return next(line for line in out.splitlines() if line.startswith(f"f1 {delay}:"))


def test_backtest_fills_at_recorded_quotes_and_reports_gaps(
    tmp_path: Path, stores: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    before = [(_last_seq(p), hashlib.sha256(p.read_bytes()).digest()) for p in stores]
    assert main(["--config", str(_config(tmp_path))], clock=FixedClock(NOW)) == 0
    out = capsys.readouterr().out

    # 1. Entry at the ask recorded before seen_at (K-1h+170s), exit at the K-2m bid.
    (row,) = list(csv.DictReader((tmp_path / "ledger.csv").open()))
    assert (row["delay_s"], row["wallet"]) == ("170", W)
    assert row["entry_at"] == (K - 60 * MIN + timedelta(seconds=170)).isoformat()
    assert [Decimal(x) for x in row["entry_levels"].split("x")] == [
        Decimal("0.41"),
        Decimal("232.55"),
    ]
    assert row["exit_at"] == (K - 2 * MIN).isoformat()
    assert [Decimal(x) for x in row["exit_levels"].split("x")] == [
        Decimal("0.5"),
        Decimal("232.55"),
    ]
    gross = next(
        ln.split() for ln in out.splitlines() if ln.split()[:4] == ["f1", "170s", "all", "kickoff"]
    )
    assert gross[7] == "22.0%"  # (0.50 - 0.41) / 0.41
    assert "filled 1" in _funnel(out, "170s")

    # 2. At delay 300 seen_at falls after the disconnect: no book.
    assert "no_book 1" in _funnel(out, "300s")

    # 3. W2's positions were only known after its trade: not followed.
    for delay in ("170s", "300s"):
        assert "orders_seen 2 = not_in_set 1 + signals 1" in _funnel(out, delay)

    # 4. Neither store changed.
    after = [(_last_seq(p), hashlib.sha256(p.read_bytes()).digest()) for p in stores]
    assert after == before


def test_replay_following_matches_the_command(tmp_path: Path, stores: tuple[Path, Path]) -> None:
    cfg = _config(tmp_path)
    assert main(["--config", str(cfg)], clock=FixedClock(NOW)) == 0
    command = [r for r in csv.DictReader((tmp_path / "ledger.csv").open()) if r["delay_s"] == "170"]
    job = load_job(cfg)

    async def one() -> SingleRun | None:
        store = await SqliteEventStore.open_read_only(stores[0], clock=FixedClock(NOW))
        try:
            events = [se.event async for se in store.replay()]
        finally:
            await store.close()
        history = fold(events)
        return await replay_following(
            job, "f1", 170, history=history, last_fetch=None, clock=FixedClock(NOW)
        )

    run = asyncio.run(one())
    assert run is not None
    rows = ledger(run.result, run.markets)
    assert [(r.wallet, r.entry_at.isoformat()) for r in rows] == [
        (r["wallet"], r["entry_at"]) for r in command
    ]


def test_default_end_is_the_last_wallets_fetch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    # W's second order (K-52m) is seen at K-49m10s, after the last fetch at K-50m: not counted.
    # The recording stops at K-4m, before the K-2m exit: one pending exit.
    _store(tmp_path / "wallets.sqlite", _wallet_events(K - 50 * MIN, _trade("0x9", K - 52 * MIN)))
    _store(
        tmp_path / "events.sqlite",
        [*_recording_events()[:-1], _feed(K - 4 * MIN, FeedStatusKind.CONNECTED)],
    )
    caplog.set_level(logging.INFO)
    assert main(["--config", str(_config(tmp_path, delays="[170]"))], clock=FixedClock(NOW)) == 0
    assert "orders_seen 1 =" in _funnel(capsys.readouterr().out, "170s")
    assert f"window [{K - 1440 * MIN}, {K - 50 * MIN})" in caplog.text
    assert "1 pending exits" in caplog.text


@pytest.mark.parametrize(
    ("rule", "delays", "extra"),
    [("9", "[170]", ""), ("1", "[170]", "surprise = 1\n"), ("1", "[0, 0]", "")],
    ids=["unknown-rule", "unknown-key", "duplicate-delay"],
)
def test_config_error_returns_2_and_opens_no_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule: str, delays: str, extra: str
) -> None:
    opened: list[Path] = []

    async def spy(path: Path, *, clock: object) -> None:
        opened.append(path)

    monkeypatch.setattr(SqliteEventStore, "open_read_only", spy)
    cfg = _config(tmp_path, rule, delays, extra)
    assert main(["--config", str(cfg)], clock=FixedClock(NOW)) == 2
    assert opened == []


def test_committed_config_has_the_eight_followings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(REPO)
    job = load_job(REPO / "config" / "backtest.toml")
    assert len(job.followings) == 8
    assert job.cfg.delays == (0, 60, 170, 300)
