"""RN1: runner config and loader. Plan: docs/plans/phase1-runner.md step RN1.

Everything runs under ``tmp_path``; the real ``~/polymake-data`` is never touched.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from polymake.discovery.config import DiscoveryConfig
from polymake.marketdata.config import MarketDataConfig
from polymake.runner import ConfigError, RunnerConfig, load_config
from polymake.store.recorder import RecorderConfig

REPO = Path(__file__).resolve().parents[2]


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
        'config_version = 1\ndata_dir = "/Volumes/Ext/pm"\n'
        '[discovery]\npoll_interval = "PT2H"\n'
        "[marketdata.scope]\ntop_n_per_game = 2\n"
        "[recorder]\nretain_raw_book_events = false\n",
    )
    c = load_config(p)
    assert c.data_dir == Path("/Volumes/Ext/pm")
    assert c.discovery.poll_interval == timedelta(hours=2)
    assert c.marketdata.scope.top_n_per_game == 2
    assert c.recorder.retain_raw_book_events is False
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


def test_checked_in_phase1_config_loads() -> None:
    c = load_config(REPO / "config" / "phase1.toml")
    assert c.data_dir == Path.home() / "polymake-data"
    assert c.min_free_disk_gb == 20
    assert c.recorder.retain_raw_book_events is True


def test_runner_source_reads_no_environment() -> None:
    src = (REPO / "src" / "polymake" / "runner.py").read_text()
    assert "environ" not in src
    assert "getenv" not in src


def test_disk_check_interval_must_not_exceed_report_interval(tmp_path: Path) -> None:
    body = 'config_version = 1\nreport_interval = "PT5M"\ndisk_check_interval = "PT10M"\n'
    with pytest.raises(ConfigError, match="disk_check_interval"):
        load_config(_write(tmp_path, body))
