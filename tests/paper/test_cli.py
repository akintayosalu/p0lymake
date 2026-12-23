"""``polymake-paper status`` restores from a real (temporary) paper store, read-only."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from polymake.paper_cli import main
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import FixedClock
from tests.paper.scenario import Harness, config, market, seen, smart_set

TOML = """
config_version = 1
wallets_config = "{dir}/wallets.toml"
store_path = "{dir}/paper.sqlite"

[[followings]]
name = "f1"
rule = {{ definition_id = "follow", version = "1" }}
set = {{ definition_id = "sports_pnl", version = "1" }}
"""


async def _write_store(tmp: Path) -> None:
    h = Harness(config(tmp))
    await h.feed(market(), smart_set(), seen(1))
    store = await SqliteEventStore.open(tmp / "paper.sqlite", clock=FixedClock())
    try:
        await store.append_many(h.stored)
    finally:
        await store.close()


def _config(tmp: Path) -> Path:
    path = tmp / "paper.toml"
    path.write_text(TOML.format(dir=tmp))
    return path


def test_status_prints_the_restored_portfolio(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    asyncio.run(_write_store(tmp_path))
    before = (tmp_path / "paper.sqlite").stat().st_mtime_ns
    assert main(["status", "--config", str(_config(tmp_path))], clock=FixedClock()) == 0
    out = capsys.readouterr().out
    assert "== f1" in out and "open 1 / 25" in out and "risk: approved=1" in out
    assert "tokA" in out and "  soccer: 97.67 / 2,500.00" in out
    assert (tmp_path / "paper.sqlite").stat().st_mtime_ns == before


@pytest.mark.parametrize(
    ("argv", "setup", "code", "message"),
    [
        (["status"], "config", 1, "no paper store"),
        (["status"], "bad", 2, "config_version"),
        (["run"], "config", 2, "run is not implemented yet"),
    ],
)
def test_status_and_run_failures(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    setup: str,
    code: int,
    message: str,
) -> None:
    path = _config(tmp_path)
    if setup == "bad":
        path.write_text("config_version = 2\n")
    assert main([*argv, "--config", str(path)]) == code
    assert message in capsys.readouterr().err
