"""PROVISIONAL: smart-money plugin contracts; ``SignalRule`` is finalised in Phase 3.

``WalletScorer`` and ``ScoringInput`` are final (docs/plans/phase2-wallets.md section 2.2).
``SignalRule`` and ``SignalProposal`` are still provisional (docs/plans/phase1-foundation.md
section 2.5). Scorers and rules are selected by a versioned ``PluginRef`` in config, never
hard-coded into the pipeline (hard rule 6).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from polymake.events.marketdata import TradeObserved
from polymake.events.primitives import ExactDecimal, Side
from polymake.events.wallet import TokenClose, WalletPosition, WalletScore, WalletTrade

__all__ = ["PluginRef", "ScoringInput", "SignalProposal", "SignalRule", "WalletScorer"]


class PluginRef(BaseModel):
    """Versioned reference to a scorer or rule definition."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["wallet_scorer", "signal_rule"]
    definition_id: str
    version: str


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
    """Pure, deterministic wallet scoring (plan phase2-wallets section 2.2)."""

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
