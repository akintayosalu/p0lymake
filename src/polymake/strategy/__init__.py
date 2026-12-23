"""Strategy registry: definitions are chosen by a versioned ``PluginRef`` (hard rule 6)."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from polymake.contracts.plugins import PluginRef, Strategy
from polymake.strategy.fixed import FixedV1, FixedV2

__all__ = ["REGISTRY", "UnknownStrategyError", "resolve"]


class UnknownStrategyError(LookupError):
    """No strategy is registered for the given ref."""


REGISTRY: Mapping[tuple[str, str], Callable[[], Strategy]] = {
    ("fixed", "1"): FixedV1,
    ("fixed", "2"): FixedV2,
}


def resolve(ref: PluginRef) -> Strategy:
    factory = REGISTRY.get((ref.definition_id, ref.version))
    if ref.kind != "strategy" or factory is None:
        raise UnknownStrategyError(f"no strategy {ref.definition_id}@{ref.version}")
    return factory()
