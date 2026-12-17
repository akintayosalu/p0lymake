"""Discovery configuration.

Plan: docs/plans/phase1-discovery.md step S3 (decisions OD1 to OD5, OD7, OD9, OD10, OD18).
No environment variables are read here.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polymake.events.leagues import DEFAULT_LEAGUE_CODES
from polymake.events.primitives import Sport

__all__ = ["MIN_POLL_INTERVAL", "DiscoveryConfig", "LeagueConfig"]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

MIN_POLL_INTERVAL = timedelta(seconds=5)
"""Guard against hammering Gamma (S3 criterion 3)."""


class LeagueConfig(BaseModel):
    """A league to discover: the Gamma ``/sports`` code and its ``Sport``.

    Keyword-only construction: ``LeagueConfig(code="mls", sport=Sport.SOCCER)``.
    """

    model_config = _FROZEN

    code: str = Field(min_length=1)
    sport: Sport


_SPORT_OF: dict[str, Sport] = {
    "nba": Sport.NBA,
    "nfl": Sport.NFL,
    "epl": Sport.SOCCER,
    "lal": Sport.SOCCER,
    "bun": Sport.SOCCER,
    "sea": Sport.SOCCER,
    "fl1": Sport.SOCCER,
    "ucl": Sport.SOCCER,
}
"""``Sport`` per shared default league code; a code missing here fails at import (KeyError)."""

_DEFAULT_LEAGUES: tuple[LeagueConfig, ...] = tuple(
    LeagueConfig(code=code, sport=_SPORT_OF[code]) for code in DEFAULT_LEAGUE_CODES
)


class DiscoveryConfig(BaseModel):
    model_config = _FROZEN

    leagues: tuple[LeagueConfig, ...] = _DEFAULT_LEAGUES
    """OD1."""
    market_types: frozenset[str] = frozenset({"moneyline"})
    """Exact ``sportsMarketType`` values (OD2, F-TYPE); moneylines only by default (RA5)."""
    horizon: timedelta = timedelta(days=7)
    """OD3."""
    watch_lead: timedelta = timedelta(hours=48)
    """OD5."""
    entry_lead: timedelta = timedelta(hours=12)
    """OD5."""
    poll_interval: timedelta = timedelta(hours=1)
    """OD4."""
    resolution_timeout: timedelta = timedelta(hours=24)
    """OD7; the default is 24 h (OD18c): a closed market whose prices have not settled
    within a day of closing resolves ``UNKNOWN``."""
    stale_after: timedelta = timedelta(hours=24)
    """OD18: an unobservable ``IN_PLAY`` market resolves ``UNKNOWN`` this long after kickoff."""
    rehydrate_lookback: timedelta = timedelta(days=30)
    """OD10."""
    listing_end_slack: timedelta = timedelta(days=1)
    """``end_date_max = now + horizon + listing_end_slack`` (section 2.3)."""
    versions: tuple[Literal["v1", "v2"], ...] = ("v1", "v2")
    """OD9."""
    page_limit: int = Field(default=50, ge=1)
    """Spike value; the maximum is unsettled (F-PAGE)."""
    max_pages: int = Field(default=20, ge=1)
    """Per league per poll."""
    base_url: str = "https://gamma-api.polymarket.com"
    request_timeout: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    """Seconds."""

    @model_validator(mode="after")
    def _check(self) -> Self:
        problems = _config_problems(self)
        if problems:
            raise ValueError("; ".join(problems))
        return self


def _config_problems(c: DiscoveryConfig) -> list[str]:
    """Return every cross-field violation for a discovery config."""
    zero = timedelta(0)
    problems: list[str] = []
    if c.watch_lead <= zero:
        problems.append("watch_lead must be > 0")
    if c.entry_lead <= zero:
        problems.append("entry_lead must be > 0")
    if c.entry_lead > c.watch_lead:
        problems.append("entry_lead must not exceed watch_lead")
    if c.watch_lead > c.horizon:
        problems.append("watch_lead must not exceed horizon")
    if c.poll_interval < MIN_POLL_INTERVAL:
        problems.append(f"poll_interval must be >= {MIN_POLL_INTERVAL}")
    if c.resolution_timeout <= zero:
        problems.append("resolution_timeout must be > 0")
    if c.stale_after <= zero:
        problems.append("stale_after must be > 0")
    if c.listing_end_slack < zero:
        problems.append("listing_end_slack must be >= 0")
    if c.rehydrate_lookback < c.horizon + c.resolution_timeout:
        problems.append("rehydrate_lookback must be >= horizon + resolution_timeout (R4)")
    if not c.leagues:
        problems.append("leagues must not be empty")
    codes = [lg.code for lg in c.leagues]
    if len(set(codes)) != len(codes):
        problems.append("league codes must be unique")
    if any(lg.sport is Sport.OTHER for lg in c.leagues):
        problems.append("a league cannot have sport 'other'")
    if not c.versions:
        problems.append("versions must not be empty")
    if len(set(c.versions)) != len(c.versions):
        problems.append("versions must be unique")
    if not c.market_types:
        problems.append("market_types must not be empty")
    return problems
