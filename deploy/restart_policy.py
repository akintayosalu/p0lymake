"""Which services a deploy restarts, from the repo paths changed between two commits.

Reads changed paths (repo-relative, one per line) on stdin and prints the services to restart,
one per line; notes go to stderr. The explorer restarts on every deploy. The recorder and the
paper run restart only when a module their entry point imports (transitively, found by parsing
``src/``, imports inside functions included) changed, or a non-Python file beside one of them,
their server config or a shared path (``SHARED``). Units, the Caddyfile and sudoers are
installed by ``setup.sh`` as root, so a change to them is only reported.

Stdlib only: ``deploy.sh`` runs it with the system Python, before ``uv sync``.
Plan: docs/plans/strategies-explorer.md section 9.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath

EXPLORER = "polymake-explorer"
RECORDER = "polymake-recorder"
PAPER = "polymake-paper"
SERVICES = (EXPLORER, RECORDER, PAPER)

ENTRY = {RECORDER: "polymake.runner", PAPER: "polymake.paper_cli"}
CONFIGS = {
    RECORDER: ("config/server/recording.toml",),
    PAPER: ("config/server/paper.toml", "config/server/wallets.toml"),
}
SHARED = (
    "src/polymake/events/",
    "src/polymake/contracts/",
    "src/polymake/store/",
    "pyproject.toml",
    "uv.lock",
)
INSTALLED_BY_SETUP = ("deploy/systemd/", "deploy/sudoers.d/", "deploy/Caddyfile")


def _modules(src: Path) -> dict[str, PurePosixPath]:
    """Module name -> its file, relative to the repo (``src/polymake/...``)."""
    out: dict[str, PurePosixPath] = {}
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src)
        parts = rel.with_suffix("").parts
        name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        out[name] = PurePosixPath("src", *rel.parts)
    return out


def _imports(tree: ast.AST, module: str, is_package: bool) -> Iterator[str]:
    package = module if is_package else module.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = ".".join(parts[: len(parts) - node.level + 1])
                base = f"{base}.{node.module}" if node.module else base
            else:
                base = node.module or ""
            yield base
            yield from (f"{base}.{a.name}" for a in node.names)


def _with_parents(name: str) -> Iterator[str]:
    """``a.b.c`` -> ``a``, ``a.b``, ``a.b.c``: importing a module runs its packages' inits."""
    parts = name.split(".")
    for i in range(1, len(parts) + 1):
        yield ".".join(parts[:i])


def closure(src: Path, entry: str) -> set[PurePosixPath]:
    """The repo paths of every module ``entry`` imports, itself included."""
    modules = _modules(src)
    seen: set[str] = set()
    todo = [entry]
    while todo:
        name = todo.pop()
        for mod in _with_parents(name):
            if mod in seen or mod not in modules:
                continue
            seen.add(mod)
            path = src.parent / modules[mod]
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            todo.extend(_imports(tree, mod, path.name == "__init__.py"))
    return {modules[m] for m in seen}


def _touches(changed: PurePosixPath, files: set[PurePosixPath]) -> bool:
    if changed in files:
        return True
    # a non-Python file (data, templates) beside a module in the closure
    return changed.suffix != ".py" and any(changed.parent == f.parent for f in files)


def to_restart(changed: Iterable[str], src: Path) -> list[str]:
    paths = [PurePosixPath(c.strip()) for c in changed if c.strip()]
    texts = [p.as_posix() for p in paths]
    if any(t.startswith(SHARED) for t in texts):
        return list(SERVICES)
    out = [EXPLORER]
    for service, entry in ENTRY.items():
        files = closure(src, entry)
        if any(t in CONFIGS[service] for t in texts) or any(_touches(p, files) for p in paths):
            out.append(service)
    return out


def setup_changes(changed: Iterable[str]) -> list[str]:
    return [c.strip() for c in changed if c.strip().startswith(INSTALLED_BY_SETUP)]


def main() -> int:
    changed = sys.stdin.read().splitlines()
    src = Path(__file__).resolve().parents[1] / "src"
    for path in setup_changes(changed):
        print(f"note: {path} changed: rerun setup.sh from the root-owned clone", file=sys.stderr)
    print("\n".join(to_restart(changed, src)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
