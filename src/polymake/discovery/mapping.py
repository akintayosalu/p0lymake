"""Pure mapper from Gamma event/market objects to discovery observations.

Plan: docs/plans/phase1-discovery.md step S5 (decisions OD2, OD9, OD11; facts F-K,
F-GID, F-COMP, F-OUT, F-LIQ, F-TYPE in ``tests/fixtures/gamma/README.md``).

Main and companion events are mapped the same way; a game's markets are linked by the
parent event's ``gameId``.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, cast

from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.gamma_parse import (
    GammaParseError,
    parse_decimal_str,
    parse_json_list,
    parse_kickoff,
)
from polymake.discovery.model import LeagueRef, MarketObservation, Rejected
from polymake.events.market import MarketInfo, OutcomeToken

__all__ = [
    "EVENT_WITHOUT_MARKETS",
    "UNPARSEABLE_KICKOFF",
    "ExtractResult",
    "extract_observations",
    "gamma_id_str",
    "map_by_id_market",
    "map_market",
]

UNPARSEABLE_KICKOFF = "unparseable_kickoff"
"""Warning key in ``ExtractResult.warnings``: a market's ``gameStartTime`` was not F-K."""

EVENT_WITHOUT_MARKETS = "event_without_markets"
"""Warning key in ``ExtractResult.warnings``: an event's ``markets`` was missing or not a list."""


@dataclass(frozen=True, slots=True)
class ExtractResult:
    """Observations from a list of events, plus reject and warning counts."""

    observations: tuple[MarketObservation, ...] = ()
    rejected: Counter[str] = field(default_factory=Counter[str])
    """Keyed by ``Rejected.reason``."""
    warnings: Counter[str] = field(default_factory=Counter[str])
    """E.g. ``"unparseable_kickoff"``."""
    type_excluded_ids: frozenset[str] = frozenset()
    """Ids of the markets rejected as ``market_type_excluded`` (OD18b)."""
    seen_ids: frozenset[str] = frozenset()
    """Every market id in the input, whether mapped or rejected."""


def gamma_id_str(value: object) -> str | None:
    """A Gamma id as a string: a non-empty string verbatim, or an integer in decimal."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _opt_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _neg_risk(event_value: object, market_value: object) -> bool | None:
    """OQ1c: ``True`` if either ``negRisk`` is the JSON boolean true, ``False`` if neither is
    true and at least one is the boolean false, else ``None`` (non-booleans do not count)."""
    flags = [v for v in (event_value, market_value) if isinstance(v, bool)]
    if not flags:
        return None
    return any(flags)


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _outcome_prices(value: object, expected: int) -> tuple[Decimal, ...] | None:
    """``outcomePrices`` as exact decimals, or ``None`` if missing, malformed, or not
    ``expected`` long (one price per token, so a winner can be read by index)."""
    try:
        texts = parse_json_list(value)
    except GammaParseError:
        return None
    if len(texts) != expected:
        return None
    prices: list[Decimal] = []
    for text in texts:
        price = parse_decimal_str(text)
        if price is None:
            return None
        prices.append(price)
    return tuple(prices)


def _liquidity(value: object) -> Decimal | None:
    """The string ``liquidity`` field (F-LIQ); negative values are treated as unknown."""
    result = parse_decimal_str(value)
    return result if result is not None and result >= 0 else None


def map_market(
    market: Mapping[str, Any],
    *,
    event: Mapping[str, Any],
    league: LeagueRef,
    cfg: DiscoveryConfig,
) -> MarketObservation | Rejected:
    """Map one Gamma market (inside ``event``) to an observation, or reject it.

    Checks run in this order: not a game market, type excluded, missing field,
    unparseable token/outcome lists, outcome/token mismatch.

    ``neg_risk`` combines the event's and the market's ``negRisk`` (OQ1c, book storage D1):
    true if either is boolean true, false if neither is but one is boolean false, else ``None``.
    """
    market_id = gamma_id_str(market.get("id"))

    market_type = market.get("sportsMarketType")
    if not isinstance(market_type, str) or not market_type:
        return Rejected(market_id=market_id, reason="not_game_market")
    if market_type not in cfg.market_types:
        return Rejected(market_id=market_id, reason="market_type_excluded")

    condition_id = market.get("conditionId")
    question = market.get("question")
    closed = market.get("closed")
    archived = market.get("archived")
    raw_outcomes = market.get("outcomes")
    raw_tokens = market.get("clobTokenIds")
    if (
        market_id is None
        or not isinstance(condition_id, str)
        or not condition_id
        or not isinstance(question, str)
        or not isinstance(closed, bool)
        or not isinstance(archived, bool)
        or raw_outcomes is None
        or raw_tokens is None
    ):
        return Rejected(market_id=market_id, reason="missing_field")

    try:
        outcome_names = parse_json_list(raw_outcomes)
        token_ids = parse_json_list(raw_tokens)
    except GammaParseError:
        return Rejected(market_id=market_id, reason="unparseable")
    if not token_ids or not outcome_names:
        return Rejected(market_id=market_id, reason="missing_field")
    if len(token_ids) != len(outcome_names):
        return Rejected(market_id=market_id, reason="outcome_token_mismatch")

    try:
        game_start_at = parse_kickoff(market.get("gameStartTime"))
        kickoff_unparseable = False
    except GammaParseError:
        game_start_at = None
        kickoff_unparseable = True

    info = MarketInfo(
        market_id=market_id,
        condition_id=condition_id,
        slug=_opt_str(market.get("slug")),
        question=question,
        sport=league.sport,
        outcomes=tuple(
            OutcomeToken(token_id=token, outcome=name)
            for name, token in zip(outcome_names, token_ids, strict=True)
        ),
        game_start_at=game_start_at,
        liquidity=_liquidity(market.get("liquidity")),
        event_slug=_opt_str(event.get("slug")),
        accepting_orders=_opt_bool(market.get("acceptingOrders")),
        league=league.code,
        game_id=gamma_id_str(event.get("gameId")),
        sports_market_type=market_type,
        protocol_version=_opt_str(market.get("version")),
        neg_risk=_neg_risk(event.get("negRisk"), market.get("negRisk")),
    )
    return MarketObservation(
        info=info,
        active=_opt_bool(market.get("active")),
        closed=closed,
        archived=archived,
        outcome_prices=_outcome_prices(market.get("outcomePrices"), len(token_ids)),
        uma_resolution_status=_opt_str(market.get("umaResolutionStatus")),
        kickoff_unparseable=kickoff_unparseable,
        raw=json.dumps(market, ensure_ascii=False, separators=(",", ":")),
    )


def map_by_id_market(
    market: Mapping[str, Any],
    *,
    league: LeagueRef,
    cfg: DiscoveryConfig,
) -> MarketObservation | Rejected:
    """Map one market of a by-id body (F-ID): ``map_market`` with ``events[0]`` as its event.

    A market whose ``events`` is missing, empty, not a list, or whose first item is not an
    object is ``Rejected("missing_field")``.
    """
    events = market.get("events")
    if not isinstance(events, list) or not events:
        return Rejected(market_id=gamma_id_str(market.get("id")), reason="missing_field")
    parent = cast("list[object]", events)[0]
    if not isinstance(parent, dict):
        return Rejected(market_id=gamma_id_str(market.get("id")), reason="missing_field")
    return map_market(market, event=cast("dict[str, Any]", parent), league=league, cfg=cfg)


def _markets_of(event: Mapping[str, Any]) -> list[object] | None:
    markets = event.get("markets")
    return cast("list[object]", markets) if isinstance(markets, list) else None


def extract_observations(
    event_items: Iterable[Mapping[str, Any]],
    *,
    league: LeagueRef,
    cfg: DiscoveryConfig,
) -> ExtractResult:
    """Map every market of every event, in input order.

    The first occurrence of a market id wins; later duplicates are neither mapped
    nor counted. A market that is not a JSON object is counted as ``unparseable``.
    An event whose ``markets`` is missing or not a list adds one
    ``event_without_markets`` warning; ``markets: []`` adds nothing.
    """
    observations: list[MarketObservation] = []
    rejected: Counter[str] = Counter()
    warnings: Counter[str] = Counter()
    seen: set[str] = set()
    type_excluded: set[str] = set()
    for event in event_items:
        markets = _markets_of(event)
        if markets is None:
            warnings[EVENT_WITHOUT_MARKETS] += 1
            continue
        for item in markets:
            if not isinstance(item, dict):
                rejected["unparseable"] += 1
                continue
            market = cast("dict[str, Any]", item)
            market_id = gamma_id_str(market.get("id"))
            if market_id is not None:
                if market_id in seen:
                    continue
                seen.add(market_id)
            result = map_market(market, event=event, league=league, cfg=cfg)
            if isinstance(result, Rejected):
                rejected[result.reason] += 1
                if result.reason == "market_type_excluded" and result.market_id is not None:
                    type_excluded.add(result.market_id)
                continue
            if result.kickoff_unparseable:
                warnings[UNPARSEABLE_KICKOFF] += 1
            observations.append(result)
    return ExtractResult(
        observations=tuple(observations),
        rejected=rejected,
        warnings=warnings,
        type_excluded_ids=frozenset(type_excluded),
        seen_ids=frozenset(seen),
    )
