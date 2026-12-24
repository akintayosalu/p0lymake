"""Phase 2 S1: wallet events (docs/plans/phase2-wallets.md section 2.1, S1 criteria 1 to 7)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.events.registry import parse_event
from polymake.events.wallet import (
    ClosesResolvedPayload,
    SmartWalletSetPayload,
    TokenClose,
    WalletPosition,
    WalletPositionsPayload,
    WalletScore,
    WalletTrade,
    WalletTradesPayload,
)
from tests.conftest import T0

GOLDEN = Path(__file__).resolve().parent.parent / "fixtures" / "events" / "golden"
W = "0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e"
W1 = "0x1111111111111111111111111111111111111111"
W2 = "0x2222222222222222222222222222222222222222"


def _golden(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / name).read_text())


def _position(**over: Any) -> WalletPosition:
    p = _golden("wallet.positions_fetched.json")["payload"]["positions"][0]
    return WalletPosition.model_validate({**p, **over})


def _trade(**over: Any) -> WalletTrade:
    p = _golden("wallet.trades_fetched.json")["payload"]["trades"][0]
    return WalletTrade.model_validate({**p, **over})


def _close(**over: Any) -> TokenClose:
    p = _golden("wallet.closes_resolved.json")["payload"]["closes"][0]
    return TokenClose.model_validate({**p, **over})


# 1. goldens


# 2. positions: bad values


def test_position_float_price_raises() -> None:
    with pytest.raises(ValidationError):
        _position(avg_price=0.47)


@pytest.mark.parametrize(
    "over",
    [
        {"avg_price": "1.01"},
        {"current_price": "1.5"},
        {"run": "OPEN"},
        {"entry_fees_usdc": "-1"},
    ],
)
def test_position_bad_field_raises(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _position(**over)


def test_lost_row_with_zero_price_and_no_end_date_builds() -> None:
    p = _position(current_price="0", end_date=None, run="REDEEMABLE_LOST")
    assert p.current_price == 0
    assert p.end_date is None


def test_position_epoch_sentinel_end_date_raises() -> None:
    with pytest.raises(ValidationError):
        _position(end_date="1970-01-01")


# 3. wallet address


@pytest.mark.parametrize("bad", [W.upper().replace("0X", "0x"), W[2:]])
def test_bad_wallet_address_raises_on_every_payload(bad: str) -> None:
    with pytest.raises(ValidationError):
        WalletPositionsPayload(wallet=bad, since=None, capped=False, positions=())
    with pytest.raises(ValidationError):
        WalletTradesPayload(wallet=bad, since=None, capped=False, trades=())
    with pytest.raises(ValidationError):
        WalletScore(wallet=bad, score=Decimal("0.1"), n_markets=1, capped=False)


# 4. uniqueness


def test_positions_payload_duplicate_token_raises_and_empty_builds() -> None:
    p = _position()
    with pytest.raises(ValidationError):
        WalletPositionsPayload(wallet=W, since=None, capped=False, positions=(p, p))
    other_run = _position(run="REDEEMABLE")  # same token_id, different run: still a duplicate
    with pytest.raises(ValidationError):
        WalletPositionsPayload(wallet=W, since=None, capped=False, positions=(p, other_run))
    empty = WalletPositionsPayload(wallet=W, since=None, capped=True, positions=())
    assert empty.positions == ()


def test_trades_payload_identical_trades_raise_but_distinct_key_builds() -> None:
    a = _trade()
    with pytest.raises(ValidationError):
        WalletTradesPayload(wallet=W, since=None, capped=False, trades=(a, a))
    b = _trade(size="1")  # same tx, different size: a different key
    ok = WalletTradesPayload(wallet=W, since=None, capped=False, trades=(a, b))
    assert len(ok.trades) == 2


def test_trade_rejects_float_and_zero_size() -> None:
    with pytest.raises(ValidationError):
        _trade(price=0.48)
    with pytest.raises(ValidationError):
        _trade(size="0")


# 5. smart set ordering


def _ws(wallet: str, score: str) -> WalletScore:
    return WalletScore(wallet=wallet, score=Decimal(score), n_markets=3, capped=False)


def _set(*wallets: WalletScore) -> SmartWalletSetPayload:
    return SmartWalletSetPayload(
        definition_id="sports_pnl", version="1", as_of=T0, candidates=5, wallets=wallets
    )


def test_smart_set_duplicate_wallet_raises() -> None:
    with pytest.raises(ValidationError):
        _set(_ws(W1, "0.2"), _ws(W1, "0.1"))


def test_smart_set_out_of_order_raises() -> None:
    with pytest.raises(ValidationError):
        _set(_ws(W1, "0.1"), _ws(W2, "0.2"))


def test_smart_set_equal_scores_must_be_wallet_ascending() -> None:
    assert len(_set(_ws(W1, "0.1"), _ws(W2, "0.1")).wallets) == 2
    with pytest.raises(ValidationError):
        _set(_ws(W2, "0.1"), _ws(W1, "0.1"))


def test_smart_set_negative_n_markets_raises() -> None:
    with pytest.raises(ValidationError):
        WalletScore(wallet=W1, score=Decimal("0.1"), n_markets=-1, capped=False)


# 6. closes


def test_close_price_none_iff_source_none() -> None:
    with pytest.raises(ValidationError):
        _close(source="none", price="0.5")
    with pytest.raises(ValidationError):
        _close(source="band_mid", price=None)
    assert _close(source="none", price=None).price is None


def test_closes_payload_duplicate_token_or_empty_raises() -> None:
    c = _close()
    with pytest.raises(ValidationError):
        ClosesResolvedPayload(closes=(c, c))
    with pytest.raises(ValidationError):
        ClosesResolvedPayload(closes=())


# 7. names (title, outcome) are optional: bodies stored before them still decode


@pytest.mark.parametrize(
    ("name", "rows"),
    [
        ("wallet.positions_fetched.json", "positions"),
        ("wallet.trades_fetched.json", "trades"),
        ("wallet.trade_seen.json", "fills"),
    ],
)
def test_body_without_names_decodes_with_none(name: str, rows: str) -> None:
    body = _golden(name)
    for row in body["payload"][rows]:
        row.pop("title", None)
        row.pop("outcome", None)
    event = parse_event(json.dumps(body))
    got = getattr(event.payload, rows)
    assert got and all(r.title is None and r.outcome is None for r in got)
