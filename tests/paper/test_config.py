"""Paper config: decimals without floats, per-portfolio overrides, the shipped TOML."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.execution.fees import INTL_TAKER, US_TAKER, FeeModel
from polymake.paper import fee_model
from polymake.paper_config import load_config
from tests.paper.scenario import config

D = Decimal
REPO = Path(__file__).resolve().parents[2]


def test_shipped_config_loads() -> None:
    cfg = load_config(REPO / "config" / "paper.toml")
    assert [f.name for f in cfg.followings] == [
        "follow1-pnl1-all",
        "follow1-pnl2-top20",
        "follow2-pnl1-all",
    ]
    assert (cfg.strategy.definition_id, cfg.strategy.version) == ("fixed", "2")
    assert cfg.kill_path == Path("/Volumes/poly/polymake-paper/KILL")
    assert cfg.settings_for("follow2-pnl1-all").risk().limits.per_market == D("0.03")


def test_override_replaces_only_the_keys_it_sets(tmp_path: Path) -> None:
    cfg = config(
        tmp_path,
        portfolio={"bankroll": 5000, "per_market": "0.02", "take_profit_cents": "5"},
        portfolios={"f1": {"per_market": "0.04", "max_open": 3}},
    )
    s = cfg.settings_for("f1")
    assert (s.bankroll, s.per_market, s.max_open, s.take_profit_cents) == (
        D(5000),
        D("0.04"),
        3,
        D(5),
    )
    assert s.risk().limits.per_sport == D("0.25")


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ({"portfolio": {"bankroll": 10000.5}}, "quoted decimal"),
        ({"portfolio": {"per_market": 0.03}}, "quoted decimal"),
        ({"fee_theta": 0.07}, "quoted decimal"),
        ({"portfolios": {"nobody": {"bankroll": 1}}}, "unknown followings: nobody"),
        ({"portfolios": {"f1": {"bankrol": 1}}}, "Extra inputs"),
        ({"kill_file": "/tmp/KILL"}, "inside"),
        ({"kill_file": "../KILL"}, "inside"),
        ({"tick_seconds": 0}, "greater than or equal"),
        ({"book_retention": 3600}, "at least 1 day"),
        ({"marketdata": {"both_books": "neg_risk"}}, "both_books must be"),
        ({"discovery": {"market_types": ["moneyline", "totals"]}}, "lacks discovered types"),
    ],
)
def test_invalid_config_is_refused(tmp_path: Path, extra: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        config(tmp_path, **extra)


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, US_TAKER),
        ({"fee": "intl"}, INTL_TAKER),
        ({"fee_theta": "0.06"}, FeeModel(D("0.06"), 2)),
    ],
)
def test_fee_model(tmp_path: Path, extra: dict[str, Any], expected: FeeModel) -> None:
    assert fee_model(config(tmp_path, **extra)) == expected


def test_a_marketdata_table_keeps_both_books(tmp_path: Path) -> None:
    cfg = config(tmp_path, marketdata={"ping_interval": "PT20S"})
    assert (cfg.marketdata.both_books, cfg.marketdata.ping_interval.seconds) == ("always", 20)
