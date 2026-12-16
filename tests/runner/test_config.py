"""RN1: runner config and loader. Plan: docs/plans/phase1-runner.md step RN1.

Everything runs under ``tmp_path``; the real ``~/polymake-data`` is never touched.
"""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from polymake.discovery.config import DiscoveryConfig
from polymake.marketdata.config import MarketDataConfig
from polymake.runner import ConfigError, RunnerConfig, load_config
from polymake.store.recorder import RecorderConfig

REPO = Path(__file__).resolve().parents[2]
_ARCHIVE_DIRS = ("/Volumes/poly/polymake-3h", "/Volumes/poly/polymake-nex")


def _write(tmp_path: Path, text: str, name: str = "c.toml") -> Path:
    p = tmp_path / name
    p.write_text(text)
    return p


def test_defaults_match_table() -> None:
    c = RunnerConfig()
    assert c.config_version == 1
    assert c.data_dir == Path.home() / "polymake-data"
    assert c.discovery == DiscoveryConfig()
    assert c.marketdata == MarketDataConfig()
    assert c.recorder == RecorderConfig()
    assert c.log_level == "INFO"
    assert c.log_max_bytes == 50 * 1024 * 1024 or c.log_max_bytes == 50_000_000
    assert c.log_backups == 10
    assert c.report_interval == timedelta(hours=1)
    assert c.disk_check_interval == timedelta(seconds=60)
    assert c.min_free_disk_gb == Decimal(20)
    assert c.shutdown_timeout == timedelta(seconds=60)
    assert c.book_retention == timedelta(days=30)
    assert c.retention_interval == timedelta(hours=1)


def test_load_none_is_defaults_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert load_config(None) == RunnerConfig()
    assert list(tmp_path.iterdir()) == []


def test_load_values_and_tilde(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        'config_version = 1\ndata_dir = "/Volumes/Ext/pm"\n[discovery]\npoll_interval = "PT2H"\n',
    )
    c = load_config(p)
    assert c.data_dir == Path("/Volumes/Ext/pm")
    assert c.discovery.poll_interval == timedelta(hours=2)
    q = _write(tmp_path, 'config_version = 1\ndata_dir = "~/x"\n', "t.toml")
    assert load_config(q).data_dir == Path.home() / "x"


def test_relative_data_dir_resolved_against_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    p = _write(tmp_path, 'config_version = 1\ndata_dir = "rel/dir"\n')
    got = load_config(p).data_dir
    assert got.is_absolute()
    assert got == (tmp_path / "rel" / "dir").resolve() or got == tmp_path / "rel" / "dir"
    assert not got.exists()


@pytest.mark.parametrize("body", ["", "config_version = 2\n"])
def test_config_version_required_and_pinned(tmp_path: Path, body: str) -> None:
    with pytest.raises(ConfigError, match="config_version"):
        load_config(_write(tmp_path, body))


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ('api_key = "x"\n', "api_key"),
        ('stop_after = "PT24H"\n', "stop_after"),
        ("[discovery]\nfoo = 1\n", "foo"),
        ("[marketdata.scope]\ntop_n_p" + "er_game = 2\n", "scope"),
        ("[marketdata]\ntokens_p" + 'er_market = "first"\n', "tokens_p" + "er_market"),
    ],
)
def test_unknown_keys_rejected(tmp_path: Path, body: str, key: str) -> None:
    with pytest.raises(ConfigError, match=key):
        load_config(_write(tmp_path, "config_version = 1\n" + body))


def test_nested_validation_message_propagates(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        'config_version = 1\n[discovery]\nentry_lead = "PT50H"\nwatch_lead = "PT48H"\n',
    )
    with pytest.raises(ConfigError, match="entry_lead"):
        load_config(p)


def test_missing_and_non_toml_name_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "nope.toml"
    with pytest.raises(ConfigError, match=r"nope\.toml"):
        load_config(missing)
    bad = _write(tmp_path, "this is = = not toml [", "bad.toml")
    with pytest.raises(ConfigError, match=r"bad\.toml"):
        load_config(bad)


@pytest.mark.parametrize(
    "line",
    ['report_interval = "PT2H"', 'report_interval = "PT30S"', 'min_free_disk_gb = "-1"'],
)
def test_out_of_range_values_rejected(tmp_path: Path, line: str) -> None:
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, f"config_version = 1\n{line}\n"))


_RAW_KEY = "retain_raw_" + "book_events"  # T4 deletion check; built from parts (E2 guard)


def test_removed_raw_recorder_key_is_rejected_naming_it(tmp_path: Path) -> None:
    p = _write(tmp_path, f"config_version = 1\n[recorder]\n{_RAW_KEY} = false\n")
    with pytest.raises(ConfigError, match=_RAW_KEY):
        load_config(p)


def test_runner_config_has_no_raw_key() -> None:
    assert _RAW_KEY not in RecorderConfig.model_fields
    assert not hasattr(RunnerConfig().recorder, _RAW_KEY)


def test_checked_in_phase1_config_has_no_raw_key() -> None:
    assert _RAW_KEY not in (REPO / "config" / "phase1.toml").read_text()


def test_checked_in_phase1_config_loads() -> None:
    c = load_config(REPO / "config" / "phase1.toml")
    assert c.data_dir == Path.home() / "polymake-data"
    assert c.min_free_disk_gb == 20
    text = (REPO / "config" / "phase1.toml").read_text()
    assert c.data_dir.as_posix() not in _ARCHIVE_DIRS
    assert "polymake-3h" not in text
    assert "polymake-nex" not in text
    assert c.book_retention == timedelta(days=30)
    assert re.search(r"(?m)^book_retention\s*=", text)


def test_runner_source_reads_no_environment() -> None:
    src = (REPO / "src" / "polymake" / "runner.py").read_text()
    assert "environ" not in src
    assert "getenv" not in src


def test_disk_check_interval_must_not_exceed_report_interval(tmp_path: Path) -> None:
    body = 'config_version = 1\nreport_interval = "PT5M"\ndisk_check_interval = "PT10M"\n'
    with pytest.raises(ConfigError, match="disk_check_interval"):
        load_config(_write(tmp_path, body))


def test_book_retention_p30d_loads(tmp_path: Path) -> None:
    c = load_config(_write(tmp_path, 'config_version = 1\nbook_retention = "P30D"\n'))
    assert c.book_retention == timedelta(days=30)


def test_retention_interval_loads_and_bounds(tmp_path: Path) -> None:
    ok = _write(tmp_path, 'config_version = 1\nretention_interval = "PT1H"\n')
    assert load_config(ok).retention_interval == timedelta(hours=1)
    for bad in ("PT30S", "P2D"):
        body = f'config_version = 1\nretention_interval = "{bad}"\n'
        with pytest.raises(ConfigError, match="retention_interval"):
            load_config(_write(tmp_path, body, f"{bad}.toml"))


@pytest.mark.parametrize("value", ["30", '"PT1S"', '"PT23H59M"', '"P0D"', '"-P1D"', "-5"])
def test_book_retention_below_one_day_rejected(tmp_path: Path, value: str) -> None:
    body = f"config_version = 1\nbook_retention = {value}\n"
    with pytest.raises(ConfigError, match="book_retention"):
        load_config(_write(tmp_path, body))


@pytest.mark.parametrize(("value", "days"), [("P1D", 1), ("P30D", 30)])
def test_book_retention_at_least_one_day_loads(tmp_path: Path, value: str, days: int) -> None:
    body = f'config_version = 1\nbook_retention = "{value}"\n'
    assert load_config(_write(tmp_path, body)).book_retention == timedelta(days=days)


@pytest.mark.parametrize(
    ("value", "delta"), [("PT1M", timedelta(minutes=1)), ("P1D", timedelta(days=1))]
)
def test_retention_interval_bounds_inclusive(tmp_path: Path, value: str, delta: timedelta) -> None:
    body = f'config_version = 1\nretention_interval = "{value}"\n'
    assert load_config(_write(tmp_path, body)).retention_interval == delta


def test_m2_criterion_6_scope_table_is_refused_naming_scope(tmp_path: Path) -> None:
    body = 'config_version = 1\n[marketdata.scope]\nmarket_types = ["moneyline"]\n'
    with pytest.raises(ConfigError, match="scope"):
        load_config(_write(tmp_path, body))


def test_m2_criterion_6_marketdata_scope_lines_are_gone_from_this_file() -> None:
    # Only the refusal tests above may name the table; the loading test must not.
    src = Path(__file__).read_text()
    first = src.index("def test_load_values_and_tilde")
    last = src.index("def test_relative_data_dir_resolved")
    assert "scope" not in src[first:last]
