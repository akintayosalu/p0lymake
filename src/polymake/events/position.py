"""A paper position closed by the market's result.

The watcher emits one per open position when its market resolves: every remaining share
pays ``payout`` (1 if the token won, 0 if it lost, 0.5 on a 50-50 resolution).

Plan: docs/plans/phase4-paper.md section 2.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from polymake.events.base import EventBase
from polymake.events.primitives import PositiveSize, Price

__all__ = ["PositionSettled", "PositionSettledPayload"]


class PositionSettledPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    portfolio: str = Field(min_length=1)
    entry_intent_id: UUID
    token_id: str
    condition_id: str
    shares: PositiveSize
    payout: Price


class PositionSettled(EventBase):
    type: Literal["position.settled"] = "position.settled"
    schema_version: Literal[1] = 1
    payload: PositionSettledPayload
