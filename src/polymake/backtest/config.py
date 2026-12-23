"""Backtest job configuration: stores, window, delays, followings, strategy and risk.

Refs are plain ``definition_id`` / ``version`` pairs; that each names a registered rule,
scorer or strategy is checked by the composition root, which may import the registries
(hard rule 4). The ``[risk]`` table mirrors the risk gate's limits without importing
``risk/``; the composition root turns it into the gate's config. Decimals are TOML strings
or integers, never floats. No environment variables are read and there are no credential
fields.

Plans: docs/plans/phase3-signals.md step B3, docs/plans/phase4-paper.md step B1.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from polymake.events.primitives import UtcDatetime

__all__ = ["BacktestConfig", "BacktestRisk", "FollowingConfig", "Ref", "check_followings"]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


def _no_float(v: object) -> object:
    if isinstance(v, float):
        raise ValueError('write decimals as strings (e.g. "0.03"), not floats')
    return v


_Dec = Annotated[Decimal, BeforeValidator(_no_float), Field(allow_inf_nan=False)]


class Ref(BaseModel):
    model_config = _FROZEN

    definition_id: str = Field(min_length=1)
    version: str = Field(min_length=1)


class FollowingConfig(BaseModel):
    """One signal rule run against one smart-wallet set (PD4)."""

    model_config = _FROZEN

    name: str = Field(min_length=1)
    rule: Ref
    set: Ref
    """The scorer whose sets are followed, re-scored at each UTC midnight (PD11)."""
    max_rank: Annotated[int, Field(ge=1, strict=True)] | None = None


def check_followings(followings: tuple[FollowingConfig, ...]) -> tuple[FollowingConfig, ...]:
    """Refuse a repeated name or a repeated (rule, set, max_rank)."""
    if len({f.name for f in followings}) != len(followings):
        raise ValueError("duplicate following name")
    if len({(f.rule, f.set, f.max_rank) for f in followings}) != len(followings):
        raise ValueError("duplicate following (same rule, set and max_rank)")
    return followings


class BacktestRisk(BaseModel):
    """Risk for every following's portfolio; an unset limit takes the gate's default."""

    model_config = _FROZEN

    bankroll: Annotated[_Dec, Field(gt=0)] = Decimal(10000)
    per_market: Annotated[_Dec, Field(ge=0)] | None = None
    per_sport: Annotated[_Dec, Field(ge=0)] | None = None
    total: Annotated[_Dec, Field(ge=0)] | None = None
    max_open: Annotated[int, Field(ge=0, strict=True)] | None = None
    daily_loss: Annotated[_Dec, Field(gt=0)] | None = None
    min_shares: Annotated[_Dec, Field(gt=0)] | None = None


class BacktestConfig(BaseModel):
    model_config = _FROZEN

    wallets_config: Path
    """The wallets job's config; the backtest reads its ``store_path``, read-only."""
    recording_store_path: Path
    start: UtcDatetime | None = None
    """Default: the recording store's first event."""
    end: UtcDatetime | None = None
    """Exclusive. Default: the recording store's last event."""
    delays: tuple[Annotated[int, Field(ge=0, strict=True)], ...] = Field(
        default=(0, 60, 170, 300), min_length=1
    )
    """Seconds between a smart trade and the moment we see it (PD7)."""
    followings: tuple[FollowingConfig, ...] = Field(min_length=1)
    strategy: Ref
    risk: BacktestRisk | None = None
    """Unset: a 10000 bankroll and limits that never bind."""
    tick_seconds: Annotated[int, Field(ge=1, strict=True)] = 60
    """Watchers' clock; a tick also falls 2 minutes before every kickoff."""
    csv: Path | None = None
    """Where to write the ledger; unset writes none."""

    @field_validator("wallets_config", "recording_store_path", "csv")
    @classmethod
    def _absolute_path(cls, v: Path | None) -> Path | None:
        return None if v is None else v.expanduser().absolute()

    _followings = field_validator("followings")(check_followings)

    @field_validator("delays")
    @classmethod
    def _unique_delays(cls, v: tuple[int, ...]) -> tuple[int, ...]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate delay")
        return v

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.start is not None and self.end is not None and self.start >= self.end:
            raise ValueError("start must be before end")
        return self
