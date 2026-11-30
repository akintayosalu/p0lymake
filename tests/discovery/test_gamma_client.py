"""D0: Gamma source interface (plan docs/plans/phase1-discovery.md section 2.3)."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from datetime import datetime

import pytest

from polymake.discovery.gamma_client import GammaError, GammaResponse, GammaSource


def test_response_fields_and_frozen() -> None:
    r = GammaResponse(url="https://gamma-api.polymarket.com/sports", status=200, text="[]")
    assert (r.url, r.status, r.text) == (
        "https://gamma-api.polymarket.com/sports",
        200,
        "[]",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.status = 500  # type: ignore[misc]


def test_gamma_error_is_runtime_error() -> None:
    assert issubclass(GammaError, RuntimeError)
    with pytest.raises(RuntimeError):
        raise GammaError("boom")


class _FakeSource:
    async def get_sports(self) -> GammaResponse:
        return GammaResponse(url="u", status=200, text="[]")

    async def list_events(
        self, *, tag_id: int, after_cursor: str | None, end_date_max: datetime | None
    ) -> GammaResponse:
        return GammaResponse(url="u", status=200, text="[]")

    async def get_markets(self, *, market_ids: Sequence[str]) -> GammaResponse:
        return GammaResponse(url="u", status=200, text="[]")


def test_fake_satisfies_protocol() -> None:
    # Checked by pyright: assignment fails type-checking if the Protocol shape differs.
    source: GammaSource = _FakeSource()
    assert source is not None
