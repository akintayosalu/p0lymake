"""Backtest parity: fixed@1 through risk and watchers reports what the Phase 3 flow did.

One smart wallet buys in five markets an hour before each kickoff. The recorded books
(SYNTHETIC, golden-shaped) make the kickoff exit fill (M1), fill partially (M2), find no
book because the recorder is silent (M3; a book is back in play), find no bids (M4), and
the entry find no book (M5). At delay 300 the M1 entry lands in a feed disconnect. The
golden table and ledger were produced by the Phase 3 wiring (main at 970ee22).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from polymake.backtest_cli import main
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
from polymake.events.book import BandSnapshot, BandSnapshotPayload, PriceLevel
from polymake.events.feed import FeedReason, FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.primitives import ResolutionKind
from polymake.events.wallet import (
    WalletPositionsFetched,
    WalletPositionsPayload,
    WalletTrade,
    WalletTradesFetched,
    WalletTradesPayload,
)
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import FixedClock, make_lifecycle
from tests.wallets.test_sports_pnl import pos

K = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
LAST = datetime(2026, 12, 21, 1, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)
HOUR = timedelta(hours=1)
W = "0x" + "1" * 40
RUN = UUID(int=7)

Levels = tuple[tuple[str, str], ...]
# (condition, tokens, sport, kickoff)
MARKETS = (
    ("0xc1", ("tokA", "tokB"), Sport.SOCCER, K),
    ("0xc2", ("tokC", "tokD"), Sport.NBA, K + HOUR),
    ("0xc3", ("tokE", "tokF"), Sport.SOCCER, K + 2 * HOUR),
    ("0xc4", ("tokG", "tokH"), Sport.NFL, K + 3 * HOUR),
    ("0xc5", ("tokI", "tokJ"), Sport.SOCCER, K + 4 * HOUR),
)


def _market(cid: str, tokens: tuple[str, str], sport: Sport, kickoff: datetime) -> EventBase:
    return MarketDiscovered(
        ts=K - timedelta(days=1),
        source=Component.DISCOVERY,
        payload=MarketDiscoveredPayload(
            market=MarketInfo(
                market_id=f"m{cid}",
                condition_id=cid,
                slug=None,
                question=f"{cid}?",
                sport=sport,
                outcomes=tuple(OutcomeToken(token_id=t, outcome=t) for t in tokens),
                game_start_at=kickoff,
                liquidity=None,
                event_slug=None,
                accepting_orders=None,
                sports_market_type="moneyline",
            )
        ),
    )


def _snap(ts: datetime, seq: int, token: str, cid: str, bids: Levels, asks: Levels) -> EventBase:
    def levels(pairs: Levels) -> tuple[PriceLevel, ...]:
        return tuple(PriceLevel(price=Decimal(p), size=Decimal(s)) for p, s in pairs)

    return BandSnapshot.create(
        ts,
        BandSnapshotPayload(
            token_id=token,
            condition_id=cid,
            run_id=RUN,
            local_seq=seq,
            exchange_timestamp_ms=None,
            exchange_epoch=None,
            exchange_seq=None,
            band_width=Decimal("0.05"),
            bids=levels(bids),
            asks=levels(asks),
        ),
    )


def _feed(ts: datetime, kind: FeedStatusKind, tokens: tuple[str, ...] = ()) -> EventBase:
    return FeedStatus(
        ts=ts,
        source=Component.MARKETDATA,
        payload=FeedStatusPayload(
            run_id=RUN,
            kind=kind,
            connection_id="s0.c1",
            token_ids=tokens,
            reason=FeedReason.SERVER_CLOSE if kind is FeedStatusKind.DISCONNECTED else None,
        ),
    )


def _resolved(
    n: int, cid: str, ts: datetime, kind: ResolutionKind, winner: str | None
) -> EventBase:
    event = make_lifecycle(
        n,
        ts=ts,
        from_state="in_play",
        to_state="resolved",
        resolution_kind=kind,
        winning_token_id=winner,
    )
    return event.model_copy(
        update={"payload": event.payload.model_copy(update={"condition_id": cid})}
    )


def _recording() -> list[EventBase]:
    entry_book: tuple[Levels, Levels] = ((("0.39", "500"),), (("0.41", "1000"),))
    out: list[EventBase] = [_market(*m) for m in MARKETS]
    for i, (cid, (token, _), _, kickoff) in enumerate(MARKETS[:4]):
        out.append(_snap(kickoff - 61 * MIN, 10 * i + 1, token, cid, *entry_book))
    c1, c2, c3, c4 = (m[3] for m in MARKETS[:4])
    out += [
        _feed(c1 - 57 * MIN, FeedStatusKind.DISCONNECTED, ("tokA", "tokB")),
        _snap(c1 - 5 * MIN, 2, "tokA", "0xc1", (("0.49", "1000"), ("0.50", "1000")), ()),
        _snap(c2 - 5 * MIN, 12, "tokC", "0xc2", (("0.45", "100"),), (("0.60", "10"),)),
        # M3: nothing at all in [c3 - 7m, c3 - 2m); its book is back in play.
        _snap(c3 + 10 * MIN, 22, "tokE", "0xc3", (("0.30", "1000"),), (("0.32", "10"),)),
        _snap(c4 - 5 * MIN, 32, "tokG", "0xc4", (), (("0.60", "10"),)),
        _resolved(101, "0xc1", c1 + 2 * HOUR + MIN, ResolutionKind.NORMAL, "tokA"),
        _resolved(102, "0xc2", c2 + 2 * HOUR + MIN, ResolutionKind.NORMAL, "tokD"),
        _resolved(104, "0xc4", c4 + 2 * HOUR + MIN, ResolutionKind.FIFTY_FIFTY, None),
        _feed(LAST, FeedStatusKind.CONNECTED, ("tokA", "tokB")),
    ]
    return sorted(out, key=lambda e: e.ts)


def _trade(i: int, cid: str, token: str, kickoff: datetime) -> WalletTrade:
    return WalletTrade(
        token_id=token,
        condition_id=cid,
        outcome_index=0,
        side=Side.BUY,
        price=Decimal("0.40"),
        size=Decimal(100),
        at=kickoff - 60 * MIN,
        event_slug=f"game-{i}",
        tx_hash=f"0x{i}",
    )


def _wallets() -> list[EventBase]:
    trades = tuple(_trade(i, m[0], m[1][0], m[3]) for i, m in enumerate(MARKETS))
    return [
        WalletPositionsFetched(
            ts=K - timedelta(days=5),
            source=Component.WALLETS,
            payload=WalletPositionsPayload(
                wallet=W, since=None, capped=False, positions=tuple(pos(i) for i in range(30))
            ),
        ),
        WalletTradesFetched(
            ts=LAST,
            source=Component.WALLETS,
            payload=WalletTradesPayload(wallet=W, since=None, capped=False, trades=trades),
        ),
    ]


def _store(path: Path, events: list[EventBase]) -> None:
    async def seed() -> None:
        store = await SqliteEventStore.open(path, clock=FixedClock(NOW))
        try:
            await store.append_many(events)
        finally:
            await store.close()

    asyncio.run(seed())


def _config(tmp_path: Path, extra: str = "") -> Path:
    wallets = tmp_path / "wallets.toml"
    wallets.write_text(f'store_path = "{tmp_path / "wallets.sqlite"}"\n')
    cfg = tmp_path / "backtest.toml"
    cfg.write_text(
        f'wallets_config = "{wallets}"\n'
        f'recording_store_path = "{tmp_path / "events.sqlite"}"\n'
        f"start = {(K - 3 * HOUR).isoformat()}\n"
        "delays = [170, 300]\n"
        f'csv = "{tmp_path / "ledger.csv"}"\n'
        'strategy = { definition_id = "fixed", version = "1" }\n'
        f"{extra}"
        "[[followings]]\n"
        'name = "f1"\n'
        'rule = { definition_id = "follow", version = "1" }\n'
        'set = { definition_id = "sports_pnl", version = "1" }\n'
    )
    return cfg


GOLDEN = Path(__file__).parent / "golden"


@pytest.fixture
def scenario(tmp_path: Path) -> Path:
    _store(tmp_path / "wallets.sqlite", _wallets())
    _store(tmp_path / "events.sqlite", _recording())
    return tmp_path


def _section(out: str, title: str) -> list[str]:
    lines = out.splitlines()
    rest = lines[lines.index(title) + 1 :]
    return rest[: rest.index("")] if "" in rest else rest


def _run(scenario: Path, capsys: pytest.CaptureFixture[str], risk: str = "") -> str:
    assert main(["--config", str(_config(scenario, risk))], clock=FixedClock(NOW)) == 0
    return capsys.readouterr().out


def test_fixed1_summary_and_ledger_match_phase3(
    scenario: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _run(scenario, capsys)
    lines = out.splitlines()
    assert lines[2 : lines.index("Funnel:") - 1] == (
        (GOLDEN / "parity_fixed1_table.txt").read_text().splitlines()
    )
    ledger = (scenario / "ledger.csv").read_text()
    assert ledger == (GOLDEN / "parity_fixed1_ledger.csv").read_text()
    # M2's remainder and M3's in-play book were sold on later ticks; the ledger ignores both.
    assert _section(out, "Watchers:")[0] == (
        "f1 170s: exit_at 5, take_profit 0, stop_loss 0, kill 0, exit_retry 0, "
        "no_quote 127, quote_stale 1, settled 1, unresolved 0"
    )


FILLED = "filled 4 + no_book 1 + no_liquidity 0 + retention 0 + blocked 0"
BLOCKED = "filled 0 + no_book 0 + no_liquidity 0 + retention 0 + blocked 5"


@pytest.mark.parametrize(
    ("risk", "intents", "verdicts"),
    [
        ("", FILLED, "approved 5 + resized 0"),  # no table: limits never bind
        ('per_market = "0.001"', FILLED, "approved 0 + resized 5"),
        ('bankroll = "1000"', FILLED, "approved 0 + resized 5"),  # PD5 3% of 1000 < $100
        ("max_open = 0", BLOCKED, "approved 0 + resized 0 + blocked:open_positions 5"),
        (
            'per_market = "0.001"\nmin_shares = "500"',
            BLOCKED,
            "approved 0 + resized 0 + blocked:min_size 5",
        ),
    ],
)
def test_risk_table_feeds_the_gate(
    scenario: Path, capsys: pytest.CaptureFixture[str], risk: str, intents: str, verdicts: str
) -> None:
    out = _run(scenario, capsys, f"[risk]\n{risk}\n" if risk else "")
    line = _section(out, "Funnel:")[0]
    assert line.endswith(f"| intents 5 = {intents} | risk 5 = {verdicts}")


def test_float_in_risk_table_is_a_config_error(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "[risk]\nper_market = 0.03\n")
    assert main(["--config", str(cfg)], clock=FixedClock(NOW)) == 2
