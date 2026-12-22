"""Signal rule registry: rules are chosen by a versioned ``PluginRef`` (hard rule 6)."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from polymake.contracts.plugins import PluginRef, SignalRule
from polymake.signals.rules.follow import RULES as _FOLLOW

__all__ = ["REGISTRY", "UnknownRuleError", "resolve"]


class UnknownRuleError(LookupError):
    """No signal rule is registered for the given ref."""


REGISTRY: Mapping[tuple[str, str], Callable[[], SignalRule]] = {**_FOLLOW}


def resolve(ref: PluginRef) -> SignalRule:
    """Return a fresh rule instance (rules keep state)."""
    factory = REGISTRY.get((ref.definition_id, ref.version))
    if ref.kind != "signal_rule" or factory is None:
        raise UnknownRuleError(f"no signal rule {ref.definition_id}@{ref.version}")
    return factory()
