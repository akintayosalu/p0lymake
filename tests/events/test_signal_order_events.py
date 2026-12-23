"""Signal and order events (docs/plans/phase3-signals.md, step C1)."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from polymake.events.order import (
    FillLevel,
    OrderFilledPayload,
    OrderIntentPayload,
)
from polymake.events.signal import (
    SmartFlowSignal,
    WalletTradeSeen,
    WalletTradeSeenPayload,
    group_fills,
)
from polymake.events.wallet import WalletTrade

GOLDEN = Path(__file__).resolve().parent.parent / "fixtures" / "events" / "golden"
W = "0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e"


def _golden(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / name).read_text())


def _trade(**over: Any) -> WalletTrade:
    row = _golden("wallet.trades_fetched.json")["payload"]["trades"][0]
    return WalletTrade.model_validate({**row, **over})


_AT = _trade().at


def _seen(fills: list[WalletTrade], seen_at: Any = None) -> WalletTradeSeenPayload:
    return WalletTradeSeenPayload(
        wallet=W,
        fills=tuple(fills),
        seen_at=seen_at if seen_at is not None else _AT + timedelta(seconds=170),
    )


def _intent(**over: Any) -> OrderIntentPayload:
    return OrderIntentPayload.model_validate(
        {**_golden("strategy.order_intent.json")["payload"], **over}
    )


# 2. trade seen: one order


@pytest.mark.parametrize(
    ("fills", "seen_at"),
    [
        ([], None),
        ([_trade(), _trade(token_id="other")], None),
        ([_trade(), _trade(side="SELL")], None),
        ([_trade(), _trade(tx_hash="0xbeef")], None),
        ([_trade(tx_hash=""), _trade(tx_hash="", at=_AT + timedelta(seconds=1))], None),
        ([_trade(), _trade(at=_AT + timedelta(seconds=5))], _AT + timedelta(seconds=4)),
    ],
    ids=["no-fills", "token", "side", "tx", "empty-tx-other-at", "seen-before-at"],
)
def test_trade_seen_rejects_mixed_or_early(fills: list[WalletTrade], seen_at: Any) -> None:
    with pytest.raises(ValidationError):
        _seen(fills, seen_at)


def test_trade_seen_derives_order_values() -> None:
    later = _AT + timedelta(seconds=2)
    p = _seen([_trade(price="0.40", size="100"), _trade(price="0.44", size="300", at=later)])
    assert (p.size, p.vwap, p.at) == (Decimal("400"), Decimal("0.43"), later)
    assert (p.token_id, p.condition_id, p.side) == (_trade().token_id, _trade().condition_id, "BUY")


def test_event_ts_must_equal_seen_at() -> None:
    for name, cls in (
        ("wallet.trade_seen.json", WalletTradeSeen),
        ("signal.smart_flow.json", SmartFlowSignal),
    ):
        data = _golden(name)
        data["ts"] = "2026-12-16T09:00:00.000000+00:00"
        with pytest.raises(ValidationError):
            cls.model_validate(data)


# 3. group_fills


def test_group_fills_groups_by_tx_token_side() -> None:
    a = _trade(size="1")
    b = _trade(size="2")
    c = _trade(tx_hash="0xbeef", at=_AT + timedelta(seconds=9))
    assert group_fills([c, a, b]) == [(a, b), (c,)]


@pytest.mark.parametrize(
    ("over", "groups"),
    [
        ({}, 1),
        ({"at": _AT + timedelta(seconds=1)}, 2),
        ({"side": "SELL"}, 2),
        ({"token_id": "other"}, 2),
    ],
)
def test_group_fills_empty_tx_needs_same_at(over: dict[str, Any], groups: int) -> None:
    rows = [_trade(tx_hash=""), _trade(tx_hash="", **over)]
    assert len(group_fills(rows)) == groups


# 4. order intent


@pytest.mark.parametrize(
    "over",
    [
        {"exit_plan": None},
        {"closes": str(UUID(int=1))},
        {"purpose": "exit", "closes": str(UUID(int=1))},
        {"purpose": "exit", "exit_plan": None, "closes": None},
        {"limit_price": 0.49},
        {"size": "10.005"},
        {"size": "1.538462"},
    ],
    ids=[
        "entry-no-plan",
        "entry-closes",
        "exit-with-plan",
        "exit-no-closes",
        "float",
        "entry-3dp",
        "entry-6dp",
    ],
)
def test_bad_intent_raises(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _intent(**over)


@pytest.mark.parametrize("size", ["200.00", "1.538462"])
def test_exit_intent_builds_with_filled_size(size: str) -> None:
    p = _intent(
        purpose="exit",
        reason="exit_at",
        side="SELL",
        exit_plan=None,
        closes=str(UUID(int=1)),
        size=size,
    )
    assert (p.closes, p.size) == (UUID(int=1), Decimal(size))


# 5. order filled


def _filled(levels: list[tuple[str, str]], requested: str = "250") -> OrderFilledPayload:
    return OrderFilledPayload.model_validate(
        {
            **_golden("execution.order_filled.json")["payload"],
            "requested_size": requested,
            "levels": [FillLevel(price=Decimal(p), size=Decimal(s)) for p, s in levels],
        }
    )


@pytest.mark.parametrize(
    ("levels", "filled", "avg"),
    [
        ([("0.49", "100"), ("0.50", "150")], "250", "0.496"),
        ([("0.49", "150"), ("0.50", "100")], "250", "0.494"),
        ([("0.49", "100")], "100", "0.49"),
    ],
)
def test_fill_size_and_avg_price(levels: list[tuple[str, str]], filled: str, avg: str) -> None:
    p = _filled(levels)
    assert (p.filled_size, p.avg_price) == (Decimal(filled), Decimal(avg))


@pytest.mark.parametrize("levels", [[], [("0.49", "100"), ("0.50", "150.01")]])
def test_fill_empty_or_over_requested_raises(levels: list[tuple[str, str]]) -> None:
    with pytest.raises(ValidationError):
        _filled(levels)
