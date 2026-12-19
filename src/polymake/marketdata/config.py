"""Market-data configuration.

Plan: docs/plans/phase1-marketdata.md step S3 (decisions MD4, MD7, MD8).
No environment variables are read here. Fixed behaviour from the decisions is not config:
custom features are always on (MD5), the subscribed states and the ``accepting_orders`` rule
are fixed (MD3), and there is no periodic resync (MD7).
Book storage fields: docs/plans/phase1-book-storage.md steps M1 and M2 (MD1 and MD2 deleted).

Build with keyword arguments or ``model_validate``; there is no positional constructor.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polymake.events.primitives import MicroPrice

__all__ = [
    "BACKOFF_JITTER",
    "BACKOFF_MULTIPLIER",
    "BACKOFF_RESET_AFTER",
    "MIN_PING_INTERVAL",
    "MIN_SNAPSHOT_TIMEOUT",
    "WS_URL",
    "MarketDataConfig",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

MIN_PING_INTERVAL = timedelta(seconds=1)
"""S3 criterion 2."""

MIN_SNAPSHOT_TIMEOUT = timedelta(seconds=31)
"""Must exceed W-FIRSTBOOK's observed 30.2 s maximum (S3 criterion 5)."""

# Fixed reconnect settings (no config ever set them; phase1-trim TR18).
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
BACKOFF_MULTIPLIER = Decimal(2)
BACKOFF_JITTER = Decimal("0.2")
"""Fraction of the delay, in ``[0, 1)``."""
BACKOFF_RESET_AFTER = timedelta(seconds=60)
"""Stable connection time after which the backoff restarts from ``backoff_initial``."""


class MarketDataConfig(BaseModel):
    model_config = _FROZEN

    ping_interval: timedelta = timedelta(seconds=10)
    """W-PING."""
    pong_timeout: timedelta = timedelta(seconds=30)
    """No frame at all (including ``PONG``) for this long means the connection is dead."""
    backoff_initial: timedelta = timedelta(milliseconds=500)
    backoff_max: timedelta = timedelta(seconds=30)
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
    inbound_queue_max: int = Field(default=10_000, ge=1)
    """MD8: frames per connection."""
    market_types: frozenset[str] = Field(default=frozenset({"moneyline"}), min_length=1)
    """``MarketInfo.sports_market_type`` values to subscribe (OA3, BS14). Non-empty.

    Governs subscription (M2): every eligible market of these types and every outcome token;
    ``outcomes[0]`` records its book, the others follow ``both_books``."""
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
    if c.max_tokens_per_frame > c.max_tokens_per_connection:
        problems.append("max_tokens_per_frame must not exceed max_tokens_per_connection")
    if c.snapshot_timeout < MIN_SNAPSHOT_TIMEOUT:
        problems.append(f"snapshot_timeout must be >= {MIN_SNAPSHOT_TIMEOUT}")
    if c.snapshot_record_interval <= zero:
        problems.append("snapshot_record_interval must be > 0")
    return problems
