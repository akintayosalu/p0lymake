"""S6: resolution derivation (plan docs/plans/phase1-discovery.md step S6, decision OD7).

Observations come from the curated closed-market fixtures (tests/fixtures/gamma/, S2) with
only ``outcomePrices``, ``closed`` or ``archived`` overridden. They are built by hand here
because the S5 mapper is a separate step; the fields follow F-OUT and F-RES in the fixtures
README (``outcomes``, ``clobTokenIds`` and ``outcomePrices`` are JSON-encoded strings).
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polymake.discovery.model import Final, MarketObservation, NotClosed, Pending
from polymake.discovery.resolution import derive_resolution
from polymake.events.market import MarketInfo, OutcomeToken
from polymake.events.primitives import ResolutionKind, Sport

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "gamma"


def _markets(name: str) -> list[dict[str, Any]]:
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text())
    return [m for e in data["events"] for m in e["markets"]]


class _Keep:
    """Sentinel: keep the fixture's own value."""


_KEEP = _Keep()


def _obs_from(
    market: dict[str, Any],
    *,
    prices: tuple[str, ...] | str | None = "keep",
    closed: bool | None = None,
    archived: bool | None = None,
    uma: str | _Keep | None = _KEEP,
) -> MarketObservation:
    outcomes: list[str] = json.loads(market["outcomes"])
    tokens: list[str] = json.loads(market["clobTokenIds"])
    raw_prices: list[str] = json.loads(market["outcomePrices"])
    if prices == "keep":
        parsed: tuple[Decimal, ...] | None = tuple(Decimal(p) for p in raw_prices)
    elif prices is None:
        parsed = None
    else:
        assert isinstance(prices, tuple)
        parsed = tuple(Decimal(p) for p in prices)
    info = MarketInfo(
        market_id=str(market["id"]),
        condition_id=market["conditionId"],
        slug=None,
        question=market["question"],
        sport=Sport.NBA,
        outcomes=tuple(
            OutcomeToken(token_id=t, outcome=o) for t, o in zip(tokens, outcomes, strict=True)
        ),
        game_start_at=None,
        liquidity=None,
        event_slug=None,
        accepting_orders=False,
    )
    return MarketObservation(
        info=info,
        active=market.get("active"),
        closed=market["closed"] if closed is None else closed,
        archived=market["archived"] if archived is None else archived,
        outcome_prices=parsed,
        uma_resolution_status=market["umaResolutionStatus"] if isinstance(uma, _Keep) else uma,
        kickoff_unparseable=False,
        raw="{}",
    )


NBA = _markets("closed_nba.json")
NFL = _markets("closed_nfl.json")


def _two_way() -> dict[str, Any]:
    """A closed NBA two-outcome market (team names), as captured."""
    for m in NBA:
        if len(json.loads(m["outcomes"])) == 2:
            return m
    raise AssertionError("no two-outcome market in closed_nba.json")


def _three_way_obs(prices: tuple[str, ...]) -> MarketObservation:
    base = _obs_from(_two_way(), prices=("0", "0"))
    info = base.info.model_copy(
        update={
            "outcomes": (*base.info.outcomes, OutcomeToken(token_id="tok-draw", outcome="Draw"))
        }
    )
    return base.model_copy(
        update={"info": info, "outcome_prices": tuple(Decimal(p) for p in prices), "closed": True}
    )


# Criterion 1
@pytest.mark.parametrize("prices", [("1", "0"), ("0", "1"), ("0.5", "0.5"), ("0.3", "0.7"), None])
def test_c1_not_closed_not_archived_is_not_closed(prices: tuple[str, ...] | None) -> None:
    obs = _obs_from(_two_way(), prices=prices, closed=False, archived=False)
    assert derive_resolution(obs) == NotClosed()


# Criterion 2
def test_c2_final_prices_first_outcome_wins() -> None:
    obs = _obs_from(_two_way(), prices=("1", "0"), closed=True)
    toks = obs.info.outcomes
    assert derive_resolution(obs) == Final(
        kind=ResolutionKind.NORMAL,
        winning_token_id=toks[0].token_id,
        winning_outcome=toks[0].outcome,
    )


def test_c2_final_prices_second_outcome_wins() -> None:
    obs = _obs_from(_two_way(), prices=("0", "1"), closed=True)
    toks = obs.info.outcomes
    assert derive_resolution(obs) == Final(
        kind=ResolutionKind.NORMAL,
        winning_token_id=toks[1].token_id,
        winning_outcome=toks[1].outcome,
    )


def test_c2_three_outcomes_third_wins() -> None:
    obs = _three_way_obs(("0", "0", "1"))
    result = derive_resolution(obs)
    assert result == Final(
        kind=ResolutionKind.NORMAL, winning_token_id="tok-draw", winning_outcome="Draw"
    )


# Criterion 3
def test_c3_decimal_equality_counts_as_final() -> None:
    obs = _obs_from(_two_way(), prices=("1.000", "0.000"), closed=True)
    result = derive_resolution(obs)
    assert isinstance(result, Final)
    assert result.kind is ResolutionKind.NORMAL
    assert result.winning_token_id == obs.info.outcomes[0].token_id


# Criterion 4
@pytest.mark.parametrize("prices", [("0.97", "0.03"), ("1", "1"), ("0", "0"), ("0.999", "0.001")])
def test_c4_not_exactly_one_and_zeros_is_pending(prices: tuple[str, ...]) -> None:
    obs = _obs_from(_two_way(), prices=prices, closed=True)
    assert derive_resolution(obs) == Pending()


def test_c4_one_and_nonzero_rest_is_pending() -> None:
    assert derive_resolution(_three_way_obs(("1", "0.01", "0"))) == Pending()
    assert derive_resolution(_three_way_obs(("1", "1", "0"))) == Pending()


# Criterion 5 (OD7 / F-50)
def test_c5_half_half_is_pending_while_f50_unsettled() -> None:
    obs = _obs_from(_two_way(), prices=("0.5", "0.5"), closed=True)
    assert derive_resolution(obs) == Pending()


def test_c5_half_half_on_a_real_settled_nfl_market_is_pending_while_f50_unsettled() -> None:
    halves = [m for m in NFL if json.loads(m["outcomePrices"]) == ["0.5", "0.5"]]
    assert len(halves) == 2
    for m in halves:
        assert derive_resolution(_obs_from(m)) == Pending()


@pytest.mark.xfail(strict=True, reason="F-50 unsettled")
def test_c5_half_half_becomes_fifty_fifty_once_f50_is_settled() -> None:
    # Placeholder representation: F-50 only has a partial hint (S2: ["0.5","0.5"] on settled
    # NFL quarter moneylines). Update this test when F-50 records the settled representation.
    obs = _obs_from(_two_way(), prices=("0.5", "0.5"), closed=True)
    assert derive_resolution(obs) == Final(
        kind=ResolutionKind.FIFTY_FIFTY, winning_token_id=None, winning_outcome=None
    )


# Criterion 6
@pytest.mark.parametrize("prices", [None, ()])
def test_c6_missing_or_empty_prices_with_closed_is_pending(prices: tuple[str, ...] | None) -> None:
    obs = _obs_from(_two_way(), prices=prices, closed=True)
    assert derive_resolution(obs) == Pending()


# Criterion 7
def test_c7_every_final_priced_closed_nba_market_resolves_normal() -> None:
    checked = 0
    for m in NBA:
        raw = [Decimal(p) for p in json.loads(m["outcomePrices"])]
        if sorted(raw) != [Decimal(0)] * (len(raw) - 1) + [Decimal(1)]:
            continue
        obs = _obs_from(m)
        winner = raw.index(Decimal(1))
        toks = json.loads(m["clobTokenIds"])
        names = json.loads(m["outcomes"])
        assert derive_resolution(obs) == Final(
            kind=ResolutionKind.NORMAL,
            winning_token_id=toks[winner],
            winning_outcome=names[winner],
        )
        checked += 1
    assert checked == len(NBA) == 32
    assert any(json.loads(m["outcomePrices"]) == ["1", "0"] for m in NBA)
    assert any(json.loads(m["outcomePrices"]) == ["0", "1"] for m in NBA)


def test_c7_every_final_priced_closed_nfl_market_resolves_normal() -> None:
    finals = [m for m in NFL if json.loads(m["outcomePrices"]) != ["0.5", "0.5"]]
    assert len(finals) == 30
    for m in finals:
        result = derive_resolution(_obs_from(m))
        assert isinstance(result, Final)
        assert result.kind is ResolutionKind.NORMAL


# OD14 = C: the winner comes from prices only; umaResolutionStatus is ignored.
@pytest.mark.parametrize("uma", ["proposed", None, "resolved"])
def test_od14_final_prices_give_normal_whatever_the_uma_status(uma: str | None) -> None:
    obs = _obs_from(_two_way(), prices=("1", "0"), closed=True, uma=uma)
    toks = obs.info.outcomes
    assert derive_resolution(obs) == Final(
        kind=ResolutionKind.NORMAL,
        winning_token_id=toks[0].token_id,
        winning_outcome=toks[0].outcome,
    )


def test_od14_resolved_status_with_half_half_prices_is_pending_while_f50_unsettled() -> None:
    obs = _obs_from(_two_way(), prices=("0.5", "0.5"), closed=True, uma="resolved")
    assert derive_resolution(obs) == Pending()


# Archived (S8 criterion 20 relies on this): archived counts like closed.
def test_archived_with_final_prices_is_final() -> None:
    obs = _obs_from(_two_way(), prices=("0", "1"), closed=False, archived=True)
    result = derive_resolution(obs)
    assert isinstance(result, Final)
    assert result.winning_token_id == obs.info.outcomes[1].token_id


def test_archived_with_non_final_prices_is_pending() -> None:
    obs = _obs_from(_two_way(), prices=("0.97", "0.03"), closed=False, archived=True)
    assert derive_resolution(obs) == Pending()
