"""T4 criterion 3: scripts/bench_book_store.py runs offline and reports throughput."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "bench_book_store.py"


def run(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_script_exists() -> None:
    assert SCRIPT.is_file()


def test_small_run_exits_zero_and_prints_rows_per_s(tmp_path: Path) -> None:
    done = run(["--deltas", "2000"], tmp_path)
    assert done.returncode == 0, done.stderr
    m = re.search(r"rows_per_s=(\d+(?:\.\d+)?)", done.stdout)
    assert m is not None, done.stdout
    assert float(m.group(1)) > 0


def test_script_does_not_write_outside_its_temp_store(tmp_path: Path) -> None:
    done = run(["--deltas", "200", "--dir", str(tmp_path)], tmp_path)
    assert done.returncode == 0, done.stderr
    assert list(tmp_path.iterdir()) == []


def test_script_has_no_network_imports() -> None:
    text = SCRIPT.read_text()
    for banned in ("httpx", "websockets", "requests", "aiohttp", "urllib.request"):
        assert banned not in text
