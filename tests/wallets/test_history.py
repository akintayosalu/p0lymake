"""S7: history fold and the as_of cut (docs/plans/phase2-wallets.md, step S7).

The cut is the one place the no-lookahead rule lives, so the boundaries are inclusive
and exact.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from polymake.contracts.plugins import ScoringInput
from polymake.events.primitives import Component, Side
from polymake.events.wallet import (
    ClosesResolved,
    ClosesResolvedPayload,
    PositionRun,
    TokenClose,
    WalletPosition,
    WalletPositionsFetched,
    WalletPositionsPayload,
    WalletTrade,
    WalletTradesFetched,
    WalletTradesPayload,
)
from polymake.wallets.history import cut, fold, known_at

T0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
W = "0x" + "a" * 40
W2 = "0x" + "b" * 40
D = timedelta(days=1)


def _pos(
    token: str = "t1",
    run: PositionRun = "CLOSED",
    last: datetime = T0 - 10 * D,
    end: date | None = None,
    **kw: Any,
) -> WalletPosition:
    lost = run != "CLOSED"
    return WalletPosition(
        token_id=token,
        condition_id="c-" + token,
        outcome_index=0,
        run=run,
        current_price=Decimal(0) if lost else Decimal(1),
        avg_price=Decimal("0.5"),
        total_size=Decimal(10),
        realized_pnl=Decimal(0),
        total_pnl=Decimal(-5) if lost else Decimal(5),
        entry_fees_usdc=Decimal(0),
        first_entry_at=None,
        last_event_at=last,
        end_date=end,
        slug="s",
        event_slug="e",
        negative_risk=False,
        **kw,
    )


def _pev(
    ts: datetime, *positions: WalletPosition, wallet: str = W, capped: bool = False
) -> WalletPositionsFetched:
    return WalletPositionsFetched(
        ts=ts,
        source=Component.WALLETS,
        payload=WalletPositionsPayload(
            wallet=wallet, since=None, capped=capped, positions=positions
        ),
    )


def _trade(at: datetime, tx: str = "0x1") -> WalletTrade:
    return WalletTrade(
        token_id="t1",
        condition_id="c-t1",
        outcome_index=0,
        side=Side.BUY,
        price=Decimal("0.5"),
        size=Decimal(1),
        at=at,
        event_slug="e",
        tx_hash=tx,
    )


def _tev(
    ts: datetime, *trades: WalletTrade, wallet: str = W, capped: bool = False
) -> WalletTradesFetched:
    return WalletTradesFetched(
        ts=ts,
        source=Component.WALLETS,
        payload=WalletTradesPayload(wallet=wallet, since=None, capped=capped, trades=trades),
    )


def _close(token: str, kickoff: datetime, price: str = "0.5") -> TokenClose:
    return TokenClose(
        token_id=token,
        condition_id="c-" + token,
        kickoff_at=kickoff,
        price=Decimal(price),
        source="band_mid",
    )


def _cev(ts: datetime, *closes: TokenClose) -> ClosesResolved:
    return ClosesResolved(
        ts=ts, source=Component.WALLETS, payload=ClosesResolvedPayload(closes=closes)
    )


def _tokens(si: ScoringInput, wallet: str = W) -> dict[str, WalletPosition]:
    return {p.token_id: p for p in si.positions.get(wallet, ())}


def test_known_at_rules() -> None:
    closed = _pos(run="CLOSED", last=T0 - 3 * D)
    assert known_at(closed) == T0 - 3 * D
    lost = _pos(run="REDEEMABLE_LOST", last=T0 - 5 * D, end=(T0 - D).date())
    # end_date 00:00 UTC + 2 days, later than last_event_at
    assert known_at(lost) == datetime(2026, 12, 16, 0, 0, tzinfo=UTC) + D
    # last_event_at later than end_date + 2d wins
    late = _pos(run="REDEEMABLE", last=T0, end=(T0 - 10 * D).date())
    assert known_at(late) == T0
    # no end_date: last_event_at + 2 days
    assert known_at(_pos(run="REDEEMABLE", last=T0 - 4 * D, end=None)) == T0 - 2 * D


def test_unredeemed_row_known_after_end_date_plus_two_days_inclusive() -> None:
    # last_event_at T0-5d, end_date T0-1d (Dec 15) -> known Dec 17 00:00Z; fetched T0-1h.
    row = _pos(run="REDEEMABLE_LOST", last=T0 - 5 * D, end=date(2026, 12, 15))
    h = fold([_pev(T0 - timedelta(hours=1), row)])
    known = datetime(2026, 12, 17, 0, 0, tzinfo=UTC)
    assert "t1" not in _tokens(cut(h, T0))
    assert "t1" not in _tokens(cut(h, known - timedelta(seconds=1)))
    assert "t1" in _tokens(cut(h, known))
    assert "t1" in _tokens(cut(h, T0 + D))


def test_closed_boundary_is_inclusive() -> None:
    row = _pos(last=T0)
    h = fold([_pev(T0 + D, row)])
    assert "t1" in _tokens(cut(h, T0))
    assert "t1" not in _tokens(cut(h, T0 - timedelta(seconds=1)))
    # a wallet with no passing rows is left out of the mapping
    assert W not in cut(h, T0 - timedelta(seconds=1)).positions


def test_naive_as_of_raises_even_on_empty_history() -> None:
    with pytest.raises(ValueError):
        cut(fold([]), datetime(2026, 12, 16, 12, 0, 0))  # noqa: DTZ001
    with pytest.raises(ValueError):
        cut(fold([_pev(T0, _pos())]), datetime(2026, 12, 16, 12, 0, 0))  # noqa: DTZ001


def test_rows_count_by_own_timestamps_not_fetch_time() -> None:
    as_of = T0 - 5 * D
    closed = _pos("old", last=T0 - 10 * D)
    lost = _pos("lost", run="REDEEMABLE_LOST", last=T0 - 12 * D, end=(T0 - 9 * D).date())
    future = _pos("new", last=T0 - 2 * D)
    h = fold(
        [
            _pev(T0, closed, lost, future),
            _tev(T0, _trade(T0 - 10 * D, "0x1"), _trade(T0 - 4 * D, "0x2")),
        ]
    )
    si = cut(h, as_of)
    assert set(_tokens(si)) == {"old", "lost"}
    assert [t.tx_hash for t in si.trades[W]] == ["0x1"]


def test_latest_passing_version_is_used() -> None:
    redeemable = _pos(run="REDEEMABLE_LOST", last=T0 - 6 * D, end=(T0 - 4 * D).date())
    assert known_at(redeemable) == datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
    closed = _pos(run="CLOSED", last=T0 - timedelta(hours=1))
    h = fold([_pev(T0 - 3 * D, redeemable), _pev(T0, closed)])
    assert _tokens(cut(h, T0 - D))["t1"].run == "REDEEMABLE_LOST"
    assert _tokens(cut(h, T0))["t1"].run == "CLOSED"
    # before either is known: nothing
    assert "t1" not in _tokens(cut(h, T0 - 3 * D))


def test_later_event_row_wins_when_it_passes() -> None:
    first = _pos(last=T0 - 8 * D)
    second = _pos(last=T0 - 7 * D)
    h = fold([_pev(T0 - 6 * D, first), _pev(T0 - 5 * D, second)])
    assert _tokens(cut(h, T0))["t1"].last_event_at == T0 - 7 * D


def test_capped_wallet_kept_and_listed() -> None:
    h = fold([_pev(T0, _pos(), capped=True), _pev(T0, _pos(), wallet=W2)])
    assert h.capped == {W}
    assert "t1" in _tokens(cut(h, T0), W)


def test_capped_trades_event_marks_wallet_capped() -> None:
    h = fold([_tev(T0, _trade(T0), capped=True), _tev(T0, _trade(T0), wallet=W2)])
    assert h.capped == {W}


def test_trades_and_closes_cut_and_first_close_wins() -> None:
    as_of = T0
    h = fold(
        [
            _tev(T0, _trade(as_of, "0x1"), _trade(as_of + timedelta(seconds=1), "0x2")),
            _tev(T0, _trade(as_of, "0x1")),  # duplicate across events
            _cev(T0, _close("t1", as_of, "0.4"), _close("t2", as_of + timedelta(seconds=1))),
            _cev(T0 + D, _close("t1", as_of, "0.9")),
        ]
    )
    si = cut(h, as_of)
    assert [t.tx_hash for t in si.trades[W]] == ["0x1"]
    assert set(si.closes) == {"t1"}
    assert str(si.closes["t1"].price) == "0.4"
