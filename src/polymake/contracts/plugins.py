"""PROVISIONAL: smart-money plugin contracts, to be finalised in Phases 2 and 3.

Plan: docs/plans/phase1-foundation.md section 2.5. Scorers and rules are selected by a
versioned ``PluginRef`` in config, never hard-coded into the pipeline (hard rule 6).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from polymake.events.marketdata import TradeObserved
from polymake.events.primitives import ExactDecimal, Side

__all__ = ["PluginRef", "SignalProposal", "SignalRule", "WalletScorer"]


class PluginRef(BaseModel):
    """Versioned reference to a scorer or rule definition."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["wallet_scorer", "signal_rule"]
    definition_id: str
    version: str


class WalletScorer(Protocol):
    """Pure, synchronous wallet scoring with no lookahead past ``as_of``."""

    @property
    def definition_id(self) -> str: ...

    @property
    def version(self) -> str: ...

    def score(
        self,
        trades_by_wallet: Mapping[str, Sequence[TradeObserved]],
        *,
        as_of: datetime,
    ) -> Mapping[str, Decimal]:
        """Score wallets using only trades at or before ``as_of`` (an aware UTC datetime)."""
        ...


class SignalProposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    token_id: str
    side: Side
    strength: ExactDecimal
    """Decimal or numeric string only; floats are rejected (O9)."""
    reason: str


class SignalRule(Protocol):
    @property
    def definition_id(self) -> str: ...

    @property
    def version(self) -> str: ...

    def evaluate(
        self,
        trade: TradeObserved,
        wallet_scores: Mapping[str, Decimal],
        *,
        now: datetime,
    ) -> Sequence[SignalProposal]:
        """Propose signals for ``trade``; ``now`` is an aware UTC datetime."""
        ...

    def reset(self) -> None: ...
