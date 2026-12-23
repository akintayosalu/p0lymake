"""Phase 4 event rules: risk verdicts, intent reasons, exit plan bounds."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from polymake.events.order import ExitPlan, OrderIntentPayload
from polymake.events.risk import RiskDecisionPayload

D = Decimal


@pytest.mark.parametrize(
    ("verdict", "approved", "reasons", "ok"),
    [
        ("approved", "100", (), True),
        ("approved", "100", ("per_market",), False),
        ("approved", "60", (), False),
        ("resized", "60", ("per_market",), True),
        ("resized", "60", (), False),
        ("resized", "100", ("total",), False),
        ("resized", "0", ("total",), False),
        ("blocked", "0", ("kill_switch",), True),
        ("blocked", "10", ("daily_loss",), False),
        ("blocked", "0", (), False),
    ],
)
def test_risk_verdict_matches_size_and_reasons(
    verdict: str, approved: str, reasons: tuple[str, ...], ok: bool
) -> None:
    def build() -> RiskDecisionPayload:
        return RiskDecisionPayload.model_validate(
            {
                "intent_id": UUID(int=1),
                "portfolio": "p1",
                "verdict": verdict,
                "requested_size": "100",
                "approved_size": approved,
                "reasons": reasons,
            }
        )

    if ok:
        assert build().approved_size == D(approved)
    else:
        with pytest.raises(ValidationError):
            build()


def _intent(**over: Any) -> OrderIntentPayload:
    base: dict[str, Any] = {
        "purpose": "entry",
        "reason": "entry",
        "portfolio": "p1",
        "strategy_id": "fixed",
        "strategy_version": "2",
        "token_id": "tokA",
        "condition_id": "0xcond1",
        "side": "BUY",
        "size": "100",
        "limit_price": "0.5",
        "exit_plan": {"exit_at": None},
        "closes": None,
    }
    return OrderIntentPayload.model_validate({**base, **over})


@pytest.mark.parametrize(
    ("over", "ok"),
    [
        ({}, True),
        ({"reason": "take_profit"}, False),
        ({"portfolio": ""}, False),
        ({"side": "SELL"}, False),
        (
            {
                "purpose": "exit",
                "reason": "kill",
                "side": "SELL",
                "exit_plan": None,
                "closes": str(UUID(int=1)),
            },
            True,
        ),
        (
            {"purpose": "exit", "reason": "entry", "exit_plan": None, "closes": str(UUID(int=1))},
            False,
        ),
    ],
)
def test_reason_is_entry_exactly_for_entries(over: dict[str, Any], ok: bool) -> None:
    if ok:
        _intent(**over)
    else:
        with pytest.raises(ValidationError):
            _intent(**over)


@pytest.mark.parametrize(
    ("tp", "sl", "ok"),
    [
        (None, None, True),
        ("0.7", None, True),
        ("0.7", "0.3", True),
        ("0.5", "0.5", False),
        ("0.4", "0.6", False),
    ],
)
def test_stop_loss_below_take_profit(tp: str | None, sl: str | None, ok: bool) -> None:
    def build() -> ExitPlan:
        return ExitPlan.model_validate({"exit_at": None, "take_profit": tp, "stop_loss": sl})

    if ok:
        build()
    else:
        with pytest.raises(ValidationError):
            build()
