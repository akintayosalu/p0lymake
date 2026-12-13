"""Market discovery and lifecycle events.

Plan: docs/plans/phase1-foundation.md section 2.3 (decisions O6, O11) and
docs/plans/phase1-discovery.md section 2.1 (decisions OD8, OD9).
"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polymake.events.base import EventBase
from polymake.events.primitives import (
    LifecycleState,
    ResolutionKind,
    Size,
    Sport,
    UtcDatetime,
)

__all__ = [
    "LifecyclePayload",
    "MarketDiscovered",
    "MarketDiscoveredPayload",
    "MarketInfo",
    "MarketLifecycleChanged",
    "OutcomeToken",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class OutcomeToken(BaseModel):
    model_config = _FROZEN

    token_id: str
    outcome: str


class MarketInfo(BaseModel):
    model_config = _FROZEN

    market_id: str
    condition_id: str
    slug: str | None
    question: str
    sport: Sport
    outcomes: tuple[OutcomeToken, ...] = Field(min_length=1)
    game_start_at: UtcDatetime | None
    """Gamma ``gameStartTime`` (see docs/polymarket/gamma-sports-markets.md)."""
    liquidity: Size | None
    event_slug: str | None
    accepting_orders: bool | None
    league: str | None = None
    """The ``/sports`` ``sport`` code the market was listed under (e.g. ``"epl"``)."""
    game_id: str | None = None
    """Gamma event ``gameId`` as a decimal string (F-GID); groups one game's markets."""
    sports_market_type: str | None = None
    """Gamma market ``sportsMarketType``, verbatim (F-TYPE). Not an enum."""
    protocol_version: str | None = None
    """Gamma market ``version`` (``"v1"`` / ``"v2"``), verbatim (OD9). Not an enum."""
    neg_risk: bool | None = None
    """Gamma event ``negRisk``; ``None`` when unknown (book-storage BS24). Decides which
    outcome books market data records (BS15)."""


class MarketDiscoveredPayload(BaseModel):
    model_config = _FROZEN

    market: MarketInfo
    raw: str | None = None
    """Verbatim source message (O6, CF3)."""


class MarketDiscovered(EventBase):
    type: Literal["market.discovered"] = "market.discovered"
    schema_version: Literal[1] = 1
    payload: MarketDiscoveredPayload


class LifecyclePayload(BaseModel):
    """A lifecycle transition or attribute update.

    Enforces shape rules L1 to L3 and L5 to L7 only (L4 was removed by OD8);
    which transitions are allowed is the discovery component's concern.
    """

    model_config = _FROZEN

    market_id: str
    condition_id: str
    from_state: LifecycleState | None = None
    to_state: LifecycleState
    reason: str | None = None
    accepting_orders: bool | None = None
    """``False`` while not ``RESOLVED`` means suspended or not tradable (O11)."""
    previous_game_start_at: UtcDatetime | None = None
    new_game_start_at: UtcDatetime | None = None
    resolution_kind: ResolutionKind | None = None
    winning_token_id: str | None = None
    winning_outcome: str | None = None
    raw: str | None = None
    """Verbatim source message (O6, CF3)."""

    @model_validator(mode="after")
    def _check_rules(self) -> Self:
        problems = _lifecycle_problems(self)
        if problems:
            raise ValueError("; ".join(problems))
        return self


def _lifecycle_problems(p: LifecyclePayload) -> list[str]:
    """Return every rule violation (L1 to L3, L5 to L7) for a lifecycle payload."""
    problems: list[str] = []
    # L1
    if p.from_state is None and p.to_state is not LifecycleState.DISCOVERED:
        problems.append("L1: from_state may be None only when to_state is 'discovered'")
    # L2
    if p.from_state is LifecycleState.RESOLVED:
        problems.append("L2: 'resolved' is terminal; from_state cannot be 'resolved'")
    # L3 (amended by OD8): "kickoff was T, now unknown" counts as a start change.
    if p.from_state is not None and p.from_state == p.to_state:
        start_changed = (
            p.new_game_start_at is not None and p.new_game_start_at != p.previous_game_start_at
        ) or (p.previous_game_start_at is not None and p.new_game_start_at is None)
        if not start_changed and p.accepting_orders is None:
            problems.append("L3: a same-state event needs a game start change or accepting_orders")
    # L4 was removed by OD8: previous_game_start_at with new_game_start_at=None is allowed.
    # L5
    if p.to_state is LifecycleState.RESOLVED:
        if p.resolution_kind is None:
            problems.append("L5: resolution_kind is required when to_state is 'resolved'")
    elif p.resolution_kind is not None:
        problems.append("L5: resolution_kind must be None unless to_state is 'resolved'")
    # L6
    if p.resolution_kind is ResolutionKind.NORMAL:
        if p.winning_token_id is None:
            problems.append("L6: winning_token_id is required for a 'normal' resolution")
    elif p.winning_token_id is not None or p.winning_outcome is not None:
        problems.append("L6: a winner may be set only for a 'normal' resolution")
    # L7 (OD8)
    if p.to_state is LifecycleState.RESOLVED and p.accepting_orders is True:
        problems.append("L7: accepting_orders must be False or None when to_state is 'resolved'")
    return problems


class MarketLifecycleChanged(EventBase):
    type: Literal["market.lifecycle_changed"] = "market.lifecycle_changed"
    schema_version: Literal[1] = 1
    payload: LifecyclePayload
