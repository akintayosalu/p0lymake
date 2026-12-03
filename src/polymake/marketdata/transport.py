"""WebSocket transport seam for market data.

Plan: docs/plans/phase1-marketdata.md section 2.4. The Protocols live here (S3); the
``websockets`` adapter is S12. The adapter only does I/O through the injected
``connect_fn``; it sends no auth headers or cookies and reads no environment variables,
proxies included (``proxy=None`` stops the library reading proxy env vars or OS proxy
settings). For ``wss://`` URLs it verifies TLS against the ``certifi`` CA bundle, because
python.org Python on macOS has no system CA store (CERTIFICATE_VERIFY_FAILED otherwise).
"""

from __future__ import annotations

import ssl
from collections.abc import Awaitable, Callable
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Protocol

import certifi
from websockets.asyncio.client import connect as _ws_connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from polymake.marketdata.config import MarketDataConfig

__all__ = ["WebsocketsTransport", "WsClosed", "WsConnection", "WsTransport"]

_FALLBACK_VERSION = "0.0.0"
OPEN_TIMEOUT_S = 10
CLOSE_TIMEOUT_S = 5


class WsClosed(Exception):
    """The connection ended. ``code`` is the WebSocket close code when one was received."""

    code: int | None
    reason: str

    def __init__(self, code: int | None, reason: str) -> None:
        super().__init__(code, reason)
        self.code = code
        self.reason = reason

    def __str__(self) -> str:
        return f"websocket closed (code={self.code}): {self.reason}"


class WsConnection(Protocol):
    async def send(self, text: str) -> None: ...

    async def recv(self) -> str:
        """Return the next text frame. Raises ``WsClosed`` when the connection ends."""
        ...

    async def close(self) -> None:
        """Close the connection. Idempotent."""
        ...


class WsTransport(Protocol):
    async def connect(self, url: str) -> WsConnection:
        """Open a connection. Raises ``OSError`` or ``WsClosed`` on failure."""
        ...


# --- S12: ``websockets`` adapter -----------------------------------------------------------


def _package_version() -> str:
    try:
        return version("polymake")
    except PackageNotFoundError:
        return _FALLBACK_VERSION


USER_AGENT = f"polymake/{_package_version()}"


class _LibConnection(Protocol):
    """The subset of a ``websockets`` client connection the adapter uses."""

    async def send(self, message: str, /) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


ConnectFn = Callable[..., Awaitable[_LibConnection]]


def _to_ws_closed(exc: ConnectionClosed) -> WsClosed:
    frame = exc.rcvd if exc.rcvd is not None else exc.sent
    if frame is None:
        return WsClosed(None, "no close frame received")
    return WsClosed(frame.code, frame.reason)


class _WebsocketsConnection:
    def __init__(self, conn: _LibConnection) -> None:
        self._conn = conn
        self._closed = False

    async def send(self, text: str) -> None:
        try:
            await self._conn.send(text)
        except ConnectionClosed as exc:
            raise _to_ws_closed(exc) from exc

    async def recv(self) -> str:
        try:
            message = await self._conn.recv()
        except ConnectionClosed as exc:
            raise _to_ws_closed(exc) from exc
        if isinstance(message, bytes):
            return message.decode("utf-8", errors="replace")
        return message

    async def close(self) -> None:
        if self._closed:
            return
        await self._conn.close()  # if cancelled here, the flag stays unset so close can retry
        self._closed = True


class WebsocketsTransport:
    """``WsTransport`` over the ``websockets`` asyncio client.

    Library pings are off (``ping_interval=None``) because the app-level ``PING`` is used
    (W-PING). ``proxy=None`` means no environment variables are read, proxies included.
    A handshake failure (``WebSocketException``) becomes ``WsClosed(None, str(exc))``;
    ``OSError`` propagates unchanged. ``wss://`` URLs get an SSL context built from the
    ``certifi`` CA bundle; ``ws://`` URLs get no ``ssl`` argument.
    """

    def __init__(self, cfg: MarketDataConfig, *, connect_fn: ConnectFn = _ws_connect) -> None:
        self._cfg = cfg
        self._connect_fn = connect_fn
        self._ssl_context = ssl.create_default_context(cafile=certifi.where())

    async def connect(self, url: str) -> WsConnection:
        kwargs: dict[str, Any] = {
            "ping_interval": None,
            "max_size": self._cfg.max_frame_bytes,
            "open_timeout": OPEN_TIMEOUT_S,
            "close_timeout": CLOSE_TIMEOUT_S,
            "user_agent_header": USER_AGENT,
            "proxy": None,
        }
        if url.startswith("wss://"):
            kwargs["ssl"] = self._ssl_context
        try:
            conn = await self._connect_fn(url, **kwargs)
        except WebSocketException as exc:
            raise WsClosed(None, str(exc)) from exc
        return _WebsocketsConnection(conn)
