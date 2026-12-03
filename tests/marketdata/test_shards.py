"""S9: shard planner (plan: docs/plans/phase1-marketdata.md, S9 criteria 1-7, MD4).

Synthetic tokens only. ``Ref`` satisfies the ``ShardToken`` Protocol of ``shards.py``
(read-only ``token_id``, ``condition_id``, ``game_id``), so S9 does not depend on S8.
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import pytest

from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.shards import ShardPlan, plan_shards


@dataclass(frozen=True)
class Ref:
    token_id: str
    condition_id: str
    market_id: str
    game_id: str | None


def cfg(cap: int = 250, conns: int = 20, frame: int | None = None) -> MarketDataConfig:
    return MarketDataConfig(
        max_tokens_per_connection=cap,
        max_connections=conns,
        max_tokens_per_frame=frame if frame is not None else min(100, cap),
    )


def game(n: int, size: int = 4) -> list[Ref]:
    """``size`` tokens of game n, over ``size // 2`` markets (condition ids c{n}m{k})."""
    out: list[Ref] = []
    for i in range(size):
        k = i // 2
        out.append(Ref(f"g{n:03d}t{i:02d}", f"c{n:03d}m{k}", f"m{n:03d}{k}", f"g{n:03d}"))
    return out


def ids(refs: Iterable[Ref]) -> tuple[str, ...]:
    return tuple(r.token_id for r in refs)


def plan(
    desired: Iterable[Ref],
    current: Mapping[int, frozenset[str]] | None = None,
    config: MarketDataConfig | None = None,
) -> ShardPlan:
    return plan_shards(frozenset(desired), current or {}, config or cfg())


def final_state(current: Mapping[int, frozenset[str]], p: ShardPlan) -> dict[int, frozenset[str]]:
    state = {k: set(v) for k, v in current.items()}
    for s, toks in p.remove.items():
        state[s] -= set(toks)
    for s, toks in p.add.items():
        state.setdefault(s, set()).update(toks)
    return {k: frozenset(v) for k, v in state.items() if k not in p.close}


def test_criterion_1_three_games_pack_two_then_one() -> None:
    g1, g2, g3 = game(1), game(2), game(3)
    p = plan(g1 + g2 + g3, config=cfg(cap=8))
    assert p.add[0] == ids(g1 + g2)
    assert p.add[1] == ids(g3)
    assert p.new_shards == (0, 1)
    assert p.remove == {} or all(not v for v in p.remove.values())
    assert p.close == ()
    assert p.unassigned == ()


def test_criterion_2_new_tokens_of_placed_game_go_to_its_shard_and_nothing_moves() -> None:
    g1, g2, g3 = game(1), game(2), game(3, size=6)
    current = {0: frozenset(ids(g1 + g2)), 1: frozenset(ids(g3[:4]))}
    p = plan(g1 + g2 + g3, current, cfg(cap=8))
    assert p.add == {1: ids(g3[4:])}
    assert not any(p.remove.values())
    assert p.new_shards == ()
    assert p.close == ()
    assert p.unassigned == ()


def test_criterion_3_removing_a_whole_game_closes_its_emptied_shard() -> None:
    g1, g2, g3 = game(1), game(2), game(3)
    current = {0: frozenset(ids(g1 + g2)), 1: frozenset(ids(g3))}
    p = plan(g1 + g2, current, cfg(cap=8))
    assert sorted(p.remove[1]) == sorted(ids(g3))
    assert p.close == (1,)
    assert not any(p.add.values())
    assert not any(p.remove.get(0, ()))


def test_criterion_3b_partial_removal_does_not_close_the_shard() -> None:
    g1, g2 = game(1), game(2)
    current = {0: frozenset(ids(g1 + g2))}
    p = plan(g1 + g2[:2], current, cfg(cap=8))
    assert sorted(p.remove[0]) == sorted(ids(g2[2:]))
    assert p.close == ()


def test_criterion_4_max_connections_one_leaves_last_game_unassigned_in_order() -> None:
    g1, g2, g3 = game(1), game(2), game(3)
    p = plan(g1 + g2 + g3, config=cfg(cap=8, conns=1))
    assert p.add == {0: ids(g1 + g2)}
    assert p.unassigned == ids(g3)
    assert p.new_shards == (0,)


def test_criterion_5_oversized_game_is_split_eight_plus_two() -> None:
    g = game(1, size=10)
    p = plan(g, config=cfg(cap=8))
    assert p.add == {0: ids(g[:8]), 1: ids(g[8:])}
    assert p.new_shards == (0, 1)
    assert p.unassigned == ()


def test_criterion_5b_oversized_game_with_one_connection_leaves_tail_unassigned() -> None:
    g = game(1, size=10)
    p = plan(g, config=cfg(cap=8, conns=1))
    assert p.add == {0: ids(g[:8])}
    assert p.unassigned == ids(g[8:])


def test_criterion_5c_game_that_does_not_fit_whole_uses_new_shard_before_splitting() -> None:
    g1, g2 = game(1, size=6), game(2, size=4)
    # shard 0 has 2 free after g1; g2 (4) fits whole on a new shard, so it must not be split.
    p = plan(g1 + g2, config=cfg(cap=8))
    assert p.add[0] == ids(g1)
    assert p.add[1] == ids(g2)


def test_criterion_5d_full_game_is_split_across_shards_with_room_when_no_new_shard() -> None:
    g1, g2 = game(1, size=6), game(2, size=4)
    # max_connections=1: g2 cannot fit whole (2 free) and no new shard: 2 placed, 2 unassigned.
    p = plan(g1 + g2, config=cfg(cap=8, conns=1))
    assert p.add == {0: ids(g1 + g2[:2])}
    assert p.unassigned == ids(g2[2:])


def test_criterion_5e_whole_game_goes_to_shard_with_most_room() -> None:
    a, b, c = game(1, size=6), game(2, size=2), game(3, size=2)
    current = {0: frozenset(ids(a)), 1: frozenset(ids(b))}  # room: shard0=2, shard1=6
    p = plan(a + b + c, current, cfg(cap=8))
    assert p.add == {1: ids(c)}


def test_criterion_5f_game_prefers_the_shard_already_holding_its_tokens() -> None:
    a, b = game(1, size=4), game(2, size=4)
    current = {0: frozenset(ids(a[:2])), 1: frozenset(ids(b))}  # shard0 has more room (6 v 4)
    # Shard 0 holds part of a and has room for the rest (6 free), so a's new tokens stay on 0.
    p = plan(a + b, current, cfg(cap=8))
    assert p.add == {0: ids(a[2:])}
    current2 = {0: frozenset(ids(a[:2])), 1: frozenset(ids(b[:2]))}
    p2 = plan(a + b, current2, cfg(cap=8))
    assert p2.add == {0: ids(a[2:]), 1: ids(b[2:])}


def test_new_shard_gets_the_lowest_unused_id() -> None:
    g1, g2 = game(1, size=8), game(2, size=4)
    current = {0: frozenset(ids(g1)), 2: frozenset(ids(game(9, size=8)))}
    desired = g1 + game(9, size=8) + g2
    p = plan(desired, current, cfg(cap=8))
    assert p.new_shards == (1,)
    assert p.add == {1: ids(g2)}


def test_game_key_falls_back_to_condition_id_when_game_id_is_none() -> None:
    # Two games with no game_id, each one condition (2 tokens), plus a game with a game_id.
    a = [Ref("a1", "ca", "ma", None), Ref("a2", "ca", "ma", None)]
    b = [Ref("b1", "cb", "mb", None), Ref("b2", "cb", "mb", None)]
    c = game(1, size=4)
    p = plan(a + b + c, config=cfg(cap=4))
    placed = {s: set(t) for s, t in p.add.items()}
    for grp in (set(ids(a)), set(ids(b)), set(ids(c))):
        assert any(grp <= toks for toks in placed.values())


def test_tokens_within_a_game_are_ordered_by_condition_then_token() -> None:
    refs = [
        Ref("t9", "cA", "m1", "G"),
        Ref("t1", "cB", "m2", "G"),
        Ref("t5", "cA", "m1", "G"),
        Ref("t2", "cB", "m2", "G"),
    ]
    p = plan(refs, config=cfg(cap=8))
    assert p.add[0] == ("t5", "t9", "t1", "t2")


def test_games_are_ordered_by_game_key() -> None:
    p = plan(game(3, 2) + game(1, 2) + game(2, 2), config=cfg(cap=8))
    assert p.add[0] == ids(game(1, 2) + game(2, 2) + game(3, 2))


def test_already_placed_desired_tokens_are_not_re_added() -> None:
    g1 = game(1)
    p = plan(g1, {0: frozenset(ids(g1))}, cfg(cap=8))
    assert not any(p.add.values())
    assert not any(p.remove.values())
    assert p.new_shards == ()
    assert p.close == ()
    assert p.unassigned == ()


def test_empty_desired_and_empty_current_gives_an_empty_plan() -> None:
    p = plan([])
    assert not any(p.add.values())
    assert not any(p.remove.values())
    assert p.new_shards == () and p.close == () and p.unassigned == ()


def test_removed_tokens_from_unknown_wanted_set_close_every_emptied_shard() -> None:
    g1, g2 = game(1), game(2)
    current = {0: frozenset(ids(g1)), 3: frozenset(ids(g2))}
    p = plan([], current, cfg(cap=8))
    assert p.close == (0, 3)
    assert sorted(p.remove[0]) == sorted(ids(g1))
    assert sorted(p.remove[3]) == sorted(ids(g2))


def test_criterion_6_determinism_independent_of_insertion_order() -> None:
    refs = game(1) + game(2) + game(3, size=6) + game(4, size=10)
    current = {0: frozenset(ids(game(1))), 1: frozenset(ids(game(2)[:2]))}
    base = plan(refs, current, cfg(cap=8))
    rng = random.Random(7)
    for _ in range(5):
        shuffled = refs[:]
        rng.shuffle(shuffled)
        cur_items = list(current.items())
        rng.shuffle(cur_items)
        assert plan(shuffled, dict(cur_items), cfg(cap=8)) == base


def test_criterion_7_defaults_pack_600_tokens_into_three_shards() -> None:
    refs = [r for n in range(60) for r in game(n, size=10)]
    p = plan(refs)
    assert p.new_shards == (0, 1, 2)
    assert [len(p.add[s]) for s in (0, 1, 2)] == [250, 250, 100]
    assert p.unassigned == ()
    where: dict[str, int] = {}
    for s, toks in p.add.items():
        for t in toks:
            where[t] = s
    assert len(where) == 600
    for n in range(60):
        assert len({where[t] for t in ids(game(n, size=10))}) == 1


@pytest.mark.parametrize(
    ("sizes", "cap", "conns"),
    [([4, 4, 4], 8, 1), ([10], 8, 3), ([3, 5, 7, 2, 9], 6, 2), ([1] * 13, 4, 3)],
)
def test_caps_and_accounting_hold_for_assorted_demand(
    sizes: list[int], cap: int, conns: int
) -> None:
    refs = [r for n, size in enumerate(sizes) for r in game(n, size=size + size % 2)]
    p = plan(refs, config=cfg(cap=cap, conns=conns))
    state = final_state({}, p)
    assert len(state) <= conns
    assert all(len(v) <= cap for v in state.values())
    placed = [t for toks in p.add.values() for t in toks]
    assert len(placed) == len(set(placed))
    assert sorted(placed + list(p.unassigned)) == sorted(ids(refs))


def test_tokens_never_move_across_a_sequence_of_plans() -> None:
    state: dict[int, frozenset[str]] = {}
    where: dict[str, int] = {}
    want: list[Ref] = []
    config = cfg(cap=8, conns=4)
    for n in range(1, 7):
        want = want + game(n, size=4)
        if n == 4:
            want = [r for r in want if not r.token_id.startswith("g002")]
        p = plan(want, state, config)
        state = final_state(state, p)
        for s, toks in state.items():
            for t in toks:
                assert where.setdefault(t, s) == s
    assert all(len(v) <= 8 for v in state.values())


def test_plan_fields_are_exposed() -> None:
    p: Any = plan(game(1), config=cfg(cap=8))
    for name in ("add", "remove", "new_shards", "close", "unassigned"):
        assert hasattr(p, name)


def test_room_freed_by_removals_is_reused_by_adds_in_the_same_plan() -> None:
    g = game(1, size=8)
    current = {0: frozenset(ids(g))}  # full shard
    new = [Ref("g001t98", "c001m9", "m0019", "g001"), Ref("g001t99", "c001m9", "m0019", "g001")]
    p = plan(g[:6] + new, current, cfg(cap=8))
    assert sorted(p.remove[0]) == sorted(ids(g[6:]))
    assert p.add == {0: ids(new)}
    assert p.new_shards == ()
    assert p.close == ()
    assert p.unassigned == ()


def test_already_empty_current_shard_is_closed() -> None:
    g1 = game(1)
    p = plan(g1, {0: frozenset(ids(g1)), 1: frozenset()}, cfg(cap=8))
    assert p.close == (1,)
    assert not any(p.remove.values())
    assert not any(p.add.values())


def _filler(n: int, count: int) -> list[Ref]:
    return game(n, size=8)[:count]


def test_oversized_game_prefers_new_shards_over_scattering_into_free_slots() -> None:
    # Three open shards each with exactly 1 free slot; a 10-token game arrives and two new
    # shards may still be opened (conns=5): it goes 8 + 2 on new shards, not 1+1+1+...
    fillers = [_filler(n, 7) for n in (1, 2, 3)]
    current = {i: frozenset(ids(f)) for i, f in enumerate(fillers)}
    big = game(9, size=10)
    p = plan([r for f in fillers for r in f] + big, current, cfg(cap=8, conns=5))
    assert p.unassigned == ()
    assert p.new_shards == (3, 4)
    assert p.add == {3: ids(big[:8]), 4: ids(big[8:])}
    assert len(p.add) == 2
    assert not any(p.remove.values())


def test_split_game_tries_its_existing_shard_first_when_no_new_shard_can_open() -> None:
    # Shards 0 and 1 have 1 free slot each; game 9 already sits on shard 2 (1 free slot).
    # Two new tokens of game 9 arrive and no shard can be opened (conns=3).
    # One goes to shard 2 (its existing shard), the other to shard 0: 2 shards, not 3.
    f0, f1 = _filler(1, 7), _filler(2, 7)
    g9 = game(9, size=6)
    on_two = g9[:4] + _filler(3, 3)
    new = g9[4:]
    current = {0: frozenset(ids(f0)), 1: frozenset(ids(f1)), 2: frozenset(ids(on_two))}
    p = plan(f0 + f1 + on_two + new, current, cfg(cap=8, conns=3))
    assert p.unassigned == ()
    assert p.new_shards == ()
    assert p.add == {2: (new[0].token_id,), 0: (new[1].token_id,)}
    where = {t: s for s, toks in final_state(current, p).items() for t in toks}
    assert len({where[t] for t in ids(g9)}) == 2
    assert not any(p.remove.values())
