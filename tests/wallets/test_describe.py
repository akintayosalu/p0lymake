"""Scorer descriptions come from each version's pinned constants."""

from __future__ import annotations

import pytest

from polymake.contracts.plugins import PluginRef
from polymake.wallets.scorers import REGISTRY, UnknownScorerError, describe


def _ref(definition_id: str, version: str, kind: str = "wallet_scorer") -> PluginRef:
    return PluginRef.model_validate(
        {"kind": kind, "definition_id": definition_id, "version": version}
    )


@pytest.mark.parametrize(
    ("definition_id", "version", "short", "in_text"),
    [
        (
            "sports_pnl",
            "1",
            "profitable sports wallets, ranked by ROI",
            ["30 markets", "180 days", "5%", "$1,000", "market maker"],
        ),
        (
            "sports_pnl",
            "2",
            "profitable sports wallets, ranked by profit minus their best market",
            ["30 markets", "180 days", "5%", "$1,000"],
        ),
        ("pre_kickoff", "1", "wallets that beat the closing price", ["20 markets", "1¢", "55%"]),
    ],
)
def test_describe_scorer(definition_id: str, version: str, short: str, in_text: list[str]) -> None:
    d = describe(_ref(definition_id, version))
    assert d.short.startswith(short)
    assert all(s in d.text for s in in_text), d.text


@pytest.mark.parametrize(
    "ref", [_ref("sports_pnl", "9"), _ref("sports_pnl", "1", kind="signal_rule")]
)
def test_describe_unknown_scorer(ref: PluginRef) -> None:
    with pytest.raises(UnknownScorerError):
        describe(ref)


def test_every_registered_scorer_is_described() -> None:
    for d, v in REGISTRY:
        desc = describe(_ref(d, v))
        assert desc.short and desc.points
