"""S3 criterion 10: marketdata/ imports only events, contracts and itself."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "polymake" / "marketdata"
FORBIDDEN = ("polymake.discovery", "polymake.store", "polymake.bus")
S3_FILES = ("config.py", "frames.py", "transport.py", "stats.py")


def _imported_modules(path: Path) -> list[str]:
    out: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                out.append("." * node.level + base)
            else:
                out.append(base)
                out.extend(f"{base}.{a.name}" for a in node.names)
    return out


def test_criterion_10_s3_modules_exist() -> None:
    for name in S3_FILES:
        assert (SRC / name).is_file(), name


@pytest.mark.parametrize("path", sorted(SRC.glob("*.py")), ids=lambda p: p.name)
def test_criterion_10_no_forbidden_imports(path: Path) -> None:
    for mod in _imported_modules(path):
        for bad in FORBIDDEN:
            assert not (mod == bad or mod.startswith(bad + ".")), f"{path.name} imports {mod}"
        # relative imports must not climb out of marketdata/
        assert not mod.startswith(".."), f"{path.name} uses parent-relative import {mod}"


@pytest.mark.parametrize("path", sorted(SRC.glob("*.py")), ids=lambda p: p.name)
def test_criterion_10_polymake_imports_limited_to_events_contracts_marketdata(path: Path) -> None:
    allowed = ("polymake.events", "polymake.contracts", "polymake.marketdata")
    for mod in _imported_modules(path):
        if mod == "polymake" or not mod.startswith("polymake."):
            continue
        assert mod.startswith(allowed), f"{path.name} imports {mod}"
