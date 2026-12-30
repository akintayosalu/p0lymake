"""Smart-money plugin contracts: wallet scorers, signal rules and strategies.

Plugins are picked by a versioned ``PluginRef`` in config, never hard-coded into the
pipeline (hard rule 6). Rules see orders in ``seen_at`` order and may keep state from
what they were passed, never more.

Plans: docs/plans/phase3-signals.md section 2.4, docs/plans/phase4-paper.md step S1.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from polymake.events.market import MarketContext
from polymake.events.order import ExitPlan
from polymake.events.primitives import ExactDecimal, Side
from polymake.events.signal import SetRef, SmartFlowSignalPayload, WalletTradeSeenPayload
from polymake.events.wallet import TokenClose, WalletPosition, WalletScore, WalletTrade

ScoreUnit = Literal["roi", "usd", "price"]

__all__ = [
    "Description",
    "EntryOrder",
    "PluginRef",
    "RuleSkip",
    "ScoreUnit",
    "ScoringInput",
    "SignalProposal",
    "SignalRule",
    "SmartTrade",
    "Strategy",
    "WalletScorer",
]


class PluginRef(BaseModel):
    """Versioned reference to a scorer, rule or strategy definition."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["wallet_scorer", "signal_rule", "strategy"]
    definition_id: str
    version: str


@dataclass(frozen=True, slots=True)
class Description:
    """A versioned definition in plain English, built from its pinned constants."""

    short: str
    text: str
    points: tuple[str, ...] = ()
    """The same definition as a few short bullet points."""
    unit: ScoreUnit | None = None
    """How a scorer's score reads: a return (``roi``), dollars (``usd``) or a price gap."""


@dataclass(frozen=True)
class ScoringInput:
    """History already cut at ``as_of`` by the caller, handed to a ``WalletScorer``."""

    positions: Mapping[str, Sequence[WalletPosition]]
    """By wallet."""
    trades: Mapping[str, Sequence[WalletTrade]]
    """By wallet; empty before S11."""
    closes: Mapping[str, TokenClose]
    """By token_id; empty before S11."""


class WalletScorer(Protocol):
    """Pure, deterministic wallet scoring (plan phase2-wallets section 2.2).

    Each wallet is judged on its own rows and the closes only, never against other wallets:
    the daily run hands wallets over one at a time (plan wallets-memory).
    """

    @property
    def definition_id(self) -> str: ...

    @property
    def version(self) -> str: ...

    def score(self, data: ScoringInput, *, as_of: datetime) -> Sequence[WalletScore]:
        """Return only the selected wallets, with ``capped=False`` (the run sets it).

        The input is already cut at ``as_of`` by the caller; ``as_of`` (an aware UTC
        datetime) is given for lookback windows.
        """
        ...


class SignalProposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    token_id: str
    side: Side
    strength: ExactDecimal
    """Decimal or numeric string only; floats are rejected (O9)."""
    reason: str


@dataclass(frozen=True)
class SmartTrade:
    """A smart wallet's order as a rule sees it; ``market`` is as known at ``seen_at``."""

    order: WalletTradeSeenPayload
    set_ref: SetRef
    score: Decimal
    rank: int
    market: MarketContext


@dataclass(frozen=True)
class RuleSkip:
    reason: str


class SignalRule(Protocol):
    @property
    def definition_id(self) -> str: ...

    @property
    def version(self) -> str: ...

    def evaluate(self, trade: SmartTrade) -> SignalProposal | RuleSkip:
        """Called in ``seen_at`` order; may keep state from earlier calls."""
        ...

    def reset(self) -> None: ...


@dataclass(frozen=True)
class EntryOrder:
    size: Decimal
    limit_price: Decimal
    exit_plan: ExitPlan


class Strategy(Protocol):
    @property
    def definition_id(self) -> str: ...

    @property
    def version(self) -> str: ...

    def entry(
        self, signal: SmartFlowSignalPayload, market: MarketContext, equity: Decimal
    ) -> EntryOrder | RuleSkip:
        """``equity`` is the signal's portfolio equity (bankroll plus realized P&L), USDC."""
        ...
