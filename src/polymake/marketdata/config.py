"""Market-data configuration.

Plan: docs/plans/phase1-marketdata.md step S3 (decisions MD1, MD2, MD4, MD7, MD8).
No environment variables are read here. Fixed behaviour from the decisions is not config:
custom features are always on (MD5), the subscribed states and the ``accepting_orders`` rule
are fixed (MD3), and there is no periodic resync (MD7).
Book storage fields: docs/plans/phase1-book-storage.md step M1.

Build with keyword arguments or ``model_validate``; there is no positional constructor.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polymake.events.primitives import ExactDecimal, MicroPrice

__all__ = [
    "MIN_PING_INTERVAL",
    "MIN_SNAPSHOT_TIMEOUT",
    "MarketDataConfig",
    "ScopeConfig",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

MIN_PING_INTERVAL = timedelta(seconds=1)
"""S3 criterion 2."""

MIN_SNAPSHOT_TIMEOUT = timedelta(seconds=31)
"""Must exceed W-FIRSTBOOK's observed 30.2 s maximum (S3 criterion 5)."""

_NonNegativeDecimal = Annotated[ExactDecimal, Field(ge=0, allow_inf_nan=False)]


class ScopeConfig(BaseModel):
    """Which markets of a game are subscribed (MD1)."""

    model_config = _FROZEN

    market_types: frozenset[str] = frozenset({"moneyline", "spreads", "totals"})
    """``MarketInfo.sports_market_type`` values eligible for subscription."""
    moneyline_types: frozenset[str] = frozenset({"moneyline"})
    """Always subscribed for every game. Must be a subset of ``market_types``; may be empty."""
    top_n_per_game: int = Field(default=4, ge=0)
    """Other main lines per game by discovery-time liquidity; 0 means moneylines only."""
    min_liquidity: _NonNegativeDecimal | None = None
    """Liquidity floor for the top-N lines; ``None`` means no floor."""

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.moneyline_types <= self.market_types:
            extra = sorted(self.moneyline_types - self.market_types)
            raise ValueError(f"moneyline_types must be a subset of market_types; extra: {extra}")
        return self


class MarketDataConfig(BaseModel):
    model_config = _FROZEN

    ws_url: str = Field(
        default="wss://ws-subscriptions-clob.polymarket.com/ws/market", min_length=1
    )
    ping_interval: timedelta = timedelta(seconds=10)
    """W-PING."""
    pong_timeout: timedelta = timedelta(seconds=30)
    """No frame at all (including ``PONG``) for this long means the connection is dead."""
    backoff_initial: timedelta = timedelta(milliseconds=500)
    backoff_max: timedelta = timedelta(seconds=30)
    backoff_multiplier: Annotated[ExactDecimal, Field(ge=1, allow_inf_nan=False)] = Decimal(2)
    """Decimal or str only, like every config decimal."""
    backoff_jitter: Annotated[ExactDecimal, Field(ge=0, lt=1, allow_inf_nan=False)] = Decimal("0.2")
    """Fraction of the delay, in ``[0, 1)``."""
    backoff_reset_after: timedelta = timedelta(seconds=60)
    """Stable connection time after which the backoff restarts from ``backoff_initial``."""
    max_tokens_per_connection: int = Field(default=250, ge=1)
    """MD4."""
    max_connections: int = Field(default=20, ge=1)
    """MD4."""
    max_tokens_per_frame: int = Field(default=100, ge=1)
    """MD4."""
    max_frame_bytes: int = Field(default=16 * 1024 * 1024, ge=1)
    """W-ARRAY (120 full books)."""
    snapshot_timeout: timedelta = timedelta(seconds=60)
    """W-FIRSTBOOK."""
    max_snapshot_retries: int = Field(default=3, ge=0)
    drift_backstop: timedelta = timedelta(seconds=60)
    """MD7: resync only after a mismatch lasts this long with no snapshot arriving."""
    min_resync_interval: timedelta = timedelta(seconds=30)
    """MD7: per-token minimum gap between resyncs."""
    inbound_queue_max: int = Field(default=10_000, ge=1)
    """MD8: frames per connection."""
    tokens_per_market: Literal["both", "first"] = "both"
    """MD2."""
    scope: ScopeConfig = ScopeConfig()
    """MD1."""
    market_types: frozenset[str] = Field(default=frozenset({"moneyline"}), min_length=1)
    """``MarketInfo.sports_market_type`` values to subscribe (OA3, BS14). Non-empty.

    Takes effect from book-storage M2; until then ``scope`` governs subscription."""
    band_width: Annotated[MicroPrice, Field(gt=0)] = Decimal("0.05")
    """Absolute band around each side's best price (OQ8). At most 6 decimal places (BS4)."""
    snapshot_record_interval: timedelta = timedelta(minutes=10)
    """BS7: an unchanged band snapshot is still recorded once the last one is this old."""
    both_books: Literal["never", "neg_risk", "always"] = "neg_risk"
    """BS15: which markets record the band book of their non-first outcome tokens too."""

    @model_validator(mode="after")
    def _check(self) -> Self:
        problems = _config_problems(self)
        if problems:
            raise ValueError("; ".join(problems))
        return self


def _config_problems(c: MarketDataConfig) -> list[str]:
    """Return every cross-field violation for a market-data config."""
    zero = timedelta(0)
    problems: list[str] = []
    if c.ping_interval < MIN_PING_INTERVAL:
        problems.append(f"ping_interval must be >= {MIN_PING_INTERVAL}")
    if c.ping_interval >= c.pong_timeout:
        problems.append("ping_interval must be < pong_timeout")
    if c.backoff_initial <= zero:
        problems.append("backoff_initial must be > 0")
    if c.backoff_initial > c.backoff_max:
        problems.append("backoff_initial must not exceed backoff_max")
    if c.backoff_reset_after <= zero:
        problems.append("backoff_reset_after must be > 0")
    if c.max_tokens_per_frame > c.max_tokens_per_connection:
        problems.append("max_tokens_per_frame must not exceed max_tokens_per_connection")
    if c.snapshot_timeout < MIN_SNAPSHOT_TIMEOUT:
        problems.append(f"snapshot_timeout must be >= {MIN_SNAPSHOT_TIMEOUT}")
    if c.drift_backstop <= zero:
        problems.append("drift_backstop must be > 0")
    if c.min_resync_interval <= zero:
        problems.append("min_resync_interval must be > 0")
    if c.snapshot_record_interval <= zero:
        problems.append("snapshot_record_interval must be > 0")
    return problems
