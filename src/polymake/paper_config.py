"""``polymake-paper`` configuration: followings, strategy, per-portfolio bankroll and limits.

Every following is its own paper portfolio. ``portfolio`` holds the defaults for all of them;
a ``[portfolios.<name>]`` table overrides only the keys it sets. Money and fractions are
TOML strings or integers, never floats. No credentials, nothing read from the environment.
``marketdata.both_books`` must be ``"always"``: the first-book wait expects a snapshot for
every outcome of a subscribed market. ``book_retention`` (off by default) is at least a day: a bare
TOML number is seconds.

Plan: docs/plans/phase4-paper.md step P1.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, Self, cast

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from polymake._cli import ConfigError, load_model
from polymake.backtest.config import FollowingConfig, Ref, check_followings
from polymake.discovery.config import DiscoveryConfig
from polymake.marketdata.config import MarketDataConfig
from polymake.risk.config import PortfolioRisk, RiskLimits
from polymake.signals.rules import REGISTRY as RULES
from polymake.strategy import REGISTRY as STRATEGIES
from polymake.strategy.config import ExitRules
from polymake.wallets.scorers import REGISTRY as SCORERS

__all__ = ["PaperConfig", "PortfolioSettings", "load_config"]

_FROZEN = ConfigDict(frozen=True, extra="forbid")
_DEFAULT_STORE = Path("/Volumes/poly/polymake-paper/paper.sqlite")
_MIN_BOOK_RETENTION = timedelta(days=1)


def _no_float(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, Decimal | str | int):
        raise ValueError(f"expected a quoted decimal string or an integer, got {value!r}")
    return value


_Dec = Annotated[Decimal, BeforeValidator(_no_float), Field(allow_inf_nan=False)]
_NonNeg = Annotated[_Dec, Field(ge=0)]
_Positive = Annotated[_Dec, Field(gt=0)]


class PortfolioSettings(BaseModel):
    """Bankroll, risk limits (fractions as in ``RiskLimits``) and exit rules of a portfolio."""

    model_config = _FROZEN

    bankroll: _Positive = Decimal(10000)
    per_market: _NonNeg = Decimal("0.03")
    per_sport: _NonNeg = Decimal("0.25")
    total: _NonNeg = Decimal("0.50")
    max_open: Annotated[int, Field(ge=0, strict=True)] = 25
    daily_loss: _NonNeg = Decimal("0.05")
    min_shares: _Positive = Decimal(5)
    take_profit_cents: _Positive | None = None
    stop_loss_cents: _Positive | None = None

    def risk(self) -> PortfolioRisk:
        limits = RiskLimits(
            per_market=self.per_market,
            per_sport=self.per_sport,
            total=self.total,
            max_open=self.max_open,
            daily_loss=self.daily_loss,
            min_shares=self.min_shares,
        )
        return PortfolioRisk(bankroll=self.bankroll, limits=limits)

    def exit_rules(self) -> ExitRules:
        return ExitRules(
            take_profit_cents=self.take_profit_cents, stop_loss_cents=self.stop_loss_cents
        )


class PaperConfig(BaseModel):
    model_config = _FROZEN

    wallets_config: Path
    store_path: Path = _DEFAULT_STORE
    strategy: Ref = Ref(definition_id="fixed", version="2")
    followings: tuple[FollowingConfig, ...] = Field(min_length=1)
    portfolio: PortfolioSettings = PortfolioSettings()
    portfolios: Mapping[str, PortfolioSettings] = Field(
        default_factory=dict[str, PortfolioSettings]
    )
    """Per-following overrides; only the keys a table sets replace ``portfolio``'s."""
    fee: Literal["us", "intl"] = "us"
    fee_theta: _Positive | None = None
    """Overrides the fee model's theta."""
    tick_seconds: Annotated[int, Field(ge=1, strict=True)] = 10
    kill_file: str = Field(default="KILL", min_length=1)
    """Relative to the store's folder; while it exists, the kill switch is on."""
    discovery: DiscoveryConfig = DiscoveryConfig()
    marketdata: MarketDataConfig = MarketDataConfig(both_books="always")
    """Only the markets the paper trader trades are subscribed."""
    book_retention: timedelta | None = None
    """Band books older than this are deleted hourly; unset keeps them forever."""

    @field_validator("wallets_config", "store_path")
    @classmethod
    def _absolute_path(cls, v: Path) -> Path:
        return v.expanduser().absolute()

    _followings = field_validator("followings")(check_followings)

    @field_validator("marketdata", mode="before")
    @classmethod
    def _both_books_default(cls, v: object) -> object:
        """A ``[marketdata]`` table need not restate ``both_books``."""
        if not isinstance(v, Mapping):
            return v
        table = cast("Mapping[str, Any]", v)
        return table if "both_books" in table else {**table, "both_books": "always"}

    @field_validator("book_retention")
    @classmethod
    def _retention_floor(cls, v: timedelta | None) -> timedelta | None:
        if v is not None and v < _MIN_BOOK_RETENTION:
            raise ValueError(
                f'must be at least 1 day (for example "P7D"; a bare number means seconds), got {v}'
            )
        return v

    @field_validator("kill_file")
    @classmethod
    def _relative(cls, v: str) -> str:
        if Path(v).is_absolute() or ".." in Path(v).parts:
            raise ValueError("kill_file must be a path inside the store's folder")
        return v

    @model_validator(mode="after")
    def _known_overrides(self) -> Self:
        unknown = sorted(set(self.portfolios) - {f.name for f in self.followings})
        if unknown:
            raise ValueError(f"portfolios for unknown followings: {', '.join(unknown)}")
        return self

    @model_validator(mode="after")
    def _books_for_every_traded_market(self) -> Self:
        if self.marketdata.both_books != "always":
            raise ValueError('marketdata.both_books must be "always"')
        missing = sorted(self.discovery.market_types - self.marketdata.market_types)
        if missing:
            raise ValueError(f"marketdata.market_types lacks discovered types: {missing}")
        return self

    @property
    def kill_path(self) -> Path:
        return self.store_path.parent / self.kill_file

    def settings_for(self, name: str) -> PortfolioSettings:
        override = self.portfolios.get(name)
        if override is None:
            return self.portfolio
        return self.portfolio.model_copy(
            update={k: getattr(override, k) for k in override.model_fields_set}
        )


def _label(ref: Ref) -> str:
    return f"{ref.definition_id}@{ref.version}"


def load_config(path: Path) -> PaperConfig:
    """Load the TOML config and check every rule, scorer and strategy ref; opens no store."""
    cfg = load_model(path, PaperConfig)
    for f in cfg.followings:
        if (f.rule.definition_id, f.rule.version) not in RULES:
            raise ConfigError(f"{path}: {f.name}: unknown signal rule {_label(f.rule)}")
        if (f.set.definition_id, f.set.version) not in SCORERS:
            raise ConfigError(f"{path}: {f.name}: unknown wallet scorer {_label(f.set)}")
    if (cfg.strategy.definition_id, cfg.strategy.version) not in STRATEGIES:
        raise ConfigError(f"{path}: unknown strategy {_label(cfg.strategy)}")
    return cfg
