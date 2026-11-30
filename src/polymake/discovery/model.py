"""Discovery-internal domain values.

Plan: docs/plans/phase1-discovery.md section 2.2 (decisions O8, O9, OD11).

These types never leave ``discovery/``; the bus carries ``MarketDiscovered`` and
``MarketLifecycleChanged`` from ``polymake.events`` instead.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from polymake.events.market import MarketInfo
from polymake.events.primitives import (
    ExactDecimal,
    LifecycleState,
    ResolutionKind,
    Sport,
    UtcDatetime,
)

__all__ = [
    "DiscoveredOut",
    "DiscoveryState",
    "Final",
    "LeagueRef",
    "MarketObservation",
    "NotClosed",
    "Pending",
    "RejectReason",
    "Rejected",
    "Resolution",
    "Track",
    "TransitionOut",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class LeagueRef(BaseModel):
    """A configured league resolved against Gamma ``/sports`` (code to ``primaryTagId``)."""

    model_config = _FROZEN

    code: str
    sport: Sport
    tag_id: int


class MarketObservation(BaseModel):
    """One market as seen in one Gamma response."""

    model_config = _FROZEN

    info: MarketInfo
    active: bool | None
    closed: bool
    archived: bool
    outcome_prices: tuple[ExactDecimal, ...] | None
    """Parsed from Gamma ``outcomePrices``; ``None`` if missing or malformed."""
    uma_resolution_status: str | None
    """Gamma ``umaResolutionStatus``, verbatim (F-RES)."""
    kickoff_unparseable: bool
    """True when ``gameStartTime`` was present but not in the F-K form."""
    raw: str
    """The single Gamma market object, re-serialised compactly in key order (OD11)."""


RejectReason = Literal[
    "not_game_market",
    "market_type_excluded",
    "outcome_token_mismatch",
    "missing_field",
    "unparseable",
]


class Rejected(BaseModel):
    """A Gamma market the mapper did not turn into an observation."""

    model_config = _FROZEN

    market_id: str | None
    reason: RejectReason


class Final(BaseModel):
    """The market has a final resolution."""

    model_config = _FROZEN

    kind: ResolutionKind
    winning_token_id: str | None
    winning_outcome: str | None


class Pending(BaseModel):
    """The market is closed but its resolution is not known yet."""

    model_config = _FROZEN


class NotClosed(BaseModel):
    """The market is not closed."""

    model_config = _FROZEN


Resolution = Final | Pending | NotClosed


class Track(BaseModel):
    """Discovery's state for one market."""

    model_config = _FROZEN

    info: MarketInfo
    state: LifecycleState
    game_start_at: UtcDatetime | None
    accepting_orders: bool | None
    closed_since: UtcDatetime | None
    last_event_id: UUID | None


class DiscoveryState(BaseModel):
    """Every tracked market, keyed by ``market_id``."""

    model_config = _FROZEN

    tracks: Mapping[str, Track]


class DiscoveredOut(BaseModel):
    """Step output: publish ``market.discovered`` for ``info`` with ``raw``."""

    model_config = _FROZEN

    info: MarketInfo
    raw: str


class TransitionOut(BaseModel):
    """Step output: publish one ``market.lifecycle_changed``.

    Carries the ``LifecyclePayload`` fields minus ``raw``, plus ``from_observation``
    (true when the transition came from a Gamma observation, so the publisher
    attaches that observation's ``raw``; false for clock-driven transitions,
    which publish ``raw=None``).

    This model does **not** run the L1 to L7 shape rules. S9 builds the real
    ``LifecyclePayload`` from it, and that is where the rules are enforced.
    """

    model_config = _FROZEN

    market_id: str
    condition_id: str
    from_state: LifecycleState | None = None
    to_state: LifecycleState
    reason: str | None = None
    accepting_orders: bool | None = None
    previous_game_start_at: UtcDatetime | None = None
    new_game_start_at: UtcDatetime | None = None
    resolution_kind: ResolutionKind | None = None
    winning_token_id: str | None = None
    winning_outcome: str | None = None
    from_observation: bool
