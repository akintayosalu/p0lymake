"""S3: DiscoveryConfig (plan docs/plans/phase1-discovery.md step S3)."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.discovery.config import LISTING_END_SLACK, DiscoveryConfig, LeagueConfig
from polymake.events.primitives import Sport

H = timedelta(hours=1)
D = timedelta(days=1)


def _bad(**kw: Any) -> None:
    with pytest.raises(ValidationError):
        DiscoveryConfig.model_validate(kw)


def test_defaults_table() -> None:
    c = DiscoveryConfig()
    assert c.leagues == (
        LeagueConfig(code="nba", sport=Sport.NBA),
        LeagueConfig(code="nfl", sport=Sport.NFL),
        LeagueConfig(code="epl", sport=Sport.SOCCER),
        LeagueConfig(code="lal", sport=Sport.SOCCER),
        LeagueConfig(code="bun", sport=Sport.SOCCER),
        LeagueConfig(code="sea", sport=Sport.SOCCER),
        LeagueConfig(code="fl1", sport=Sport.SOCCER),
        LeagueConfig(code="ucl", sport=Sport.SOCCER),
    )
    assert c.market_types == frozenset({"moneyline"})
    assert c.horizon == 7 * D
    assert c.watch_lead == 48 * H
    assert c.entry_lead == 12 * H
    assert c.poll_interval == H
    assert c.resolution_timeout == 24 * H
    assert c.stale_after == 24 * H
    assert c.rehydrate_lookback == 30 * D
    assert c.versions == ("v1", "v2")
    assert c.page_limit == 50
    assert c.max_pages == 20
    assert c.base_url == "https://gamma-api.polymarket.com"
    assert c.request_timeout == 10.0


def test_default_league_codes_exact() -> None:
    codes = {lg.code for lg in DiscoveryConfig().leagues}
    assert codes == {"nba", "nfl", "epl", "lal", "bun", "sea", "fl1", "ucl"}
    assert "uel" not in codes
    assert "mls" not in codes


def test_entry_lead_must_be_below_watch_lead() -> None:
    _bad(entry_lead="PT49H", watch_lead="PT48H")
    DiscoveryConfig.model_validate({"entry_lead": "PT47H", "watch_lead": "PT48H"})


def test_watch_lead_cannot_exceed_horizon() -> None:
    _bad(watch_lead="P8D", horizon="P7D", rehydrate_lookback="P60D")


@pytest.mark.parametrize("field", ["watch_lead", "entry_lead"])
@pytest.mark.parametrize("value", ["PT0S", "-PT1H"])
def test_non_positive_lead_rejected(field: str, value: str) -> None:
    _bad(**{field: value})


def test_poll_interval_guard() -> None:
    _bad(poll_interval="PT4S")
    _bad(poll_interval="PT4.999S")
    assert DiscoveryConfig(poll_interval=timedelta(seconds=5)).poll_interval == timedelta(seconds=5)
    assert DiscoveryConfig(poll_interval=H).poll_interval == H


def test_leagues_empty_rejected() -> None:
    _bad(leagues=())


def test_duplicate_league_codes_rejected() -> None:
    _bad(
        leagues=(
            {"code": "epl", "sport": "soccer"},
            {"code": "epl", "sport": "soccer"},
        )
    )


def test_other_sport_rejected() -> None:
    _bad(leagues=({"code": "x", "sport": "other"},))


def test_custom_league_accepted() -> None:
    base = DiscoveryConfig().leagues
    c = DiscoveryConfig(leagues=(*base, LeagueConfig(code="mls", sport=Sport.SOCCER)))
    assert "mls" in {lg.code for lg in c.leagues}


def test_versions_validation() -> None:
    _bad(versions=())
    _bad(versions=("v1", "v1"))
    _bad(versions=("v3",))
    assert DiscoveryConfig.model_validate({"versions": ["v2"]}).versions == ("v2",)


@pytest.mark.parametrize("field", ["page_limit", "max_pages"])
def test_page_bounds(field: str) -> None:
    _bad(**{field: 0})
    assert getattr(DiscoveryConfig.model_validate({field: 1}), field) == 1


def test_market_types_empty_rejected() -> None:
    _bad(market_types=frozenset())


def test_rehydrate_lookback_must_cover_horizon_plus_timeout() -> None:
    _bad(rehydrate_lookback="P13D", horizon="P7D", resolution_timeout="P7D")
    c = DiscoveryConfig.model_validate(
        {"rehydrate_lookback": "P14D", "horizon": "P7D", "resolution_timeout": "P7D"}
    )
    assert c.rehydrate_lookback == 14 * D


def test_model_validate_from_plain_dict_with_iso_durations() -> None:
    c = DiscoveryConfig.model_validate(
        {
            "poll_interval": "PT1H",
            "horizon": "P3D",
            "watch_lead": "PT24H",
            "entry_lead": "PT6H",
            "market_types": ["moneyline"],
            "leagues": [{"code": "nba", "sport": "nba"}],
        }
    )
    assert c.poll_interval == H
    assert c.horizon == 3 * D
    assert c.market_types == frozenset({"moneyline"})
    assert c.leagues == (LeagueConfig(code="nba", sport=Sport.NBA),)


def test_config_is_frozen() -> None:
    c = DiscoveryConfig()
    with pytest.raises(ValidationError):
        c.page_limit = 10
    with pytest.raises(ValidationError):
        c.leagues[0].code = "x"


def test_nested_league_extra_key_is_validation_error() -> None:
    _bad(leagues=[{"code": "a", "sport": "nba", "tag": 1}])


def test_nested_league_missing_sport_is_validation_error() -> None:
    _bad(leagues=[{"code": "a"}])


def test_league_config_extra_kwarg_is_validation_error() -> None:
    extra: dict[str, Any] = {"extra": 1}
    with pytest.raises(ValidationError):
        LeagueConfig(code="x", sport=Sport.NBA, **extra)


@pytest.mark.parametrize("value", ["PT0S", "-PT1H"])
def test_resolution_timeout_must_be_positive(value: str) -> None:
    _bad(resolution_timeout=value)


def test_listing_end_slack_is_no_longer_a_setting() -> None:
    """TR18: it is the constant ``LISTING_END_SLACK``; a config naming it is refused."""
    assert timedelta(days=1) == LISTING_END_SLACK
    with pytest.raises(ValidationError, match="listing_end_slack"):
        DiscoveryConfig.model_validate({"listing_end_slack": "P1D"})


@pytest.mark.parametrize("value", [0, -1.0, float("inf")])
def test_request_timeout_must_be_positive_and_finite(value: float) -> None:
    _bad(request_timeout=value)


def test_empty_league_code_rejected() -> None:
    _bad(leagues=[{"code": "", "sport": "nba"}])


def test_entry_lead_equal_to_watch_lead_accepted() -> None:
    c = DiscoveryConfig.model_validate({"entry_lead": "PT48H", "watch_lead": "PT48H"})
    assert c.entry_lead == c.watch_lead


@pytest.mark.parametrize("value", ["PT0S", "-PT1H"])
def test_stale_after_must_be_positive(value: str) -> None:
    _bad(stale_after=value)


def test_stale_after_is_configurable() -> None:
    assert DiscoveryConfig.model_validate({"stale_after": "PT6H"}).stale_after == 6 * H


# --- book storage D1: moneyline default ---------------------------------------------------------


def test_d1_c1_default_market_types_is_exactly_moneyline() -> None:
    assert DiscoveryConfig().market_types == {"moneyline"}
    assert DiscoveryConfig.model_validate({}).market_types == frozenset({"moneyline"})


def test_d1_c5_explicit_moneyline_and_spreads_config_loads() -> None:
    wanted = frozenset({"moneyline", "spreads"})
    assert DiscoveryConfig(market_types=wanted).market_types == wanted
    loaded = DiscoveryConfig.model_validate({"market_types": ["moneyline", "spreads"]})
    assert loaded.market_types == wanted


def test_d1_c6_discovery_source_has_no_spreads_or_totals_literal() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "polymake" / "discovery"
    files = sorted(root.rglob("*.py"))
    assert files
    quoted = re.compile(r"""["'](spreads|totals)["']""")
    offenders = [
        f"{f.name}: {m.group(0)}"
        for f in files
        for m in quoted.finditer(f.read_text(encoding="utf-8"))
    ]
    assert offenders == []
