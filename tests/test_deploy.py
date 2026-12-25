"""Offline checks of ``deploy/``: the restart policy, the CI verdict, the server configs the units
name, the units setup installs, and the shell scripts' syntax. ``systemd-analyze verify`` and
``caddy validate`` need the server."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from polymake import paper_config as paper
from polymake import runner, wallets_cli

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"
SCRIPTS = sorted(DEPLOY.glob("*.sh"))
NONE: set[str] = set()


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, DEPLOY / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def policy() -> ModuleType:
    return _script("restart_policy")


def _runs(*runs: tuple[str, str | None], total: int | None = None) -> str:
    items = [{"status": s, "conclusion": c} for s, c in runs]
    return json.dumps({"total_count": len(items) if total is None else total, "check_runs": items})


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (_runs(("completed", "success"), ("completed", "success")), "success"),
        (_runs(("completed", "success"), ("completed", "failure")), "failure"),
        (_runs(("completed", "skipped")), "failure"),
        (_runs(("completed", "success"), ("completed", "neutral")), "failure"),
        (_runs(("completed", "success"), ("completed", "cancelled")), "pending"),
        (_runs(("completed", "success"), ("in_progress", None)), "pending"),
        (_runs(), "pending"),
        (_runs(("completed", "success"), total=2), "pending"),
        ("not json", "pending"),
        ('{"message": "Not Found"}', "pending"),
    ],
)
def test_ci_verdict(body: str, expected: str) -> None:
    assert _script("ci_status").verdict(body) == expected


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (["docs/runbook-server.md", "tests/paper/test_run.py"], NONE),
        (["src/polymake/explorer/public.py", "src/polymake/explorer/static/index.html"], NONE),
        (["deploy/systemd/polymake-paper.service"], NONE),
        (["src/polymake/runner.py"], {"polymake-recorder"}),
        (["config/server/recording.toml"], {"polymake-recorder"}),
        (["src/polymake/paper_run.py"], {"polymake-paper"}),
        (["src/polymake/signals/engine.py"], {"polymake-paper"}),
        (["config/server/wallets.toml"], {"polymake-paper"}),
        (["src/polymake/marketdata/service.py"], {"polymake-recorder", "polymake-paper"}),
        (["src/polymake/events/book.py"], {"polymake-recorder", "polymake-paper"}),
        (["src/polymake/store/sqlite.py"], {"polymake-recorder", "polymake-paper"}),
        (["uv.lock"], {"polymake-recorder", "polymake-paper"}),
        (["pyproject.toml"], {"polymake-recorder", "polymake-paper"}),
    ],
)
def test_restart_policy_on_the_repo(
    policy: ModuleType, changed: list[str], expected: set[str]
) -> None:
    assert set(policy.to_restart(changed, REPO / "src")) == {"polymake-explorer", *expected}


def test_closure_follows_relative_and_lazy_imports_and_data_files(
    policy: ModuleType, tmp_path: Path
) -> None:
    pkg = tmp_path / "src" / "polymake"
    for rel, text in {
        "__init__.py": "",
        "runner.py": "from .a import x\n",
        "a/__init__.py": "",
        "a/x.py": "def f():\n    from ..b import y\n",
        "b/__init__.py": "",
        "b/y.py": "",
        "b/table.json": "{}",
        "c/z.py": "",
        "c/data.json": "{}",
        "paper_cli.py": "",
    }.items():
        (pkg / rel).parent.mkdir(parents=True, exist_ok=True)
        (pkg / rel).write_text(text)
    src = tmp_path / "src"
    for path, restarts in [
        ("src/polymake/b/y.py", True),
        ("src/polymake/b/table.json", True),
        ("src/polymake/__init__.py", True),
        ("src/polymake/c/z.py", False),
        ("src/polymake/c/data.json", False),
    ]:
        assert ("polymake-recorder" in policy.to_restart([path], src)) is restarts, path
    notes = policy.setup_changes(["deploy/Caddyfile", "deploy/deploy.sh", ""])
    assert notes == ["deploy/Caddyfile"]


def _load(loader: Callable[[Path], Any], name: str) -> Any:
    return loader(REPO / "config" / "server" / name)


def test_server_configs_load_with_server_paths() -> None:
    rec = _load(runner.load_config, "recording.toml")
    wallets = _load(wallets_cli.load_config, "wallets.toml")
    data = Path("/srv/polymake/data")
    assert rec.data_dir == data / "recording"
    assert wallets.recording_store_path == rec.data_dir / "events.sqlite"
    assert wallets.store_path.parent == data / "wallets"


def test_server_paper_config_loads() -> None:
    cfg = _load(paper.load_config, "paper.toml")
    assert cfg.store_path.parent == Path("/srv/polymake/data/paper")
    assert cfg.wallets_config == Path("/srv/polymake/app/config/server/wallets.toml")
    assert cfg.book_retention == timedelta(days=7)


def test_units_name_files_that_exist_in_the_repo() -> None:
    units = sorted((DEPLOY / "systemd").glob("polymake-*"))
    assert units
    named: set[str] = set()
    for unit in units:
        named |= set(re.findall(r"/srv/polymake/app/(\S+)", unit.read_text()))
    assert named
    missing = sorted(n for n in named if not n.startswith(".venv/") and not (REPO / n).exists())
    assert missing == []


def test_setup_installs_every_unit_by_name() -> None:
    match = re.search(r"^UNITS=\(\n(.*?)^\)", (DEPLOY / "setup.sh").read_text(), re.M | re.S)
    assert match is not None
    listed = sorted(match.group(1).split())
    assert listed == sorted(p.name for p in (DEPLOY / "systemd").iterdir())


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_scripts_parse(script: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash")
    subprocess.run([bash, "-n", str(script)], check=True)


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
def test_scripts_pass_shellcheck() -> None:
    subprocess.run(["shellcheck", *map(str, SCRIPTS)], check=True)
