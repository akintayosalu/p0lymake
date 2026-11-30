"""Shared builders for the S7 and S8 tests (synthetic inputs only).

Plan: docs/plans/phase1-discovery.md steps S7 and S8. Config values are explicit,
not defaults: H = 7d, W = 48h, E = 12h, R = 7d (poll interval P = 1h).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.lifecycle import StepResult, step
from polymake.discovery.model import (
    DiscoveredOut,
    MarketObservation,
    Track,
    TransitionOut,
)
from polymake.events.market import LifecyclePayload, MarketInfo, OutcomeToken
from polymake.events.primitives import LifecycleState, Sport
from tests.conftest import T0

H = timedelta(days=7)
W = timedelta(hours=48)
E = timedelta(hours=12)
P = timedelta(hours=1)
R = timedelta(days=7)

TOKENS = (
    OutcomeToken(token_id="tok-a", outcome="Home"),
    OutcomeToken(token_id="tok-b", outcome="Away"),
)
THREE_TOKENS = (*TOKENS, OutcomeToken(token_id="tok-c", outcome="Draw"))

S = LifecycleState


def make_cfg(
    *,
    watch: timedelta = W,
    entry: timedelta = E,
    horizon: timedelta = H,
    timeout: timedelta = R,
) -> DiscoveryConfig:
    return DiscoveryConfig(
        horizon=horizon,
        watch_lead=watch,
        entry_lead=entry,
        poll_interval=P,
        resolution_timeout=timeout,
    )


CFG = make_cfg()


def make_info(
    *,
    kickoff: datetime | None,
    accepting: bool | None = True,
    outcomes: tuple[OutcomeToken, ...] = TOKENS,
    market_id: str = "m1",
) -> MarketInfo:
    return MarketInfo(
        market_id=market_id,
        condition_id="0xcond1",
        slug="nba-aaa-bbb",
        question="Will Home win?",
        sport=Sport.NBA,
        outcomes=outcomes,
        game_start_at=kickoff,
        liquidity=None,
        event_slug=None,
        accepting_orders=accepting,
    )


def make_obs(
    *,
    kickoff: datetime | None,
    accepting: bool | None = True,
    closed: bool = False,
    archived: bool = False,
    prices: tuple[str, ...] | None = ("0.6", "0.4"),
    unparseable: bool = False,
    outcomes: tuple[OutcomeToken, ...] = TOKENS,
) -> MarketObservation:
    return MarketObservation(
        info=make_info(kickoff=kickoff, accepting=accepting, outcomes=outcomes),
        active=not closed,
        closed=closed,
        archived=archived,
        outcome_prices=None if prices is None else tuple(Decimal(p) for p in prices),
        uma_resolution_status=None,
        kickoff_unparseable=unparseable,
        raw="{}",
    )


def make_track(
    *,
    state: LifecycleState,
    kickoff: datetime | None,
    accepting: bool | None = True,
    closed_since: datetime | None = None,
    outcomes: tuple[OutcomeToken, ...] = TOKENS,
) -> Track:
    return Track(
        info=make_info(kickoff=kickoff, accepting=accepting, outcomes=outcomes),
        state=state,
        game_start_at=kickoff,
        accepting_orders=accepting,
        closed_since=closed_since,
        last_event_id=None,
    )


def to_payload(out: TransitionOut) -> LifecyclePayload:
    """Build the real payload (S8 criterion 24); raises if L1 to L7 are broken."""
    data: dict[str, Any] = out.model_dump(exclude={"from_observation"})
    return LifecyclePayload(**data)


def run(
    track: Track | None,
    obs: MarketObservation | None,
    now: datetime,
    cfg: DiscoveryConfig = CFG,
) -> StepResult:
    """Call ``step`` and check every transition builds a valid payload (criterion 24)."""
    result = step(track, obs, now=now, cfg=cfg)
    for out in result.outputs:
        if isinstance(out, TransitionOut):
            to_payload(out)
    return result


def transitions(result: StepResult) -> list[TransitionOut]:
    return [o for o in result.outputs if isinstance(o, TransitionOut)]


def only_transition(result: StepResult) -> TransitionOut:
    assert len(result.outputs) == 1, result.outputs
    out = result.outputs[0]
    assert isinstance(out, TransitionOut)
    return out


def edges(result: StepResult) -> list[tuple[str, LifecycleState | None, LifecycleState | None]]:
    """Compact view: (output kind, from_state, to_state)."""
    view: list[tuple[str, LifecycleState | None, LifecycleState | None]] = []
    for o in result.outputs:
        if isinstance(o, DiscoveredOut):
            view.append(("discovered", None, None))
        else:
            view.append(("transition", o.from_state, o.to_state))
    return view


__all__ = [
    "CFG",
    "T0",
    "THREE_TOKENS",
    "TOKENS",
    "E",
    "H",
    "P",
    "R",
    "W",
    "edges",
    "make_cfg",
    "make_info",
    "make_obs",
    "make_track",
    "only_transition",
    "run",
    "to_payload",
    "transitions",
]
