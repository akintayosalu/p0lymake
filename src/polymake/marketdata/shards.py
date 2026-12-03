"""Shard planner: which tokens go on which connection (pure).

Plan: docs/plans/phase1-marketdata.md step S9 (MD4). Fixed caps per connection
(``max_tokens_per_connection``), per process (``max_connections``), filled game by game.
A game's tokens stay together where possible, and a placed token never moves.

Planning sequence:

1. Removals first. Room they free can be reused by adds in the same plan.
2. A game already on a shard stays on it: the first (lowest-id) shard holding any of its
   tokens takes all of its new tokens, if it has room for all of them.
3. Otherwise a game that fits whole goes to the shard with the most room (lowest id on a
   tie); if none has room and fewer than ``max_connections`` shards are open, a new shard
   (lowest unused id) takes it.
4. Otherwise the game is split. New shards open first (lowest unused id, each filled to
   the cap) while under ``max_connections``. Only then does the rest spill into free room
   on existing shards: those already holding the game first (lowest id first), then the
   others in ascending id order.
5. Whatever cannot be placed is ``unassigned``.

A shard left with no tokens (including one that was already empty) is closed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Protocol

from polymake.marketdata.config import MarketDataConfig

__all__ = ["ShardPlan", "ShardToken", "plan_shards"]


class ShardToken(Protocol):
    """What the planner needs to know about a token. S8's ``TokenRef`` satisfies it."""

    @property
    def token_id(self) -> str: ...
    @property
    def condition_id(self) -> str: ...
    @property
    def game_id(self) -> str | None: ...


def _freeze(m: Mapping[int, tuple[str, ...]]) -> Mapping[int, tuple[str, ...]]:
    return MappingProxyType({k: m[k] for k in sorted(m)})


@dataclass(frozen=True, eq=True)
class ShardPlan:
    """Changes to apply to the current shard layout. Empty entries are omitted.

    Compared by value; not hashable (the mapping fields are read-only views).
    """

    add: Mapping[int, tuple[str, ...]] = field(default_factory=dict[int, tuple[str, ...]])
    """Tokens to subscribe per shard, in (game key, condition_id, token_id) order."""
    remove: Mapping[int, tuple[str, ...]] = field(default_factory=dict[int, tuple[str, ...]])
    """Tokens to unsubscribe per shard, sorted by token id."""
    new_shards: tuple[int, ...] = ()
    """Shards to open, ascending."""
    close: tuple[int, ...] = ()
    """Shards left with no tokens, ascending."""
    unassigned: tuple[str, ...] = ()
    """Desired tokens that could not be placed, in (game key, condition_id, token_id) order."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "add", _freeze(self.add))
        object.__setattr__(self, "remove", _freeze(self.remove))


def _game_key(t: ShardToken) -> str:
    return t.game_id if t.game_id is not None else t.condition_id


def _sort_key(t: ShardToken) -> tuple[str, str, str]:
    return (_game_key(t), t.condition_id, t.token_id)


class _Layout:
    """Mutable working state of one planning run."""

    def __init__(self, current: Mapping[int, frozenset[str]], cfg: MarketDataConfig) -> None:
        self.cap = cfg.max_tokens_per_connection
        self.max_conns = cfg.max_connections
        self.size: dict[int, int] = {s: len(v) for s, v in current.items()}
        self.add: dict[int, list[str]] = {}
        self.new: list[int] = []

    def room(self, shard: int) -> int:
        return self.cap - self.size[shard]

    def shards(self) -> list[int]:
        return sorted(self.size)

    def can_open(self) -> bool:
        return len(self.size) < self.max_conns

    def open(self) -> int:
        sid = 0
        while sid in self.size:
            sid += 1
        self.size[sid] = 0
        self.new.append(sid)
        return sid

    def put(self, shard: int, tokens: Iterable[str]) -> None:
        toks = list(tokens)
        self.add.setdefault(shard, []).extend(toks)
        self.size[shard] += len(toks)


def _place_game(
    layout: _Layout, tokens: list[str], homes: list[int], unassigned: list[str]
) -> None:
    n = len(tokens)
    if homes and layout.room(homes[0]) >= n:
        layout.put(homes[0], tokens)
        return
    fitting = [s for s in layout.shards() if layout.room(s) >= n]
    if fitting:
        best = max(fitting, key=lambda s: (layout.room(s), -s))
        layout.put(best, tokens)
        return
    rest = tokens
    while rest and layout.can_open():
        sid = layout.open()
        layout.put(sid, rest[: layout.cap])
        rest = rest[layout.cap :]
    for s in homes + [s for s in layout.shards() if s not in homes]:
        if not rest:
            break
        take = layout.room(s)
        if take > 0:
            layout.put(s, rest[:take])
            rest = rest[take:]
    unassigned.extend(rest)


def plan_shards(
    desired: frozenset[ShardToken],
    current: Mapping[int, frozenset[str]],
    cfg: MarketDataConfig,
) -> ShardPlan:
    """Plan subscribe/unsubscribe changes so the shards carry exactly ``desired``."""
    wanted = {t.token_id for t in desired}

    remove: dict[int, tuple[str, ...]] = {}
    remaining: dict[int, frozenset[str]] = {}
    for sid, toks in current.items():
        gone = toks - wanted
        if gone:
            remove[sid] = tuple(sorted(gone))
        remaining[sid] = toks - gone

    placed_on: dict[str, int] = {}
    for sid in sorted(remaining):
        for tok in remaining[sid]:
            placed_on.setdefault(tok, sid)

    games: dict[str, list[ShardToken]] = {}
    for t in sorted(desired, key=_sort_key):
        games.setdefault(_game_key(t), []).append(t)

    layout = _Layout(remaining, cfg)
    unassigned: list[str] = []
    for key in sorted(games):
        members = games[key]
        homes = sorted({placed_on[t.token_id] for t in members if t.token_id in placed_on})
        new = [t.token_id for t in members if t.token_id not in placed_on]
        if new:
            _place_game(layout, new, homes, unassigned)

    close = tuple(s for s in layout.shards() if layout.size[s] == 0)
    return ShardPlan(
        add={s: tuple(v) for s, v in layout.add.items() if v},
        remove=remove,
        new_shards=tuple(sorted(layout.new)),
        close=close,
        unassigned=tuple(unassigned),
    )
