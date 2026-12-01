"""S3: WsTransport / WsConnection Protocols and WsClosed (plan section 2.4, criterion 9).

The Protocol shape is checked structurally by pyright (the assignments below), never with a
runtime isinstance.
"""

from __future__ import annotations

import pytest

from polymake.marketdata.transport import WsClosed, WsConnection, WsTransport


class FakeConnection:
    def __init__(self, inbound: list[str]) -> None:
        self.inbound = inbound
        self.sent: list[str] = []
        self.closed = False

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def recv(self) -> str:
        if not self.inbound:
            raise WsClosed(1006, "abnormal")
        return self.inbound.pop(0)

    async def close(self) -> None:
        self.closed = True


class FakeTransport:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.conn = FakeConnection(["PONG"])

    async def connect(self, url: str) -> WsConnection:
        self.urls.append(url)
        return self.conn


def test_criterion_9_ws_closed_exposes_code_and_reason() -> None:
    e = WsClosed(1006, "abnormal")
    assert e.code == 1006
    assert e.reason == "abnormal"
    assert isinstance(e, Exception)


def test_criterion_9_ws_closed_code_may_be_none() -> None:
    e = WsClosed(None, "eof")
    assert e.code is None
    assert e.reason == "eof"


def test_criterion_9_ws_closed_is_raisable_and_catchable() -> None:
    with pytest.raises(WsClosed) as info:
        raise WsClosed(1000, "bye")
    assert info.value.code == 1000


def test_criterion_9_fake_satisfies_protocols_structurally() -> None:
    # pyright (strict) fails this file if the fakes do not match the Protocols.
    transport: WsTransport = FakeTransport()
    conn: WsConnection = FakeConnection([])
    assert transport is not None
    assert conn is not None


async def test_criterion_9_fake_transport_round_trip_and_closed_on_eof() -> None:
    transport: WsTransport = FakeTransport()
    conn = await transport.connect("wss://example.invalid/ws/market")
    await conn.send("PING")
    assert await conn.recv() == "PONG"
    with pytest.raises(WsClosed):
        await conn.recv()
    await conn.close()
    await conn.close()  # idempotent
