"""Runtime network block (plan S18.6 / decision 6A): see tests/_netblock.py."""

from __future__ import annotations

import asyncio
import socket
import sqlite3
import tempfile
from pathlib import Path

import pytest

from . import _netblock
from ._netblock import BLOCK_MESSAGE, is_local_host, should_block

BLOCKED = "network access is blocked in tests"


def test_message_text() -> None:
    assert BLOCK_MESSAGE == (
        "network access is blocked in tests (CLAUDE.md hard rule 3); "
        "use recorded fixtures or mark the test @pytest.mark.live"
    )


def test_create_connection_to_test_net_is_blocked() -> None:
    with pytest.raises(RuntimeError, match=BLOCKED):
        socket.create_connection(("192.0.2.1", 80))


def test_socket_connect_and_connect_ex_are_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        with pytest.raises(RuntimeError, match=BLOCKED):
            s.connect(("192.0.2.1", 80))
        with pytest.raises(RuntimeError, match=BLOCKED):
            s.connect_ex(("192.0.2.1", 80))


def test_ipv6_connect_is_blocked() -> None:
    with (
        socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s,
        pytest.raises(RuntimeError, match=BLOCKED),
    ):
        s.connect(("2001:db8::1", 80, 0, 0))


def test_getaddrinfo_non_local_is_blocked() -> None:
    with pytest.raises(RuntimeError, match=BLOCKED):
        socket.getaddrinfo("example.com", 443)


async def test_asyncio_open_connection_non_loopback_is_blocked() -> None:
    with pytest.raises(RuntimeError, match=BLOCKED):
        await asyncio.open_connection("192.0.2.1", 80)


async def test_asyncio_open_connection_hostname_is_blocked() -> None:
    with pytest.raises(RuntimeError, match=BLOCKED):
        await asyncio.open_connection("example.com", 443)


async def test_loopback_asyncio_server_roundtrip() -> None:
    async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(await reader.readline())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    port: int = server.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"ping\n")
        await writer.drain()
        assert await reader.readline() == b"ping\n"
        writer.close()
        await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()


def test_loopback_plain_socket_connect_and_connect_ex() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        port: int = srv.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)):
            pass
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as c:
            assert c.connect_ex(("127.0.0.1", port)) == 0


def test_unix_socketpair_and_sqlite_unaffected(tmp_path: Path) -> None:
    # AF_UNIX paths are length-limited, so use a short directory under /tmp.
    a, b = socket.socketpair()
    with a, b:
        a.sendall(b"x")
        assert b.recv(1) == b"x"
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        path = str(Path(short) / "s")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
            srv.bind(path)
            srv.listen(1)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.connect(path)
    db = sqlite3.connect(tmp_path / "t.db")
    db.execute("create table t (x integer)")
    db.close()


@pytest.mark.parametrize(
    ("host", "local"),
    [
        ("127.0.0.1", True),
        ("127.5.5.5", True),
        ("::1", True),
        ("::ffff:127.0.0.1", True),
        ("localhost", True),
        ("LOCALHOST", True),
        (b"127.0.0.1", True),
        (None, True),
        ("192.0.2.1", False),
        ("10.0.0.1", False),
        ("2001:db8::1", False),
        ("example.com", False),
        ("::ffff:192.0.2.1", False),
    ],
)
def test_is_local_host(host: object, local: bool) -> None:
    assert is_local_host(host) is local


class _Node:
    def __init__(self, *marks: str) -> None:
        self._marks = set(marks)

    def get_closest_marker(self, name: str) -> object | None:
        return object() if name in self._marks else None


def test_should_block_marker_logic() -> None:
    assert should_block(_Node()) is True
    assert should_block(_Node("asyncio")) is True
    assert should_block(_Node("live")) is False


def test_udp_sendto_non_loopback_is_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        with pytest.raises(RuntimeError, match=BLOCKED):
            s.sendto(b"x", ("192.0.2.1", 9))
        with pytest.raises(RuntimeError, match=BLOCKED):
            s.sendto(b"x", 0, ("192.0.2.1", 9))
        with pytest.raises(RuntimeError, match=BLOCKED):
            s.sendmsg([b"x"], [], 0, ("192.0.2.1", 9))


def test_udp_loopback_works() -> None:
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx,
    ):
        rx.bind(("127.0.0.1", 0))
        addr = rx.getsockname()
        tx.sendto(b"a", addr)
        assert rx.recvfrom(10)[0] == b"a"
        tx.sendto(b"b", 0, addr)
        assert rx.recvfrom(10)[0] == b"b"
        tx.sendmsg([b"c"], [], 0, addr)
        assert rx.recvfrom(10)[0] == b"c"


def test_gethostbyname_family_blocked_for_non_local() -> None:
    with pytest.raises(RuntimeError, match=BLOCKED):
        socket.gethostbyname("example.com")
    with pytest.raises(RuntimeError, match=BLOCKED):
        socket.gethostbyname_ex("example.com")
    with pytest.raises(RuntimeError, match=BLOCKED):
        socket.gethostbyaddr("192.0.2.1")


def test_gethostbyname_localhost_works() -> None:
    assert socket.gethostbyname("localhost") == "127.0.0.1"
    assert socket.gethostbyname_ex("localhost")[2]
    assert socket.gethostbyaddr("127.0.0.1")[0]


pytest_plugins = ["pytester"]

_INNER_INI = "[pytest]\nmarkers = live: x\nasyncio_default_fixture_loop_scope = function\n"


def test_block_covers_session_fixtures_and_import_time(pytester: pytest.Pytester) -> None:
    pytester.makeini(_INNER_INI)
    pytester.makepyfile(
        test_inner="""
        import socket
        import pytest

        def attempt():
            try:
                socket.create_connection(("192.0.2.1", 80))
            except RuntimeError as exc:
                return str(exc)
            return None

        IMPORT_TIME = attempt()

        @pytest.fixture(scope="session")
        def sess():
            return attempt()

        @pytest.fixture(scope="module")
        def mod():
            return attempt()

        def test_import_time(): 
            assert IMPORT_TIME and "blocked in tests" in IMPORT_TIME

        def test_session_fixture(sess):
            assert sess and "blocked in tests" in sess

        def test_module_fixture(mod):
            assert mod and "blocked in tests" in mod
        """
    )
    result = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider", "-p", "tests._netblock")
    result.assert_outcomes(passed=3)


def test_live_marker_lifts_block_only_for_that_test(pytester: pytest.Pytester) -> None:
    """Live tests (and their fixtures) see the unpatched socket; others are re-blocked."""
    outer_connect = socket.socket.connect  # patched by the session block
    pytester.makeini(_INNER_INI)
    pytester.makepyfile(
        test_inner="""
        import socket
        import pytest
        from tests import _netblock as outer

        @pytest.fixture
        def probe():
            return socket.socket.connect

        @pytest.mark.live
        def test_live(probe):
            assert probe is not outer.patched_connect()
            assert socket.socket.connect is not outer.patched_connect()

        def test_a_plain(probe):
            assert probe is outer.patched_connect()

        def test_z_plain_after_live():
            assert socket.socket.connect is outer.patched_connect()
        """
    )
    assert outer_connect is _netblock.patched_connect()
    result = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider", "-p", "tests._netblock")
    result.assert_outcomes(passed=3)
    assert socket.socket.connect is outer_connect  # block restored after the nested session
