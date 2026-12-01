"""WebSocket transport seam for market data.

Plan: docs/plans/phase1-marketdata.md section 2.4. The Protocols live here (S3); the
``websockets`` adapter is S12. This module does no I/O.
"""

from __future__ import annotations

from typing import Protocol

__all__ = ["WsClosed", "WsConnection", "WsTransport"]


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
