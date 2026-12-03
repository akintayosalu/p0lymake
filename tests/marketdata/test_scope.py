"""S8: subscription scope (plan phase1-marketdata.md, MD1, MD2)."""

from __future__ import annotations

import random
from decimal import Decimal

from polymake.events import EventBase, MarketInfo, ResolutionKind
from polymake.marketdata.config import MarketDataConfig, ScopeConfig
from polymake.marketdata.scope import TokenRef, select_markets, tokens_for
from polymake.marketdata.universe import Universe, apply, rehydrate_universe
from tests.marketdata._universe_helpers import discovered, info, lifecycle

CFG = MarketDataConfig()
NONE: frozenset[str] = frozenset()


def build(infos: list[MarketInfo], state: str = "watching") -> Universe:
    events: list[EventBase] = []
    for i in infos:
        events.append(discovered(i))
        events.append(
            lifecycle(i.market_id, from_state=None, to_state="discovered", accepting_orders=True)
        )
        if state != "discovered":
            events.append(lifecycle(i.market_id, from_state="discovered", to_state=state))
    return rehydrate_universe(events)[0]


def game(
    game_id: str,
    *,
    moneylines: int = 1,
    spreads: int = 0,
    totals: int = 0,
    prefix: str = "",
) -> list[MarketInfo]:
    """Lines get distinct liquidities: spreads 1000+i, totals 5000+i (all distinct)."""
    out: list[MarketInfo] = []
    for i in range(moneylines):
        out.append(
            info(
                f"{prefix}ml{i:02d}",
                game_id=game_id,
                sports_market_type="moneyline",
                liquidity=str(900 + i),
            )
        )
    for i in range(spreads):
        out.append(
            info(
                f"{prefix}sp{i:02d}",
                game_id=game_id,
                sports_market_type="spreads",
                liquidity=str(1000 + i),
            )
        )
    for i in range(totals):
        out.append(
            info(
                f"{prefix}to{i:02d}",
                game_id=game_id,
                sports_market_type="totals",
                liquidity=str(5000 + i),
            )
        )
    return out


def test_criterion_1_nfl_game_moneyline_plus_top_4_lines() -> None:
    infos = game("g1", spreads=30, totals=25)
    u = build(infos)
    sel = select_markets(u, CFG, sticky=NONE)
    # highest liquidity among lines: totals 5024..5021
    assert sel == {"ml00", "to24", "to23", "to22", "to21"}
    assert len(tokens_for(sel, u, CFG)) == 10


def test_criterion_2_top_n_zero_and_large() -> None:
    u = build(game("g1", spreads=30, totals=25))
    zero = CFG.model_copy(update={"scope": ScopeConfig(top_n_per_game=0)})
    assert select_markets(u, zero, sticky=NONE) == {"ml00"}
    big = CFG.model_copy(update={"scope": ScopeConfig(top_n_per_game=100)})
    assert len(select_markets(u, big, sticky=NONE)) == 56


def test_criterion_3_soccer_three_moneylines_plus_four_lines() -> None:
    u = build(game("g2", moneylines=3, spreads=4, totals=4))
    sel = select_markets(u, CFG, sticky=NONE)
    assert len(sel) == 7
    assert {"ml00", "ml01", "ml02"} <= sel
    assert len(tokens_for(sel, u, CFG)) == 14


def test_criterion_4_min_liquidity_floor() -> None:
    infos = game("g1")
    for n, liq in enumerate(["5000", "1000", "999", "10", "0"]):
        infos.append(info(f"sp{n}", game_id="g1", sports_market_type="spreads", liquidity=liq))
    cfg = CFG.model_copy(update={"scope": ScopeConfig(min_liquidity=Decimal("1000"))})
    u = build(infos)
    assert select_markets(u, cfg, sticky=NONE) == {"ml00", "sp0", "sp1"}


def test_criterion_5_ties_by_market_id_and_none_last() -> None:
    infos = [info("ml", game_id="g", sports_market_type="moneyline", liquidity="1")]
    # five tied lines, inserted in non-sorted order, plus one None-liquidity line
    for mid in ("e", "b", "d", "a", "c"):
        infos.append(info(f"t-{mid}", game_id="g", sports_market_type="totals", liquidity="50"))
    infos.append(info("t-none", game_id="g", sports_market_type="totals", liquidity=None))
    u = build(infos)
    sel = select_markets(u, CFG, sticky=NONE)
    assert sel == {"ml", "t-a", "t-b", "t-c", "t-d"}


def test_criterion_5_none_liquidity_ranks_below_zero_and_fills_if_room() -> None:
    infos = [
        info("ml", game_id="g", sports_market_type="moneyline"),
        info("s-none", game_id="g", sports_market_type="spreads", liquidity=None),
        info("s-zero", game_id="g", sports_market_type="spreads", liquidity="0"),
    ]
    one = CFG.model_copy(update={"scope": ScopeConfig(top_n_per_game=1)})
    u = build(infos)
    assert select_markets(u, one, sticky=NONE) == {"ml", "s-zero"}
    assert select_markets(u, CFG, sticky=NONE) == {"ml", "s-zero", "s-none"}


def test_criterion_6_sticky_spread_survives_higher_liquidity_newcomer() -> None:
    infos = game("g1", spreads=4)  # sp00..sp03, all fit in top 4
    u1 = build(infos)
    sel1 = select_markets(u1, CFG, sticky=NONE)
    assert sel1 == {"ml00", "sp00", "sp01", "sp02", "sp03"}
    # T2: a much higher-liquidity spread becomes eligible
    u2 = build(
        [*infos, info("sp-new", game_id="g1", sports_market_type="spreads", liquidity="99999")]
    )
    without_sticky = select_markets(u2, CFG, sticky=NONE)
    assert "sp00" not in without_sticky
    sel2 = select_markets(u2, CFG, sticky=sel1)
    assert len(sel2) == 6
    assert sel2 == sel1 | {"sp-new"}
    # once the sticky spread stops being eligible it drops out
    u3, _ = apply(
        u2, lifecycle("sp00", from_state="watching", to_state="watching", accepting_orders=False)
    )
    sel3 = select_markets(u3, CFG, sticky=sel2)
    assert "sp00" not in sel3
    assert {"ml00", "sp01", "sp02", "sp03", "sp-new"} <= sel3


def test_criterion_7_market_type_outside_scope_never_selected() -> None:
    infos = [
        *game("g1"),
        info("fh", game_id="g1", sports_market_type="first_half_spreads", liquidity="999999"),
        info("untyped", game_id="g1", sports_market_type=None, liquidity="999999"),
    ]
    u = build(infos)
    assert select_markets(u, CFG, sticky=NONE) == {"ml00"}
    assert select_markets(u, CFG, sticky=frozenset({"fh", "untyped"})) == {"ml00"}


def test_criterion_8_non_eligible_never_selected_even_when_sticky() -> None:
    infos = game("g1", spreads=2)
    discovered_only = build(infos, state="discovered")
    everyone = frozenset(i.market_id for i in infos)
    assert select_markets(discovered_only, CFG, sticky=everyone) == NONE
    u = build(infos)
    u, _ = apply(
        u,
        lifecycle(
            "sp01",
            from_state="watching",
            to_state="resolved",
            resolution_kind=ResolutionKind.FIFTY_FIFTY,
        ),
    )
    sel = select_markets(u, CFG, sticky=everyone)
    assert sel == {"ml00", "sp00"}


def test_criterion_9_game_id_none_groups_are_singletons() -> None:
    infos = [
        info("ml", game_id=None, sports_market_type="moneyline", liquidity="1"),
        info("sp-a", game_id=None, sports_market_type="spreads", liquidity="1"),
        info("sp-b", game_id=None, sports_market_type="spreads", liquidity="2"),
        info("to-a", game_id=None, sports_market_type="totals", liquidity="3"),
    ]
    u = build(infos)
    # each is its own group, so each lone line is the top 1 of its own group
    assert select_markets(u, CFG, sticky=NONE) == {"ml", "sp-a", "sp-b", "to-a"}
    zero = CFG.model_copy(update={"scope": ScopeConfig(top_n_per_game=0)})
    assert select_markets(u, zero, sticky=NONE) == {"ml"}


def test_criterion_10_tokens_both_by_default_first_when_configured() -> None:
    u = build(game("g1", spreads=1))
    sel = frozenset({"ml00", "sp00"})
    both = tokens_for(sel, u, CFG)
    assert both == {
        TokenRef(token_id="ml00-tokA", condition_id="0xc-ml00", market_id="ml00", game_id="g1"),
        TokenRef(token_id="ml00-tokB", condition_id="0xc-ml00", market_id="ml00", game_id="g1"),
        TokenRef(token_id="sp00-tokA", condition_id="0xc-sp00", market_id="sp00", game_id="g1"),
        TokenRef(token_id="sp00-tokB", condition_id="0xc-sp00", market_id="sp00", game_id="g1"),
    }
    first = CFG.model_copy(update={"tokens_per_market": "first"})
    assert tokens_for(sel, u, first) == {
        TokenRef(token_id="ml00-tokA", condition_id="0xc-ml00", market_id="ml00", game_id="g1"),
        TokenRef(token_id="sp00-tokA", condition_id="0xc-sp00", market_id="sp00", game_id="g1"),
    }


def test_criterion_10_token_ref_game_id_may_be_none() -> None:
    u = build([info("solo", game_id=None, sports_market_type="moneyline")])
    (ref,) = tokens_for(
        frozenset({"solo"}), u, CFG.model_copy(update={"tokens_per_market": "first"})
    )
    assert ref.game_id is None
    assert ref.market_id == "solo"


def test_criterion_11_deterministic_regardless_of_universe_order() -> None:
    infos = [
        *game("g1", spreads=8, totals=8),
        *game("g2", moneylines=2, spreads=6, prefix="x-"),
        info("same-a", game_id="g3", sports_market_type="spreads", liquidity="5"),
        info("same-b", game_id="g3", sports_market_type="spreads", liquidity="5"),
    ]
    reference = select_markets(build(infos), CFG, sticky=NONE)
    rng = random.Random(7)
    for _ in range(10):
        shuffled = infos[:]
        rng.shuffle(shuffled)
        u = build(shuffled)
        assert select_markets(u, CFG, sticky=NONE) == reference
        assert tokens_for(reference, u, CFG) == tokens_for(reference, build(infos), CFG)
    assert select_markets(build(infos), CFG, sticky=NONE) == reference


def test_review_sticky_below_min_liquidity_stays_selected() -> None:
    infos = game("g1")
    infos.append(info("sp-low", game_id="g1", sports_market_type="spreads", liquidity="5"))
    infos.append(info("sp-high", game_id="g1", sports_market_type="spreads", liquidity="5000"))
    # moneyline is below the floor too: the floor never applies to moneylines
    cfg = CFG.model_copy(update={"scope": ScopeConfig(min_liquidity=Decimal("1000"))})
    u = build(infos)
    fresh = select_markets(u, cfg, sticky=NONE)
    assert fresh == {"ml00", "sp-high"}
    sel = select_markets(u, cfg, sticky=frozenset({"sp-low"}))
    assert sel == {"ml00", "sp-high", "sp-low"}


def test_review_none_game_market_id_equal_to_other_game_id_not_grouped() -> None:
    infos = game("g1", spreads=4)  # sp00..sp03, liquidity 1000..1003
    infos.append(info("g1", game_id=None, sports_market_type="spreads", liquidity="1"))
    u = build(infos)
    sel = select_markets(u, CFG, sticky=NONE)
    # "g1" (no game) is its own group, so it is its game's top 1 and is not crowded out
    assert sel == {"ml00", "sp00", "sp01", "sp02", "sp03", "g1"}
