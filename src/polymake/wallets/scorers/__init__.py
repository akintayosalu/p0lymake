"""Wallet scorer registry: definitions are chosen by a versioned ``PluginRef`` (hard rule 6)."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from polymake.contracts.plugins import PluginRef, WalletScorer
from polymake.wallets.scorers.pre_kickoff import PreKickoffV1
from polymake.wallets.scorers.sports_pnl import SportsPnlV1, SportsPnlV2

__all__ = ["REGISTRY", "UnknownScorerError", "resolve"]


class UnknownScorerError(LookupError):
    """No scorer is registered for the given ref."""


REGISTRY: Mapping[tuple[str, str], Callable[[], WalletScorer]] = {
    ("sports_pnl", "1"): SportsPnlV1,
    ("sports_pnl", "2"): SportsPnlV2,
    ("pre_kickoff", "1"): PreKickoffV1,
}


def resolve(ref: PluginRef) -> WalletScorer:
    factory = REGISTRY.get((ref.definition_id, ref.version))
    if ref.kind != "wallet_scorer" or factory is None:
        raise UnknownScorerError(f"no wallet scorer {ref.definition_id}@{ref.version}")
    return factory()
