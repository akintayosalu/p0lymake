"""Architecture guards (plan S18): static AST and text scan of src/polymake.

Each rule is a small function taking a source root, so it can be pointed at a
synthetic tree in tmp_path. Source text is read only; the environment never is.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
ROOT_PKG = "polymake"

SHARED = frozenset({"events", "contracts"})
NETWORK_ALLOWED = frozenset({"discovery", "wallets", "marketdata", "execution"})
NETWORK_MODULES = (
    "httpx",
    "websockets",
    "socket",
    "urllib.request",
    "aiohttp",
    "requests",
    "urllib3",
    "http.client",
    "ssl",
    "websocket",
    "grpc",
    "py_clob_client",
)
# Raw asyncio connection helpers (flagged when reached through the asyncio module).
ASYNCIO_NET_FUNCS = frozenset(
    {"open_connection", "start_server", "open_unix_connection", "start_unix_server"}
)
# Loop/transport factories, flagged as attribute calls on any object.
ANY_OBJECT_NET_METHODS = frozenset(
    {
        "create_connection",
        "create_server",
        "create_datagram_endpoint",
        "create_unix_connection",
        "create_unix_server",
        "sock_connect",
    }
)

# Built from parts so this file never contains the literal (CLAUDE.md hard rule 1).
LIVE_NEEDLE = "POLYMAKE" + "_" + "LIVE"
FEED_STATUS = "feed" + "." + "status"

Violation = str


# ---------------------------------------------------------------- helpers


def py_files(root: Path) -> list[Path]:
    return sorted((root / ROOT_PKG).rglob("*.py"))


def rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def top_package(path: Path, root: Path) -> str | None:
    """First package under polymake (e.g. 'bus'), or None for polymake/*.py."""
    parts = path.relative_to(root / ROOT_PKG).parts
    return parts[0] if len(parts) > 1 else None


def module_name(path: Path, root: Path) -> str:
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def imported_modules(path: Path, root: Path) -> Iterator[tuple[int, str]]:
    """Yield (lineno, absolute module) for every import, incl. TYPE_CHECKING."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    is_pkg = path.name == "__init__.py"
    current = module_name(path, root)
    for node in ast.walk(tree):
        dyn = dynamic_import_name(node)
        if dyn is not None and isinstance(node, ast.Call):
            yield node.lineno, dyn
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                pkg_parts = current.split(".")
                if not is_pkg:
                    pkg_parts = pkg_parts[:-1]
                drop = node.level - 1
                if drop:
                    pkg_parts = pkg_parts[:-drop]
                base = ".".join(pkg_parts + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            yield node.lineno, base
            # `from polymake import bus` imports the submodule polymake.bus.
            for alias in node.names:
                if alias.name != "*":
                    yield node.lineno, f"{base}.{alias.name}"


def dynamic_import_name(node: ast.AST) -> str | None:
    """String first arg of import_module(...), importlib.import_module(...), __import__(...)."""
    if not isinstance(node, ast.Call) or not node.args:
        return None
    func = node.func
    if isinstance(func, ast.Attribute):
        name = func.attr
    elif isinstance(func, ast.Name):
        name = func.id
    else:
        return None
    if name not in ("import_module", "__import__"):
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


def text_files(root: Path, extra_root: Path | None = None) -> list[Path]:
    """Every text file (any extension) under root; optionally scripts/, deploy/, config/,
    .github/ and pyproject.toml.

    Binary files (NUL byte or non-UTF-8) and __pycache__ are skipped.
    """
    candidates: list[Path] = [p for p in root.rglob("*") if p.is_file()]
    if extra_root is not None:
        for d in ("scripts", "deploy", "config", ".github"):
            base = extra_root / d
            if base.is_dir():
                candidates += [p for p in base.rglob("*") if p.is_file()]
        pyproject = extra_root / "pyproject.toml"
        if pyproject.is_file():
            candidates.append(pyproject)
    out: list[Path] = []
    for p in sorted(set(candidates)):
        if "__pycache__" in p.parts:
            continue
        data = p.read_bytes()
        if b"\0" in data:
            continue
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        out.append(p)
    return out


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def all_packages(root: Path) -> frozenset[str]:
    pkgs = {top_package(p, root) for p in py_files(root)}
    return frozenset(p for p in pkgs if p is not None)


def fold_str(node: ast.AST) -> str | None:
    """Fold str constants joined by `+`; None if any operand is not a str constant."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = fold_str(node.left), fold_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def polymake_target(module: str) -> str | None:
    """Second segment of a polymake.<x>... module, else None."""
    parts = module.split(".")
    if parts[0] == ROOT_PKG and len(parts) > 1:
        return parts[1]
    return None


# ---------------------------------------------------------------- rules


def check_imports(root: Path, only: frozenset[str] | None = None) -> list[Violation]:
    """Rules 1-3 (hard rule 4). `only` restricts to the given source packages."""
    out: list[Violation] = []
    for path in py_files(root):
        pkg = top_package(path, root)
        # Top-level polymake/*.py modules are exempt on purpose: they are the future
        # composition root (wiring components together), so cross-imports are legitimate.
        if pkg is None or (only is not None and pkg not in only):
            continue
        if pkg == "events":
            allowed = frozenset({"events"})
            rule = "S18.1 events/ may import only polymake.events"
        elif pkg == "contracts":
            allowed = frozenset({"events", "contracts"})
            rule = "S18.2 contracts/ may import only polymake.events and polymake.contracts"
        else:
            allowed = SHARED | {pkg}
            rule = (
                f"S18.3 {pkg}/ may import only polymake.events, polymake.contracts "
                f"and polymake.{pkg} (hard rule 4)"
            )
        seen: set[tuple[int, str]] = set()
        for lineno, mod in imported_modules(path, root):
            target = polymake_target(mod)
            if target is not None and target not in allowed and (lineno, target) not in seen:
                seen.add((lineno, target))
                out.append(f"{rel(path, root)}:{lineno}: imports {mod}; violates {rule}")
    return out


def place_order_uses(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Yield (lineno, description) for every AST-level use of the name place_order."""
    name = "place_order"
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            yield node.lineno, "defines place_order"
        elif isinstance(node, ast.Attribute) and node.attr == name:
            yield node.lineno, "uses attribute place_order"
        elif isinstance(node, ast.Name) and node.id == name:
            yield node.lineno, "uses name place_order"
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if name in (alias.name, alias.asname) or alias.name.endswith("." + name):
                    yield node.lineno, "imports place_order"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("setattr", "getattr", "hasattr", "delattr")
            and len(node.args) >= 2
            and fold_str(node.args[1]) == name
        ):
            yield node.lineno, f"{node.func.id}() with string place_order"
        elif (
            isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Name) and node.func.id == "methodcaller")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "methodcaller")
            )
            and len(node.args) >= 1
            and fold_str(node.args[0]) == name
        ):
            yield node.lineno, "methodcaller() with string place_order"


def check_place_order(root: Path) -> list[Violation]:
    """Rule 4 (hard rule 5): outside execution/ and contracts/venue.py, any use of
    place_order fails (AST only; comments and docstrings are fine)."""
    out: list[Violation] = []
    for path in py_files(root):
        r = path.relative_to(root / ROOT_PKG).as_posix()
        if r == "contracts/venue.py" or r.startswith("execution/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, what in sorted(set(place_order_uses(tree))):
            out.append(
                f"{rel(path, root)}:{lineno}: {what}; "
                "violates S18.4 (hard rule 5: only contracts/venue.py and execution/)"
            )
    return out


def check_live_flag(root: Path, extra_root: Path | None = None) -> list[Violation]:
    """Rule 5 (hard rule 1): the live-mode variable name appears only under execution/.

    Scans every text file under root (plus scripts/, .github/, pyproject.toml of
    extra_root); for .py files also folds string constants and `+` chains via the AST.
    """
    out: list[Violation] = []
    msg = "mentions the live-mode variable; violates S18.5 (hard rule 1: only under execution/)"
    for path in text_files(root, extra_root):
        if path.is_relative_to(root) and path.relative_to(root).parts[:2] == (
            ROOT_PKG,
            "execution",
        ):
            continue
        text = read_text(path)
        shown = rel(path, root) if path.is_relative_to(root) else rel(path, extra_root or root)
        hits: set[int] = {n for n, line in enumerate(text.splitlines(), 1) if LIVE_NEEDLE in line}
        if path.suffix == ".py":
            for node in ast.walk(ast.parse(text, filename=str(path))):
                folded = fold_str(node)
                if folded is not None and LIVE_NEEDLE in folded:
                    hits.add(getattr(node, "lineno", 0))
        out.extend(f"{shown}:{n}: {msg}" for n in sorted(hits))
    return out


def check_live_flag_repo(root: Path) -> list[Violation]:
    return check_live_flag(root, root.parent)


def check_network_imports(root: Path) -> list[Violation]:
    """Rule 6: network libraries imported only under allowed packages."""
    out: list[Violation] = []
    for path in py_files(root):
        if top_package(path, root) in NETWORK_ALLOWED:
            continue
        seen: set[int] = set()
        for lineno, mod in imported_modules(path, root):
            for net in NETWORK_MODULES:
                if (mod == net or mod.startswith(net + ".")) and lineno not in seen:
                    seen.add(lineno)
                    out.append(
                        f"{rel(path, root)}:{lineno}: imports {mod}; violates S18.6 "
                        "(network libs only in discovery/, wallets/, marketdata/, execution/)"
                    )
    return out


def _attr_root(node: ast.expr) -> str | None:
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def network_call_uses(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Yield (lineno, description) for raw connection calls (rule 6, hard rule 3)."""
    aliases = {"asyncio"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases |= {a.asname or a.name for a in node.names if a.name.split(".")[0] == "asyncio"}
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "asyncio":
            aliases |= {a.asname or a.name for a in node.names if a.name not in ASYNCIO_NET_FUNCS}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "asyncio":
            for alias in node.names:
                if alias.name in ASYNCIO_NET_FUNCS:
                    yield node.lineno, f"imports asyncio.{alias.name}"
        elif isinstance(node, ast.Attribute):
            if node.attr in ASYNCIO_NET_FUNCS and _attr_root(node) in aliases:
                yield node.lineno, f"uses asyncio {node.attr}"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ANY_OBJECT_NET_METHODS
        ):
            yield node.lineno, f"calls .{node.func.attr}()"


def check_network_calls(root: Path) -> list[Violation]:
    """Rule 6 (calls): raw asyncio/loop connection calls only under allowed packages."""
    out: list[Violation] = []
    for path in py_files(root):
        if top_package(path, root) in NETWORK_ALLOWED:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, what in sorted(set(network_call_uses(tree))):
            out.append(
                f"{rel(path, root)}:{lineno}: {what}; violates S18.6 "
                "(network calls only in discovery/, wallets/, marketdata/, execution/)"
            )
    return out


def check_feed_status(root: Path) -> list[Violation]:
    """Rule 7: the feed-status type string appears only in events/registry.py and events/feed.py."""
    out: list[Violation] = []
    for path in text_files(root):
        if rel(path, root) in (
            f"{ROOT_PKG}/events/registry.py",
            f"{ROOT_PKG}/events/feed.py",
        ):
            continue
        for lineno, line in enumerate(read_text(path).splitlines(), 1):
            if FEED_STATUS in line:
                out.append(
                    f"{rel(path, root)}:{lineno}: contains {FEED_STATUS!r}; violates S18.7 "
                    "(only events/registry.py and events/feed.py)"
                )
    return out


# ---------------------------------------------------------------- real tree


def test_scan_finds_expected_tree() -> None:
    files = py_files(SRC_ROOT)
    assert len(files) >= 15, f"scan found only {len(files)} files under {SRC_ROOT}"
    found = {top_package(f, SRC_ROOT) for f in files}
    for pkg in ("events", "contracts", "bus", "store"):
        assert pkg in found, f"package {pkg} not found under {SRC_ROOT / ROOT_PKG}"


@pytest.mark.parametrize(
    ("name", "only"),
    [
        ("S18.1 events", frozenset({"events"})),
        ("S18.2 contracts", frozenset({"contracts"})),
        ("S18.3 every other package", all_packages(SRC_ROOT) - SHARED),
    ],
)
def test_import_rules(name: str, only: frozenset[str]) -> None:
    assert only, name
    assert check_imports(SRC_ROOT, only) == [], name


def test_import_rules_whole_tree() -> None:
    assert check_imports(SRC_ROOT, None) == []


@pytest.mark.parametrize(
    "check",
    [
        check_place_order,
        check_live_flag_repo,
        check_network_imports,
        check_network_calls,
        check_feed_status,
    ],
    ids=[
        "S18.4-place_order",
        "S18.5-live_flag",
        "S18.6-network",
        "S18.6-network-calls",
        "S18.7-feed_status",
    ],
)
def test_source_rules(check: Callable[[Path], list[Violation]]) -> None:
    assert check(SRC_ROOT) == []


# ---------------------------------------------------------------- negative tests


def write(root: Path, relpath: str, text: str) -> None:
    p = root / ROOT_PKG / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_neg_events_importing_bus(tmp_path: Path) -> None:
    write(tmp_path, "events/a.py", "from polymake.bus import x\n")
    v = check_imports(tmp_path, frozenset({"events"}))
    assert len(v) == 1 and "events/a.py:1" in v[0] and "S18.1" in v[0]


def test_neg_contracts_relative_import_of_component(tmp_path: Path) -> None:
    write(tmp_path, "contracts/a.py", "from .. import bus\n")
    write(tmp_path, "contracts/ok.py", "from ..events import base\nfrom . import ok2\n")
    v = check_imports(tmp_path, frozenset({"contracts"}))
    assert len(v) == 1 and "contracts/a.py:1" in v[0] and "S18.2" in v[0]


def test_neg_component_cross_import_incl_type_checking(tmp_path: Path) -> None:
    write(
        tmp_path,
        "risk/a.py",
        "from typing import TYPE_CHECKING\n"
        "import polymake.events.base\n"
        "if TYPE_CHECKING:\n"
        "    import polymake.execution.oms\n",
    )
    write(tmp_path, "risk/ok.py", "from polymake.risk import a\nimport os\n")
    v = check_imports(tmp_path, None)
    assert len(v) == 1 and "risk/a.py:4" in v[0] and "S18.3" in v[0]


def test_neg_relative_import_resolution_in_init(tmp_path: Path) -> None:
    write(tmp_path, "store/__init__.py", "from .sub import x\nfrom ..bus import y\n")
    v = check_imports(tmp_path, None)
    assert len(v) == 1 and "store/__init__.py:2" in v[0]


def test_neg_place_order_defined_in_bus(tmp_path: Path) -> None:
    write(tmp_path, "bus/a.py", "class C:\n    async def place_order(self): ...\n")
    write(tmp_path, "execution/ok.py", "def place_order(): ...\n")
    write(tmp_path, "contracts/venue.py", "def place_order(): ...\n")
    v = check_place_order(tmp_path)
    assert len(v) == 1 and "bus/a.py:2" in v[0] and "S18.4" in v[0]


def test_neg_place_order_call_in_strategy(tmp_path: Path) -> None:
    write(tmp_path, "strategy/a.py", "async def f(venue, req):\n    await venue.place_order(req)\n")
    v = check_place_order(tmp_path)
    assert len(v) == 1 and "strategy/a.py:2" in v[0] and "S18.4" in v[0]


def test_neg_place_order_attribute_assignment(tmp_path: Path) -> None:
    src = "class C:\n    def __init__(self, f):\n        self.place_order = f\n"
    write(tmp_path, "risk/a.py", src)
    v = check_place_order(tmp_path)
    assert len(v) == 1 and "risk/a.py:3" in v[0] and "S18.4" in v[0]


def test_neg_place_order_name_use(tmp_path: Path) -> None:
    write(tmp_path, "risk/a.py", "place_order = 1\nprint(place_order)\n")
    v = check_place_order(tmp_path)
    assert len(v) == 2 and "risk/a.py:1" in v[0] and "risk/a.py:2" in v[1]


def test_neg_place_order_setattr_getattr_string(tmp_path: Path) -> None:
    write(tmp_path, "wallets/a.py", 'setattr(o, "place_order", f)\ng = getattr(o, "place_order")\n')
    v = check_place_order(tmp_path)
    assert len(v) == 2 and "wallets/a.py:1" in v[0] and "wallets/a.py:2" in v[1]
    assert all("S18.4" in x for x in v)


def test_neg_place_order_folded_string_names(tmp_path: Path) -> None:
    write(
        tmp_path,
        "wallets/a.py",
        'setattr(o, "place_" + "order", f)\ng = getattr(o, "pla" + "ce_" + "order")\n',
    )
    v = check_place_order(tmp_path)
    assert len(v) == 2 and "wallets/a.py:1" in v[0] and "wallets/a.py:2" in v[1]


@pytest.mark.parametrize(
    "src",
    [
        'import operator\nf = operator.methodcaller("place_order")\n',
        'from operator import methodcaller\nf = methodcaller("place_" + "order", 1)\n',
    ],
)
def test_neg_place_order_methodcaller(tmp_path: Path, src: str) -> None:
    write(tmp_path, "wallets/a.py", src)
    v = check_place_order(tmp_path)
    assert v and all("wallets/a.py:" in x and "S18.4" in x for x in v)


def test_pos_methodcaller_other_name_ok(tmp_path: Path) -> None:
    write(tmp_path, "wallets/a.py", 'import operator\nf = operator.methodcaller("cancel")\n')
    assert check_place_order(tmp_path) == []


def test_neg_place_order_import_binding(tmp_path: Path) -> None:
    write(tmp_path, "risk/a.py", "from polymake.execution.x import place_order\n")
    v = check_place_order(tmp_path)
    assert len(v) == 1 and "risk/a.py:1" in v[0] and "S18.4" in v[0]


def test_neg_place_order_defined_in_backtest(tmp_path: Path) -> None:
    write(tmp_path, "backtest/a.py", "class V:\n    async def place_order(self): ...\n")
    v = check_place_order(tmp_path)
    assert len(v) == 1 and "backtest/a.py:2" in v[0] and "S18.4" in v[0]


def test_pos_place_order_allowed_locations_and_text(tmp_path: Path) -> None:
    write(
        tmp_path,
        "execution/venues/simulated.py",
        "class S:\n    async def place_order(self, r): ...\n"
        "    async def go(self, r):\n        await self.place_order(r)\n",
    )
    write(tmp_path, "contracts/venue.py", "class V:\n    async def place_order(self, r): ...\n")
    write(
        tmp_path,
        "strategy/doc.py",
        '"""Mentions place_order."""\n# place_order in a comment\nx = "place_order"\n',
    )
    assert check_place_order(tmp_path) == []


def test_neg_live_flag_outside_execution(tmp_path: Path) -> None:
    write(tmp_path, "bus/a.py", f"X = '{LIVE_NEEDLE}'\n")
    write(tmp_path, "execution/ok.py", f"X = '{LIVE_NEEDLE}'\n")
    v = check_live_flag(tmp_path)
    assert len(v) == 1 and "bus/a.py:1" in v[0] and "S18.5" in v[0]


def test_neg_network_import_outside_allowed(tmp_path: Path) -> None:
    write(
        tmp_path,
        "strategy/a.py",
        "import httpx\nfrom urllib import request\nimport urllib.request\n"
        "from httpx import Client\n",
    )
    write(tmp_path, "strategy/b.py", "import urllib.parse\n")
    write(tmp_path, "marketdata/ok.py", "import websockets\nimport socket\n")
    v = check_network_imports(tmp_path)
    assert len(v) == 4, v  # one per line, deduped (`from httpx import Client` yields 2 modules)
    assert all("strategy/a.py" in m and "S18.6" in m for m in v)
    assert any("strategy/a.py:2:" in m for m in v)


def test_neg_feed_status_outside_registry(tmp_path: Path) -> None:
    write(tmp_path, "events/registry.py", f"R = '{FEED_STATUS}'\n")
    write(tmp_path, "events/feed.py", f"R = '{FEED_STATUS}'\n")
    write(tmp_path, "events/other.py", f"R = '{FEED_STATUS}'\n")
    v = check_feed_status(tmp_path)
    assert len(v) == 1 and "events/other.py:1" in v[0] and "S18.7" in v[0]


def test_neg_new_package_is_covered_by_s18_3(tmp_path: Path) -> None:
    write(tmp_path, "runtime/a.py", "from polymake.execution import oms\n")
    write(tmp_path, "top.py", "from polymake.execution import oms\n")  # top-level: exempt
    v = check_imports(tmp_path, None)
    assert len(v) == 1 and all("runtime/a.py:1" in m and "S18.3" in m for m in v), v
    assert all_packages(tmp_path) == {"runtime"}


def test_neg_dynamic_imports(tmp_path: Path) -> None:
    write(
        tmp_path,
        "strategy/a.py",
        "import importlib\n"
        "from importlib import import_module\n"
        "importlib.import_module('polymake.execution.oms')\n"
        "import_module('polymake.bus')\n"
        "__import__('polymake.risk')\n"
        "import_module(name)\n"
        "import_module('polymake.strategy.ok')\n",
    )
    v = check_imports(tmp_path, None)
    assert sorted(m.split(":")[1] for m in v) == ["3", "4", "5"], v


def test_neg_live_flag_split_implicit_concatenation(tmp_path: Path) -> None:
    write(tmp_path, "bus/a.py", f'X = ("{LIVE_NEEDLE[:8]}"\n     "{LIVE_NEEDLE[8:]}")\n')
    v = check_live_flag(tmp_path)
    assert len(v) == 1 and "bus/a.py:1" in v[0] and "S18.5" in v[0], v


def test_neg_live_flag_plus_concatenation(tmp_path: Path) -> None:
    write(
        tmp_path,
        "bus/a.py",
        f'X = "{LIVE_NEEDLE[:5]}" + "{LIVE_NEEDLE[5:9]}" + "{LIVE_NEEDLE[9:]}"\n',
    )
    write(tmp_path, "bus/ok.py", 'X = "POLY" + "MAKE"\n')
    v = check_live_flag(tmp_path)
    assert len(v) == 1 and "bus/a.py:1" in v[0], v


def test_neg_live_flag_in_yaml_under_src(tmp_path: Path) -> None:
    write(tmp_path, "bus/ci.yaml", f"env:\n  {LIVE_NEEDLE}: '1'\n")
    write(tmp_path, "execution/ci.yaml", f"env:\n  {LIVE_NEEDLE}: '1'\n")
    write(tmp_path, "bus/blob.bin", "\x00" + LIVE_NEEDLE)
    v = check_live_flag(tmp_path)
    assert len(v) == 1 and "bus/ci.yaml:2" in v[0], v


def test_neg_live_flag_in_scripts_and_pyproject(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / ROOT_PKG).mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run.sh").write_text(f"export {LIVE_NEEDLE}=1\n", encoding="utf-8")
    (repo / "deploy" / "systemd").mkdir(parents=True)
    unit = repo / "deploy" / "systemd" / "x.service"
    unit.write_text(f"[Service]\nEnvironment={LIVE_NEEDLE}=1\n", encoding="utf-8")
    (repo / "config" / "server").mkdir(parents=True)
    (repo / "config" / "server" / "x.toml").write_text(f"# {LIVE_NEEDLE}\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(f"# {LIVE_NEEDLE}\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "n.md").write_text(LIVE_NEEDLE, encoding="utf-8")
    v = check_live_flag(repo / "src", repo)
    assert len(v) == 4, v


def test_neg_feed_status_in_yaml_under_src(tmp_path: Path) -> None:
    write(tmp_path, "bus/x.yaml", f"t: {FEED_STATUS}\n")
    v = check_feed_status(tmp_path)
    assert len(v) == 1 and "bus/x.yaml:1" in v[0] and "S18.7" in v[0], v


# ---------------------------------------------------------------- S18.6 extended (6A)


@pytest.mark.parametrize(
    "line",
    [
        "import aiohttp",
        "from aiohttp import ClientSession",
        "import requests",
        "import urllib3",
        "import http.client",
        "from http import client",
        "from http.client import HTTPSConnection",
        "import ssl",
        "import websocket",
        "import grpc",
        "import grpc.aio",
        "from grpc import aio",
        "import py_clob_client",
        "from py_clob_client.client import ClobClient",
    ],
)
def test_neg_extended_network_modules(tmp_path: Path, line: str) -> None:
    write(tmp_path, "strategy/a.py", line + "\n")
    write(tmp_path, "strategy/ok.py", "import http\nimport http.server\nimport urllib.parse\n")
    v = check_network_imports(tmp_path)
    assert v and all("strategy/a.py:1" in m and "S18.6" in m for m in v), v


def test_pos_extended_network_modules_in_marketdata(tmp_path: Path) -> None:
    write(
        tmp_path,
        "marketdata/a.py",
        "import aiohttp\nimport requests\nimport urllib3\nimport http.client\n"
        "from http import client\nimport ssl\nimport websocket\nimport grpc.aio\n"
        "import py_clob_client\n",
    )
    assert check_network_imports(tmp_path) == []


@pytest.mark.parametrize(
    "src",
    [
        "import asyncio\nasync def f():\n    await asyncio.open_connection('h', 1)\n",
        "import asyncio\nasync def f(cb):\n    await asyncio.start_server(cb, 'h', 1)\n",
        "import asyncio\nasync def f():\n    await asyncio.open_unix_connection('p')\n",
        "import asyncio\nasync def f(cb):\n    await asyncio.start_unix_server(cb, 'p')\n",
        "import asyncio as aio\nasync def f():\n    await aio.open_connection('h', 1)\n",
        "import asyncio\nasync def f():\n    await asyncio.streams.open_connection('h', 1)\n",
        "import asyncio\nasync def f(loop, p):\n    await loop.create_connection(p, 'h', 1)\n",
        "async def f(loop, p):\n    await loop.create_server(p, 'h', 1)\n",
        "async def f(self, p):\n    await self._loop.create_datagram_endpoint(p)\n",
        "async def f(loop, p):\n    await loop.create_unix_connection(p, 'x')\n",
        "async def f(loop, p):\n    await loop.create_unix_server(p, 'x')\n",
        "async def f(loop, s):\n    await loop.sock_connect(s, ('h', 1))\n",
        "from asyncio import open_connection\n",
        "from asyncio import start_server as s\n",
        "from asyncio.streams import open_connection\n",
    ],
)
def test_neg_network_calls_outside_allowed(tmp_path: Path, src: str) -> None:
    write(tmp_path, "strategy/a.py", src)
    v = check_network_calls(tmp_path)
    assert v and all("strategy/a.py:" in m and "S18.6" in m for m in v), v


def test_neg_network_calls_ignores_harmless_code(tmp_path: Path) -> None:
    write(
        tmp_path,
        "strategy/a.py",
        "import asyncio\nasync def f():\n    await asyncio.sleep(0)\n"
        "    q = asyncio.Queue()\n    server = None\n    return q, server\n",
    )
    assert check_network_calls(tmp_path) == []


def test_pos_network_calls_allowed_in_marketdata(tmp_path: Path) -> None:
    for pkg in sorted(NETWORK_ALLOWED):
        write(
            tmp_path,
            f"{pkg}/a.py",
            "import asyncio\nfrom asyncio import open_connection\n"
            "async def f(loop, p, cb):\n"
            "    await asyncio.open_connection('h', 1)\n"
            "    await asyncio.start_server(cb, 'h', 1)\n"
            "    await asyncio.open_unix_connection('p')\n"
            "    await asyncio.start_unix_server(cb, 'p')\n"
            "    await loop.create_connection(p, 'h', 1)\n"
            "    await loop.create_server(p, 'h', 1)\n"
            "    await loop.create_datagram_endpoint(p)\n"
            "    await loop.create_unix_connection(p, 'x')\n"
            "    await loop.create_unix_server(p, 'x')\n"
            "    await loop.sock_connect(p, ('h', 1))\n",
        )
    assert check_network_calls(tmp_path) == []
