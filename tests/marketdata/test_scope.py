"""M2: subscription scope (plan phase1-book-storage.md step M2; BS14, BS15, OQ1, OQ1b, OQ1c).

Moneylines only (the config's ``market_types``), both outcome tokens, and a per-token
``records_book`` flag. Ranking, top-N, liquidity floors and sticky selection are gone (RA3, RA4).
"""

from __future__ import annotations

import inspect
import random
import re
from pathlib import Path
from typing import Any, Literal

import pytest

from polymake.events import EventBase, MarketInfo, ResolutionKind
from polymake.marketdata import scope as scope_module
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.scope import TokenRef, select_markets, tokens_for
from polymake.marketdata.universe import Universe, apply, rehydrate_universe
from tests.marketdata._universe_helpers import discovered, info, lifecycle

CFG = MarketDataConfig()
BothBooks = Literal["never", "neg_risk", "always"]
SCOPE_SRC = Path(scope_module.__file__)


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
    out: list[MarketInfo] = []
    for kind, count, liq in (
        ("moneyline", moneylines, 900),
        ("spreads", spreads, 1000),
        ("totals", totals, 5000),
    ):
        short = {"moneyline": "ml", "spreads": "sp", "totals": "to"}[kind]
        out.extend(
            info(
                f"{prefix}{short}{i:02d}",
                game_id=game_id,
                sports_market_type=kind,
                liquidity=str(liq + i),
            )
            for i in range(count)
        )
    return out


def cfg_with(**kw: Any) -> MarketDataConfig:
    return MarketDataConfig.model_validate(kw)


def flags(refs: frozenset[TokenRef], market_id: str) -> tuple[bool, bool]:
    """(records_book of outcomes[0], of outcomes[1]) for one market."""
    by_token = {r.token_id: r.records_book for r in refs if r.market_id == market_id}
    assert set(by_token) == {f"{market_id}-tokA", f"{market_id}-tokB"}
    return by_token[f"{market_id}-tokA"], by_token[f"{market_id}-tokB"]


# --- 1: moneylines only --------------------------------------------------------------------


def test_criterion_1_game_with_one_moneyline_30_spreads_25_totals_selects_moneyline_only() -> None:
    u = build(game("g1", spreads=30, totals=25))
    assert select_markets(u, CFG) == {"ml00"}
    assert len(tokens_for(select_markets(u, CFG), u, CFG)) == 2


def test_criterion_1_soccer_three_moneylines_all_selected_lines_ignored() -> None:
    u = build(game("g2", moneylines=3, spreads=4, totals=4))
    sel = select_markets(u, CFG)
    assert sel == {"ml00", "ml01", "ml02"}
    assert len(tokens_for(sel, u, CFG)) == 6


def test_criterion_1_market_types_config_decides_the_type() -> None:
    u = build(game("g1", spreads=2, totals=2))
    cfg = cfg_with(market_types=["spreads"])
    assert select_markets(u, cfg) == {"sp00", "sp01"}
    both = cfg_with(market_types=["moneyline", "totals"])
    assert select_markets(u, both) == {"ml00", "to00", "to01"}


def test_criterion_1_no_ranking_or_cap_every_moneyline_is_selected() -> None:
    infos = [
        info(f"ml{n:02d}", game_id=str(n % 3), sports_market_type="moneyline", liquidity=None)
        for n in range(40)
    ]
    assert len(select_markets(build(infos), CFG)) == 40


def test_criterion_1_game_id_none_moneylines_are_selected() -> None:
    u = build([info("solo", game_id=None, sports_market_type="moneyline")])
    assert select_markets(u, CFG) == {"solo"}


# --- 2: records_book table (OQ1, OQ1b, OQ1c) -------------------------------------------------

TABLE: list[tuple[BothBooks, bool | None, tuple[bool, bool]]] = [
    ("never", False, (True, False)),
    ("never", True, (True, False)),
    ("never", None, (True, False)),
    ("neg_risk", False, (True, False)),
    ("neg_risk", True, (True, True)),
    ("neg_risk", None, (True, True)),
    ("always", False, (True, True)),
    ("always", True, (True, True)),
    ("always", None, (True, True)),
]


@pytest.mark.parametrize(("mode", "neg_risk", "want"), TABLE)
def test_criterion_2_records_book_table(
    mode: BothBooks, neg_risk: bool | None, want: tuple[bool, bool]
) -> None:
    u = build([info("m", neg_risk=neg_risk)])
    cfg = cfg_with(both_books=mode)
    refs = tokens_for(select_markets(u, cfg), u, cfg)
    assert flags(refs, "m") == want


def test_criterion_2_default_both_books_is_neg_risk() -> None:
    u = build([info("f", neg_risk=False), info("t", neg_risk=True), info("n", neg_risk=None)])
    refs = tokens_for(select_markets(u, CFG), u, CFG)
    assert flags(refs, "f") == (True, False)
    assert flags(refs, "t") == (True, True)
    assert flags(refs, "n") == (True, True)


def test_criterion_2_outcomes_zero_is_the_book_token_not_the_lexicographic_first() -> None:
    # Token ids sort the other way round to outcome order; outcomes[0] is "zzz".
    u = build([info("m", tokens=("zzz", "aaa"), neg_risk=False)])
    refs = tokens_for(select_markets(u, CFG), u, CFG)
    assert {r.token_id: r.records_book for r in refs} == {"zzz": True, "aaa": False}


def test_criterion_2_every_outcome_token_is_returned_with_market_fields() -> None:
    u = build([info("m", game_id="g1", neg_risk=False)])
    assert tokens_for(frozenset({"m"}), u, CFG) == {
        TokenRef(
            token_id="m-tokA",
            condition_id="0xc-m",
            market_id="m",
            game_id="g1",
            records_book=True,
        ),
        TokenRef(
            token_id="m-tokB",
            condition_id="0xc-m",
            market_id="m",
            game_id="g1",
            records_book=False,
        ),
    }


def test_criterion_2_token_ref_game_id_may_be_none() -> None:
    u = build([info("solo", game_id=None)])
    refs = tokens_for(frozenset({"solo"}), u, CFG)
    assert {r.game_id for r in refs} == {None}
    assert {r.market_id for r in refs} == {"solo"}


def test_criterion_2_unknown_market_id_is_skipped() -> None:
    u = build([info("m")])
    assert tokens_for(frozenset({"ghost"}), u, CFG) == frozenset()


def test_criterion_2_records_book_is_required() -> None:
    kw: dict[str, Any] = {"token_id": "t", "condition_id": "c", "market_id": "m", "game_id": None}
    with pytest.raises(TypeError):
        TokenRef(**kw)
    on = TokenRef(**kw, records_book=True)
    off = TokenRef(**kw, records_book=False)
    assert on != off
    assert len({on, off}) == 2  # hashable (frozenset members)


@pytest.mark.parametrize(
    ("mode", "want"),
    [
        ("never", (True, False, False)),
        ("neg_risk", (True, True, True)),
        ("always", (True, True, True)),
    ],
)
def test_criterion_2_three_outcome_market_flags_outcomes_after_the_first(
    mode: BothBooks, want: tuple[bool, bool, bool]
) -> None:
    u = build([info("m", neg_risk=True, extra_tokens=("m-tokC",))])
    cfg = cfg_with(both_books=mode)
    refs = tokens_for(select_markets(u, cfg), u, cfg)
    by_token = {r.token_id: r.records_book for r in refs}
    assert by_token == dict(zip(("m-tokA", "m-tokB", "m-tokC"), want, strict=True))


def test_criterion_2_three_outcome_market_with_neg_risk_false() -> None:
    u = build([info("m", neg_risk=False, extra_tokens=("m-tokC",))])
    refs = tokens_for(select_markets(u, CFG), u, CFG)
    assert {r.token_id: r.records_book for r in refs} == {
        "m-tokA": True,
        "m-tokB": False,
        "m-tokC": False,
    }


# --- 3: eligibility and determinism --------------------------------------------------------


def test_criterion_3_non_eligible_markets_are_never_selected() -> None:
    infos = [info("a"), info("b"), info("c")]
    assert select_markets(build(infos, state="discovered"), CFG) == frozenset()
    u = build(infos)
    u, _ = apply(
        u,
        lifecycle(
            "b",
            from_state="watching",
            to_state="resolved",
            resolution_kind=ResolutionKind.FIFTY_FIFTY,
        ),
    )
    u, _ = apply(
        u, lifecycle("c", from_state="watching", to_state="watching", accepting_orders=False)
    )
    assert select_markets(u, CFG) == {"a"}


def test_criterion_3_untyped_and_other_typed_markets_are_never_selected() -> None:
    infos = [
        info("ml"),
        info("fh", sports_market_type="first_half_spreads"),
        info("untyped", sports_market_type=None),
    ]
    assert select_markets(build(infos), CFG) == {"ml"}


def test_criterion_3_deterministic_regardless_of_universe_order() -> None:
    infos = [
        *game("g1", spreads=8, totals=8),
        *game("g2", moneylines=2, spreads=6, prefix="x-"),
        info("n1", game_id="g3", neg_risk=True),
        info("n2", game_id="g3", neg_risk=False),
    ]
    reference = select_markets(build(infos), CFG)
    ref_tokens = tokens_for(reference, build(infos), CFG)
    rng = random.Random(7)
    for _ in range(10):
        shuffled = infos[:]
        rng.shuffle(shuffled)
        u = build(shuffled)
        assert select_markets(u, CFG) == reference
        assert tokens_for(reference, u, CFG) == ref_tokens
    assert reference == {"ml00", "x-ml00", "x-ml01", "n1", "n2"}


# --- 4: deletions in scope.py --------------------------------------------------------------


def test_criterion_4_select_markets_has_no_sticky_parameter() -> None:
    params = inspect.signature(select_markets).parameters
    assert "sticky" not in params
    assert list(params) == ["universe", "cfg"]
    with pytest.raises(TypeError):
        select_markets(build([info("m")]), CFG, sticky=frozenset())  # pyright: ignore[reportCallIssue]


def test_criterion_4_removed_helpers_are_gone() -> None:
    for name in ("_top_" + "lines", "_ran" + "k_key", "Scope" + "Config"):
        assert not hasattr(scope_module, name)


def test_criterion_4_source_has_no_ranking_vocabulary() -> None:
    src = SCOPE_SRC.read_text()
    for word in ("liquidity", "top_n", "sticky", "tokens_p" + "er_market"):
        assert not re.search(word, src, re.IGNORECASE), word
