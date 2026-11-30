"""Gamma source interface.

Plan: docs/plans/phase1-discovery.md section 2.3.

This module holds the interface only. Step S11 adds ``HttpGammaClient`` (the
``httpx`` implementation) here. Sources return response text only; all parsing
lives in pure functions (S4, S5).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

__all__ = ["GammaError", "GammaResponse", "GammaSource"]


@dataclass(frozen=True)
class GammaResponse:
    url: str
    """Full request URL with query string."""
    status: int
    text: str
    """Verbatim response body."""


class GammaError(RuntimeError):
    """Transport or HTTP failure after retries."""


class GammaSource(Protocol):
    """Read-only access to the public Gamma API."""

    async def get_sports(self) -> GammaResponse: ...

    async def list_events(
        self, *, tag_id: int, after_cursor: str | None, end_date_max: datetime | None
    ) -> GammaResponse:
        """One listing page for a league tag; ``end_date_max`` is the Gamma filter."""
        ...

    async def get_markets(self, *, market_ids: Sequence[str]) -> GammaResponse:
        """Markets by id with ``closed`` unrestricted.

        Takes 1 to 100 ids; otherwise raises ``ValueError`` before any request.
        ``DiscoveryService`` batches larger sets.
        """
        ...
