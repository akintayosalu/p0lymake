"""``explorer_rss`` on the golden stores: its checkpoints, and every route as the golden files."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from research import explorer_rss
from tests.conftest import FixedClock
from tests.explorer import golden


def _check(lines: list[dict[str, Any]], mode: str, routes: int) -> None:
    loaded, *rows, refreshed = lines
    assert loaded["checkpoint"] == "loaded" and loaded["public"] is (mode == "public")
    assert loaded["rss_mb"] > 0 and loaded["maxrss_mb"] > 0
    assert refreshed["checkpoint"] == "refreshed" and 1 <= refreshed["checks"] <= 3
    keys = {"refresh_s", "refresh_peak_mb", "rss_mb", "rss_unpinned_mb", "maxrss_mb"}
    assert keys <= refreshed.keys()
    assert len(rows) == routes
    for r in rows:
        assert r["checkpoint"] == "route" and r["ms"] >= 0
        text = (golden.GOLDEN_DIR / mode / f"{r['name']}.json").read_text("utf-8")
        stored: Any = json.loads(text)
        bad = isinstance(stored, dict) and cast(dict[str, Any], stored).get("status") == 400
        assert r["status"] == (400 if bad else 200), r


def _argv(stores: golden.Stores) -> list[str]:
    configs = ["--wallets-config", str(stores.wallets_toml), "--paper-config"]
    return [*configs, str(stores.paper_toml), "--routes", "--refresh"]


def test_local_run_prints_its_checkpoints_and_routes_answer_as_golden(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stores = golden.build(tmp_path)
    assert explorer_rss.main(_argv(stores), FixedClock(golden.NOW)) == 0
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    _check(lines, "local", len(explorer_rss.routes(golden.app(stores, public=False))))


def test_a_copy_runs_alone_in_isolated_public_mode(tmp_path: Path) -> None:
    """As on the server: a copy outside the repo, ``python -I``, no ``research`` or ``tests``."""
    stores = golden.build(tmp_path)
    script = tmp_path / "explorer_rss.py"
    shutil.copy(explorer_rss.__file__, script)
    run = [sys.executable, "-I", str(script), *_argv(stores), "--public"]
    done = subprocess.run(run, cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    lines = [json.loads(x) for x in done.stdout.splitlines()]
    _check(lines, "public", len(explorer_rss.routes(golden.app(stores, public=True))))
