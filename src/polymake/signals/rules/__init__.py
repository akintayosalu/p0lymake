"""Signal rule registry: rules are chosen by a versioned ``PluginRef`` (hard rule 6)."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from polymake.contracts.plugins import Description, PluginRef, SignalRule
from polymake.signals.rules.follow import DESCRIPTIONS as _FOLLOW_TEXT
from polymake.signals.rules.follow import RULES as _FOLLOW
from polymake.signals.rules.follow import SKIPS as _FOLLOW_SKIPS

__all__ = ["REGISTRY", "UnknownRuleError", "describe", "resolve", "skip_reasons"]


class UnknownRuleError(LookupError):
    """No signal rule is registered for the given ref."""


REGISTRY: Mapping[tuple[str, str], Callable[[], SignalRule]] = {**_FOLLOW}
_DESCRIPTIONS: Mapping[tuple[str, str], Description] = {**_FOLLOW_TEXT}
_SKIPS: Mapping[tuple[str, str], Mapping[str, str]] = {**_FOLLOW_SKIPS}


def resolve(ref: PluginRef) -> SignalRule:
    """Return a fresh rule instance (rules keep state)."""
    factory = REGISTRY.get((ref.definition_id, ref.version))
    if ref.kind != "signal_rule" or factory is None:
        raise UnknownRuleError(f"no signal rule {ref.definition_id}@{ref.version}")
    return factory()


def describe(ref: PluginRef) -> Description:
    text = _DESCRIPTIONS.get((ref.definition_id, ref.version))
    if ref.kind != "signal_rule" or text is None:
        raise UnknownRuleError(f"no signal rule {ref.definition_id}@{ref.version}")
    return text


def skip_reasons(ref: PluginRef) -> Mapping[str, str]:
    """Each ``RuleSkip`` reason of the rule, in plain English."""
    skips = _SKIPS.get((ref.definition_id, ref.version))
    if ref.kind != "signal_rule" or skips is None:
        raise UnknownRuleError(f"no signal rule {ref.definition_id}@{ref.version}")
    return skips
