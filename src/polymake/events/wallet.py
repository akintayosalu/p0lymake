"""Wallet intel events: positions, trades, kickoff closes and the smart-wallet set.

Plan: docs/plans/phase2-wallets.md section 2.1 (step S1).
"""

from __future__ import annotations

import re
from collections.abc import Hashable, Iterable
from datetime import date
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from polymake.events.base import EventBase
from polymake.events.primitives import (
    ExactDecimal,
    PositiveSize,
    Price,
    Side,
    Size,
    UtcDatetime,
)

__all__ = [
    "ClosesResolved",
    "ClosesResolvedPayload",
    "PositionRun",
    "SmartWalletSet",
    "SmartWalletSetPayload",
    "TokenClose",
    "WalletAddress",
    "WalletPosition",
    "WalletPositionsFetched",
    "WalletPositionsPayload",
    "WalletScore",
    "WalletTrade",
    "WalletTradesFetched",
    "WalletTradesPayload",
]

_FROZEN = ConfigDict(frozen=True, extra="forbid")

_ADDRESS = re.compile(r"0x[0-9a-f]{40}")


def _lower_hex_address(value: str) -> str:
    if not _ADDRESS.fullmatch(value):
        raise ValueError(f"wallet must be a lower-case 0x address (40 hex digits), got {value!r}")
    return value


WalletAddress = Annotated[str, AfterValidator(_lower_hex_address)]
"""Wallet address: ``0x`` plus 40 lower-case hex digits."""

PositionRun = Literal["CLOSED", "REDEEMABLE", "REDEEMABLE_LOST"]
"""The ``/v2/positions`` status run that returned a row (not a lost flag; see ``current_price``)."""

_NonNegInt = Annotated[int, Field(ge=0, strict=True)]

_EPOCH_SENTINEL = date(1970, 1, 1)


def _not_epoch_sentinel(value: date) -> date:
    if value == _EPOCH_SENTINEL:
        raise ValueError("end_date 1970-01-01 is the Data API sentinel; map it to None")
    return value


_EndDate = Annotated[date, AfterValidator(_not_epoch_sentinel)]


def _check_unique(keys: Iterable[Hashable], what: str) -> None:
    seen: set[Hashable] = set()
    for key in keys:
        if key in seen:
            raise ValueError(f"duplicate {what}: {key!r}")
        seen.add(key)


# --- positions -------------------------------------------------------------------


class WalletPosition(BaseModel):
    """One ``/v2/positions`` row, compact (no ``raw``)."""

    model_config = _FROZEN

    token_id: str
    condition_id: str
    outcome_index: _NonNegInt
    run: PositionRun
    """The status run that returned the row after the cross-run dedupe, not the row's
    own ``status``. REDEEMABLE also returns lost rows."""
    current_price: Price
    """``0`` on a lost position: this is the lost flag."""
    avg_price: Price
    total_size: Size
    realized_pnl: ExactDecimal
    total_pnl: ExactDecimal
    entry_fees_usdc: ExactDecimal = Field(ge=0)
    """Kept apart from ``realized_pnl`` on CLOSED rows."""
    first_entry_at: UtcDatetime | None
    last_event_at: UtcDatetime
    end_date: _EndDate | None
    """Data API ``end_date``; the adapter maps the ``1970-01-01`` sentinel to ``None``
    (rejected here so it never reaches the history cut)."""
    slug: str
    event_slug: str
    negative_risk: bool
    title: str | None = None
    """Data API market ``title``, for display only. ``None`` if blank, and on rows stored
    before 2026-12-24."""
    outcome: str | None = None
    """Data API ``outcome`` name of ``outcome_index``, for display only; ``None`` as ``title``."""


class WalletPositionsPayload(BaseModel):
    model_config = _FROZEN

    wallet: WalletAddress
    since: UtcDatetime | None
    """Watermark behind the CLOSED run's ``start``; ``None`` means full history."""
    capped: bool
    """A page cap was hit in some run."""
    positions: tuple[WalletPosition, ...]
    """Only new or changed rows (may be empty); ``token_id`` is unique."""
    scanned_through: UtcDatetime | None = None
    """Newest ``last_event_at`` among all rows read, stored or not (league-dropped or
    unchanged); ``None`` if none were read. Absent on events stored before 2026-12-17."""

    @model_validator(mode="after")
    def _unique_tokens(self) -> Self:
        _check_unique((p.token_id for p in self.positions), "token_id")
        return self


class WalletPositionsFetched(EventBase):
    type: Literal["wallet.positions_fetched"] = "wallet.positions_fetched"
    schema_version: Literal[1] = 1
    payload: WalletPositionsPayload


# --- trades ----------------------------------------------------------------------


class WalletTrade(BaseModel):
    """One ``/v2/trades`` row, compact."""

    model_config = _FROZEN

    token_id: str
    condition_id: str
    outcome_index: _NonNegInt
    side: Side
    price: Price
    size: PositiveSize
    at: UtcDatetime
    """Data API ``timestamp`` (epoch seconds, converted by the adapter)."""
    event_slug: str
    tx_hash: str
    title: str | None = None
    """Data API market ``title``, for display only and not in the trade key. ``None`` if
    blank, and on rows stored before 2026-12-24."""
    outcome: str | None = None
    """Data API ``outcome`` name of ``outcome_index``, for display only; ``None`` as ``title``."""


class WalletTradesPayload(BaseModel):
    model_config = _FROZEN

    wallet: WalletAddress
    since: UtcDatetime | None
    capped: bool
    trades: tuple[WalletTrade, ...]
    """Unique on ``(tx_hash, token_id, side, price, size, at)``."""
    scanned_through: UtcDatetime | None = None
    """Newest ``at`` among all rows read, stored or not; ``None`` if none were read. Absent
    on events stored before 2026-12-17."""

    @model_validator(mode="after")
    def _unique_trades(self) -> Self:
        _check_unique(
            ((t.tx_hash, t.token_id, t.side, t.price, t.size, t.at) for t in self.trades),
            "trade",
        )
        return self


class WalletTradesFetched(EventBase):
    type: Literal["wallet.trades_fetched"] = "wallet.trades_fetched"
    schema_version: Literal[1] = 1
    payload: WalletTradesPayload


# --- closes ----------------------------------------------------------------------


class TokenClose(BaseModel):
    """The price at kickoff for one token."""

    model_config = _FROZEN

    token_id: str
    condition_id: str
    kickoff_at: UtcDatetime
    price: Price | None
    """``None`` if and only if ``source == "none"``."""
    source: Literal["band_mid", "band_sibling", "data_api_trade", "none"]

    @model_validator(mode="after")
    def _price_iff_source(self) -> Self:
        if (self.price is None) != (self.source == "none"):
            raise ValueError("price must be None if and only if source is 'none'")
        return self


class ClosesResolvedPayload(BaseModel):
    model_config = _FROZEN

    closes: tuple[TokenClose, ...] = Field(min_length=1)
    """Non-empty; ``token_id`` is unique."""

    @model_validator(mode="after")
    def _unique_tokens(self) -> Self:
        _check_unique((c.token_id for c in self.closes), "token_id")
        return self


class ClosesResolved(EventBase):
    type: Literal["wallet.closes_resolved"] = "wallet.closes_resolved"
    schema_version: Literal[1] = 1
    payload: ClosesResolvedPayload


# --- smart-wallet set --------------------------------------------------------------


class WalletScore(BaseModel):
    model_config = _FROZEN

    wallet: WalletAddress
    score: ExactDecimal
    n_markets: _NonNegInt
    capped: bool
    """The wallet's history hit the page cap."""


class SmartWalletSetPayload(BaseModel):
    model_config = _FROZEN

    definition_id: str
    version: str
    as_of: UtcDatetime
    """History cut used."""
    candidates: _NonNegInt
    """Wallets offered to the scorer."""
    wallets: tuple[WalletScore, ...]
    """Unique wallets, sorted by score descending then wallet ascending."""

    @model_validator(mode="after")
    def _unique_and_sorted(self) -> Self:
        _check_unique((w.wallet for w in self.wallets), "wallet")
        keys = [(-w.score, w.wallet) for w in self.wallets]
        if keys != sorted(keys):
            raise ValueError("wallets must be sorted by score descending, then wallet ascending")
        return self


class SmartWalletSet(EventBase):
    type: Literal["wallet.smart_set"] = "wallet.smart_set"
    schema_version: Literal[1] = 1
    payload: SmartWalletSetPayload
