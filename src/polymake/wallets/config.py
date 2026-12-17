"""Wallets job configuration (plan docs/plans/phase2-wallets.md, S9, OP1, OP2, OP6, OP9).

Config picks scorer refs only; scorer parameters are pinned in code per version (OP6).
``store_leagues`` picks the leagues fetch stores (OP9, re-revised 2026-12-17); each scorer
still pins its own leagues. No environment variables are read here.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from polymake.contracts.plugins import PluginRef
from polymake.events.leagues import DEFAULT_LEAGUE_CODES
from polymake.wallets.scorers import REGISTRY

__all__ = ["SeedPeriod", "WalletsConfig"]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

SeedPeriod = Literal["all", "month", "week", "day"]
"""Leaderboard time period used for seeding (OP2)."""
_LEAGUE = re.compile(r"[a-z0-9]+")


class WalletsConfig(BaseModel):
    model_config = _FROZEN

    store_path: Path
    """The wallets store, its own file (OP1: ``<data_dir>/wallets.sqlite``). ``~`` is
    expanded and a relative path is made absolute against the current directory."""
    recording_store_path: Path | None = None
    """The live recording store; read by S11d only."""
    seed_periods: tuple[SeedPeriod, ...] = Field(default=("all", "month"), min_length=1)
    """OP2; non-empty and unique."""
    seed_top_n: int = Field(default=500, ge=1, le=2000)
    """Leaderboard wallets per period (OP2)."""
    scorers: tuple[PluginRef, ...] = Field(
        default=(PluginRef(kind="wallet_scorer", definition_id="sports_pnl", version="1"),),
        min_length=1,
    )
    """One ``SmartWalletSet`` per ref, in this order. Each must be a registered scorer."""
    store_leagues: tuple[str, ...] = DEFAULT_LEAGUE_CODES
    """``league_of`` prefixes whose rows fetch stores (OP9); the default is the shared list
    discovery uses. ``("*",)`` keeps every row, untagged ones included. Widening needs one
    ``fetch --full`` to backfill."""

    @field_validator("store_path", "recording_store_path")
    @classmethod
    def _absolute_path(cls, v: Path | None) -> Path | None:
        return None if v is None else v.expanduser().absolute()

    @field_validator("seed_periods")
    @classmethod
    def _unique_periods(cls, v: tuple[SeedPeriod, ...]) -> tuple[SeedPeriod, ...]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate seed period")
        return v

    @field_validator("store_leagues")
    @classmethod
    def _valid_leagues(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if not v:
            raise ValueError("store_leagues must not be empty")
        if len(set(v)) != len(v):
            raise ValueError("duplicate league in store_leagues")
        if "*" in v:
            if len(v) != 1:
                raise ValueError('"*" must be the only entry in store_leagues')
            return v
        for league in v:
            if not _LEAGUE.fullmatch(league):
                raise ValueError(f"league {league!r} must be a lower-case slug prefix")
        return v

    @field_validator("scorers")
    @classmethod
    def _registered_and_unique(cls, v: tuple[PluginRef, ...]) -> tuple[PluginRef, ...]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate scorer ref")
        for ref in v:
            # Look up the shared registry at validation time, so later registrations count.
            if ref.kind != "wallet_scorer" or (ref.definition_id, ref.version) not in REGISTRY:
                raise ValueError(
                    f"unknown wallet scorer {ref.kind}:{ref.definition_id}@{ref.version}"
                )
        return v
