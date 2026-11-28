"""Runtime network block for tests (CLAUDE.md hard rule 3, plan S18.6 / decision 6A).

Any attempt to reach a non-loopback AF_INET/AF_INET6 address (or resolve a non-local
hostname) through Python's ``socket`` module raises RuntimeError: connect, connect_ex,
create_connection, sendto, sendmsg, getaddrinfo, gethostbyname, gethostbyname_ex and
gethostbyaddr. Loopback, AF_UNIX, socketpair (asyncio self-pipe) and SQLite are untouched.

The patches are installed for the whole pytest session (``pytest_configure``), so
fixtures of every scope and import-time code are covered, and removed at
``pytest_unconfigure``. Only tests marked ``live`` run with the block lifted (the whole
runtest protocol of that item, including its fixtures); it is re-applied afterwards.

Not covered: C-level networking that bypasses Python's ``socket`` module (for example
grpc core). Such libraries are covered only by the static import check in
tests/test_architecture.py.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Generator
from typing import Any, Protocol

import pytest

BLOCK_MESSAGE = (
    "network access is blocked in tests (CLAUDE.md hard rule 3); "
    "use recorded fixtures or mark the test @pytest.mark.live"
)


class _MarkerNode(Protocol):
    def get_closest_marker(self, name: str) -> object | None: ...


def should_block(node: _MarkerNode) -> bool:
    """The block applies to every test that is not marked ``live``."""
    return node.get_closest_marker("live") is None


def is_local_host(host: object) -> bool:
    """True for loopback / unspecified addresses and localhost names; False otherwise."""
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    name = host.strip().lower().rstrip(".")
    if name in ("", "localhost") or name.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(name.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified


def _check_inet_address(family: int, address: object) -> None:
    if family not in (socket.AF_INET, socket.AF_INET6):
        return  # AF_UNIX etc.
    if isinstance(address, tuple) and address and not is_local_host(address[0]):  # pyright: ignore[reportUnknownArgumentType]
        raise RuntimeError(BLOCK_MESSAGE)


_METHODS = ("connect", "connect_ex", "sendto", "sendmsg")
_FUNCTIONS = (
    "create_connection",
    "getaddrinfo",
    "gethostbyname",
    "gethostbyname_ex",
    "gethostbyaddr",
)

_depth = 0  # nested install() calls (pytester sessions run inside this one)
_applied = False  # whether the patches are currently in place
_saved_methods: dict[str, tuple[bool, Any]] = {}  # name -> (was_on_subclass, original)
_saved_functions: dict[str, Any] = {}


def _make_patches() -> tuple[dict[str, Callable[..., Any]], dict[str, Callable[..., Any]]]:
    orig_m = {n: getattr(socket.socket, n) for n in _METHODS}
    orig_f = {n: getattr(socket, n) for n in _FUNCTIONS}

    def connect(self: socket.socket, address: Any, /) -> Any:
        _check_inet_address(self.family, address)
        return orig_m["connect"](self, address)

    def connect_ex(self: socket.socket, address: Any, /) -> Any:
        _check_inet_address(self.family, address)
        return orig_m["connect_ex"](self, address)

    def sendto(self: socket.socket, *args: Any) -> Any:
        if args:
            _check_inet_address(self.family, args[-1])  # (data, addr) or (data, flags, addr)
        return orig_m["sendto"](self, *args)

    def sendmsg(self: socket.socket, *args: Any, **kwargs: Any) -> Any:
        address = args[3] if len(args) > 3 else kwargs.get("address")
        _check_inet_address(self.family, address)
        return orig_m["sendmsg"](self, *args, **kwargs)

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(address, tuple) and address and not is_local_host(address[0]):  # pyright: ignore[reportUnknownArgumentType]
            raise RuntimeError(BLOCK_MESSAGE)
        return orig_f["create_connection"](address, *args, **kwargs)

    def _name_checked(name: str) -> Callable[..., Any]:
        def wrapper(host: Any, *args: Any, **kwargs: Any) -> Any:
            if not is_local_host(host):
                raise RuntimeError(BLOCK_MESSAGE)
            return orig_f[name](host, *args, **kwargs)

        return wrapper

    methods: dict[str, Callable[..., Any]] = {
        "connect": connect,
        "connect_ex": connect_ex,
        "sendto": sendto,
        "sendmsg": sendmsg,
    }
    functions: dict[str, Callable[..., Any]] = {
        "create_connection": create_connection,
        "getaddrinfo": _name_checked("getaddrinfo"),
        "gethostbyname": _name_checked("gethostbyname"),
        "gethostbyname_ex": _name_checked("gethostbyname_ex"),
        "gethostbyaddr": _name_checked("gethostbyaddr"),
    }
    return methods, functions


_patches: tuple[dict[str, Callable[..., Any]], dict[str, Callable[..., Any]]] | None = None


def patched_connect() -> Callable[..., Any]:
    """The block's ``socket.socket.connect`` replacement (stable across lift/re-apply)."""
    global _patches
    if _patches is None:
        _patches = _make_patches()
    return _patches[0]["connect"]


def _apply() -> None:
    global _applied
    if _applied:
        return
    for n in _METHODS:
        _saved_methods[n] = (n in vars(socket.socket), getattr(socket.socket, n))
    for n in _FUNCTIONS:
        _saved_functions[n] = getattr(socket, n)
    patched_connect()
    assert _patches is not None
    methods, functions = _patches
    for n, m in methods.items():
        setattr(socket.socket, n, m)
    for n, f in functions.items():
        setattr(socket, n, f)
    _applied = True


def _revert() -> None:
    global _applied
    if not _applied:
        return
    for n, (on_subclass, orig) in _saved_methods.items():
        if on_subclass:
            setattr(socket.socket, n, orig)
        else:
            delattr(socket.socket, n)
    for n, f in _saved_functions.items():
        setattr(socket, n, f)
    _applied = False


def install() -> None:
    """Install the block (re-entrant: only the outermost uninstall removes it)."""
    global _depth
    _depth += 1
    _apply()


def uninstall() -> None:
    global _depth
    if _depth == 0:
        return
    _depth -= 1
    if _depth == 0:
        _revert()


def pytest_configure(config: pytest.Config) -> None:
    install()


def pytest_unconfigure(config: pytest.Config) -> None:
    uninstall()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None]:
    """Lift the block for the whole protocol (setup, call, teardown) of ``live`` tests."""
    lifted = not should_block(item)
    if lifted:
        _revert()
    try:
        yield
    finally:
        if lifted and _depth > 0:
            _apply()
