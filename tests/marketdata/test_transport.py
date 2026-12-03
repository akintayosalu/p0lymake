"""S3: WsTransport / WsConnection Protocols and WsClosed (plan section 2.4, criterion 9).

The Protocol shape is checked structurally by pyright (the assignments below), never with a
runtime isinstance.
"""

from __future__ import annotations

import asyncio
import ssl
from typing import Any

import pytest
from websockets.exceptions import (
    ConnectionClosedError,
    ConnectionClosedOK,
    InvalidHandshake,
    InvalidStatus,
    WebSocketException,
)
from websockets.frames import Close

from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.frames import Malformed, parse_frame
from polymake.marketdata.transport import (
    WebsocketsTransport,
    WsClosed,
    WsConnection,
    WsTransport,
)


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


# --- S12: WebsocketsTransport adapter (offline; fake connect_fn, no network) -------------


class FakeWsLibConnection:
    """Stands in for a ``websockets`` client connection."""

    def __init__(self, inbound: list[str | bytes | Exception] | None = None) -> None:
        self.inbound: list[str | bytes | Exception] = list(inbound or [])
        self.sent: list[str] = []
        self.close_calls = 0
        self.send_error: Exception | None = None
        self.close_cancel_first = False

    async def send(self, message: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(message)

    async def recv(self) -> str | bytes:
        item = self.inbound.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.close_calls += 1
        if self.close_cancel_first and self.close_calls == 1:
            raise asyncio.CancelledError


class RecordingConnect:
    def __init__(self, conn: FakeWsLibConnection, error: Exception | None = None) -> None:
        self.conn = conn
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, url: str, **kwargs: Any) -> FakeWsLibConnection:
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        return self.conn


URL = "wss://example.invalid/ws/market"


def _transport(
    conn: FakeWsLibConnection, cfg: MarketDataConfig | None = None
) -> tuple[WebsocketsTransport, RecordingConnect]:
    connect = RecordingConnect(conn)
    return WebsocketsTransport(cfg or MarketDataConfig(), connect_fn=connect), connect


def _header_names(kwargs: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for key in ("additional_headers", "extra_headers", "headers"):
        value = kwargs.get(key)
        if value is None:
            continue
        items = value.items() if hasattr(value, "items") else value
        names.update(str(k).lower() for k, _ in items)
    return names


async def test_s12_c1_connect_kwargs() -> None:
    cfg = MarketDataConfig(max_frame_bytes=12345)
    transport, connect = _transport(FakeWsLibConnection(), cfg)
    await transport.connect(URL)
    assert len(connect.calls) == 1
    url, kwargs = connect.calls[0]
    assert url == URL
    assert "proxy" in kwargs
    assert kwargs["proxy"] is None
    assert kwargs["ping_interval"] is None  # app-level PING is used (W-PING)
    assert kwargs["max_size"] == 12345
    assert str(kwargs["user_agent_header"]).startswith("polymake/")


async def test_s12_c1_no_auth_headers_or_cookies() -> None:
    transport, connect = _transport(FakeWsLibConnection())
    await transport.connect(URL)
    _, kwargs = connect.calls[0]
    names = _header_names(kwargs)
    assert "authorization" not in names
    assert "cookie" not in names
    assert "cookies" not in {k.lower() for k in kwargs}


async def test_s12_connect_timeouts_set() -> None:
    transport, connect = _transport(FakeWsLibConnection())
    await transport.connect(URL)
    _, kwargs = connect.calls[0]
    assert kwargs["open_timeout"] == 10
    assert kwargs["close_timeout"] == 5


async def test_s12_connect_failure_propagates_oserror() -> None:
    connect = RecordingConnect(FakeWsLibConnection(), error=OSError("refused"))
    transport = WebsocketsTransport(MarketDataConfig(), connect_fn=connect)
    with pytest.raises(OSError):
        await transport.connect(URL)


async def test_s12_satisfies_ws_transport_protocol() -> None:
    transport: WsTransport = WebsocketsTransport(
        MarketDataConfig(), connect_fn=RecordingConnect(FakeWsLibConnection())
    )
    conn: WsConnection = await transport.connect(URL)
    assert conn is not None


async def test_s12_send_forwards_text() -> None:
    lib = FakeWsLibConnection()
    transport, _ = _transport(lib)
    conn = await transport.connect(URL)
    await conn.send("PING")
    assert lib.sent == ["PING"]


async def test_s12_c2_recv_decodes_bytes_to_str() -> None:
    transport, _ = _transport(FakeWsLibConnection([b"PONG"]))
    conn = await transport.connect(URL)
    got = await conn.recv()
    assert got == "PONG"
    assert isinstance(got, str)


async def test_s12_recv_decodes_utf8_multibyte() -> None:
    transport, _ = _transport(FakeWsLibConnection(["caf\u00e9".encode()]))
    conn = await transport.connect(URL)
    assert await conn.recv() == "caf\u00e9"


async def test_s12_recv_passes_text_through() -> None:
    transport, _ = _transport(FakeWsLibConnection(['[{"event_type":"book"}]']))
    conn = await transport.connect(URL)
    assert await conn.recv() == '[{"event_type":"book"}]'


async def test_s12_c2_connection_closed_error_becomes_ws_closed_with_code() -> None:
    err = ConnectionClosedError(Close(1006, ""), None)
    transport, _ = _transport(FakeWsLibConnection([err]))
    conn = await transport.connect(URL)
    with pytest.raises(WsClosed) as info:
        await conn.recv()
    assert info.value.code == 1006
    assert info.value.reason == ""


async def test_s12_connection_closed_ok_keeps_reason() -> None:
    err = ConnectionClosedOK(Close(1000, "bye"), None)
    transport, _ = _transport(FakeWsLibConnection([err]))
    conn = await transport.connect(URL)
    with pytest.raises(WsClosed) as info:
        await conn.recv()
    assert info.value.code == 1000
    assert info.value.reason == "bye"


async def test_s12_connection_closed_without_close_frame_has_no_code() -> None:
    err = ConnectionClosedError(None, None)
    transport, _ = _transport(FakeWsLibConnection([err]))
    conn = await transport.connect(URL)
    with pytest.raises(WsClosed) as info:
        await conn.recv()
    assert info.value.code is None


async def test_s12_c3_close_twice_raises_nothing() -> None:
    lib = FakeWsLibConnection()
    transport, _ = _transport(lib)
    conn = await transport.connect(URL)
    await conn.close()
    await conn.close()
    assert lib.close_calls == 1


async def test_s12_close_cancelled_midway_can_be_retried() -> None:
    lib = FakeWsLibConnection()
    lib.close_cancel_first = True
    transport, _ = _transport(lib)
    conn = await transport.connect(URL)
    with pytest.raises(asyncio.CancelledError):
        await conn.close()
    await conn.close()
    assert lib.close_calls == 2
    await conn.close()
    assert lib.close_calls == 2


@pytest.mark.parametrize(
    "error",
    [
        InvalidHandshake("bad handshake"),
        WebSocketException("generic ws failure"),
    ],
)
async def test_s12_connect_websocket_exception_becomes_ws_closed(error: Exception) -> None:
    connect = RecordingConnect(FakeWsLibConnection(), error=error)
    transport = WebsocketsTransport(MarketDataConfig(), connect_fn=connect)
    with pytest.raises(WsClosed) as info:
        await transport.connect(URL)
    assert info.value.code is None
    assert info.value.reason == str(error)


async def test_s12_connect_invalid_status_becomes_ws_closed() -> None:
    from websockets.http11 import Response

    err = InvalidStatus(Response(429, "Too Many Requests", _empty_headers()))
    connect = RecordingConnect(FakeWsLibConnection(), error=err)
    transport = WebsocketsTransport(MarketDataConfig(), connect_fn=connect)
    with pytest.raises(WsClosed) as info:
        await transport.connect(URL)
    assert info.value.code is None
    assert info.value.reason == str(err)
    assert "429" in info.value.reason


def _empty_headers() -> Any:
    from websockets.datastructures import Headers

    return Headers()


async def test_s12_connect_oserror_propagates_unchanged() -> None:
    err = OSError("refused")
    connect = RecordingConnect(FakeWsLibConnection(), error=err)
    transport = WebsocketsTransport(MarketDataConfig(), connect_fn=connect)
    with pytest.raises(OSError) as info:
        await transport.connect(URL)
    assert info.value is err


async def test_s12_closed_with_only_sent_frame_uses_its_code() -> None:
    err = ConnectionClosedError(None, Close(1009, "too big"))
    transport, _ = _transport(FakeWsLibConnection([err]))
    conn = await transport.connect(URL)
    with pytest.raises(WsClosed) as info:
        await conn.recv()
    assert info.value.code == 1009
    assert info.value.reason == "too big"


async def test_s12_closed_with_both_frames_prefers_received() -> None:
    err = ConnectionClosedError(Close(1006, "rcvd"), Close(1009, "sent"), True)
    transport, _ = _transport(FakeWsLibConnection([err]))
    conn = await transport.connect(URL)
    with pytest.raises(WsClosed) as info:
        await conn.recv()
    assert info.value.code == 1006


async def test_s12_invalid_utf8_binary_is_replaced_not_raised() -> None:
    transport, _ = _transport(FakeWsLibConnection([b"[{\xff\xfe"]))
    conn = await transport.connect(URL)
    got = await conn.recv()
    assert isinstance(got, str)
    assert "\ufffd" in got
    msgs = parse_frame(got)
    assert msgs
    assert all(isinstance(m, Malformed) for m in msgs)


async def test_s12_send_on_closed_connection_raises_ws_closed() -> None:
    lib = FakeWsLibConnection()
    lib.send_error = ConnectionClosedError(Close(1006, ""), None)
    transport, _ = _transport(lib)
    conn = await transport.connect(URL)
    with pytest.raises(WsClosed) as info:
        await conn.send("PING")
    assert info.value.code == 1006


async def test_tls_wss_passes_certifi_verifying_ssl_context() -> None:
    transport, connect = _transport(FakeWsLibConnection())
    await transport.connect(URL)
    ctx = connect.calls[0][1]["ssl"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert ctx.cert_store_stats()["x509_ca"] > 0  # certifi bundle loaded


async def test_tls_ws_url_passes_no_ssl_context() -> None:
    transport, connect = _transport(FakeWsLibConnection())
    await transport.connect("ws://example.invalid/ws/market")
    assert connect.calls[0][1].get("ssl") is None
