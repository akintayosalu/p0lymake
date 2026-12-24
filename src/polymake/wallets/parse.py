"""Pure parsing of Data API v2 bodies and rows, plus league and game tags from slugs.

Plan: docs/plans/phase2-wallets.md step S4; API facts in docs/polymarket/data-api-wallets.md.

Bodies are parsed with ``parse_float=Decimal`` so JSON numbers stay exact; JSON integers
become ``Decimal`` only where a field is a money or size value.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast

from pydantic import ValidationError

from polymake.events.wallet import PositionRun, WalletPosition, WalletTrade

__all__ = [
    "DataApiParseError",
    "Page",
    "Row",
    "game_of",
    "is_lost",
    "league_of",
    "parse_leaderboard",
    "parse_page",
    "parse_position",
    "parse_trade",
]

Row = dict[str, Any]


class DataApiParseError(ValueError):
    """A Data API body or row is not in the expected shape."""


@dataclass(frozen=True, slots=True)
class Page:
    """One cursor page: its rows and the cursor for the next page (``None`` at the end)."""

    rows: list[Row]
    next_cursor: str | None


def parse_page(text: str) -> Page:
    """Parse a v2 envelope ``{"data": [...], "pagination": {has_more, next_cursor}}``."""
    try:
        body = cast("object", json.loads(text, parse_float=Decimal))
    except json.JSONDecodeError as exc:
        raise DataApiParseError(f"invalid JSON ({exc.msg})") from exc
    if not isinstance(body, dict):
        raise DataApiParseError(f"expected a JSON object, got {type(body).__name__}")
    envelope = cast("dict[str, object]", body)
    data = envelope.get("data")
    if not isinstance(data, list):
        raise DataApiParseError(f"envelope has no 'data' list (keys: {sorted(envelope)})")
    rows: list[Row] = []
    for item in cast("list[object]", data):
        if not isinstance(item, dict):
            raise DataApiParseError(f"row is not an object: {type(item).__name__}")
        rows.append(cast("Row", item))
    pagination = envelope.get("pagination")
    if not isinstance(pagination, dict):
        raise DataApiParseError("envelope has no 'pagination' object")
    pg = cast("dict[str, object]", pagination)
    raw = pg.get("next_cursor")
    # The single cursor rule: follow a non-empty cursor unless has_more is explicitly false.
    more = pg.get("has_more") is not False
    cursor = raw if more and isinstance(raw, str) and raw else None
    return Page(rows=rows, next_cursor=cursor)


def _req(row: Row, key: str) -> Any:
    if key not in row or row[key] is None:
        raise DataApiParseError(f"row is missing required key {key!r}")
    return row[key]


def _dec(row: Row, key: str) -> Decimal:
    value = _req(row, key)
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        raise DataApiParseError(f"{key}: expected an exact JSON number, got {type(value).__name__}")
    return Decimal(value)


def _epoch(value: object, key: str) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise DataApiParseError(f"{key}: expected positive epoch seconds, got {value!r}")
    try:
        return datetime.fromtimestamp(value, UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise DataApiParseError(f"{key}: epoch seconds out of range: {value!r}") from exc


def _end_date(value: object) -> date | None:
    if value is None or value == "" or value == "1970-01-01":
        return None
    if not isinstance(value, str):
        raise DataApiParseError(f"end_date: expected YYYY-MM-DD, got {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise DataApiParseError(f"end_date: expected YYYY-MM-DD, got {value!r}") from exc


def _name(row: Row, key: str) -> str | None:
    """A display name; blank, missing or non-string values give ``None`` (never a bad row)."""
    value = row.get(key)
    return value if isinstance(value, str) and value.strip() else None


def parse_position(row: Row, *, run: PositionRun) -> WalletPosition:
    """Map one ``/v2/positions`` row. ``run`` is the requested status; the row's own
    ``status`` is ignored (lost rows read ``"REDEEMABLE"``). ``last_event_at`` 0 raises."""
    first = row.get("first_entry_at")
    try:
        return WalletPosition(
            token_id=_req(row, "token_id"),
            condition_id=_req(row, "condition_id"),
            outcome_index=_req(row, "outcome_index"),
            run=run,
            current_price=_dec(row, "current_price"),
            avg_price=_dec(row, "avg_price"),
            total_size=_dec(row, "total_size"),
            realized_pnl=_dec(row, "realized_pnl"),
            total_pnl=_dec(row, "total_pnl"),
            entry_fees_usdc=_dec(row, "entry_fees_usdc"),
            first_entry_at=None if first in (None, 0) else _epoch(first, "first_entry_at"),
            last_event_at=_epoch(_req(row, "last_event_at"), "last_event_at"),
            end_date=_end_date(row.get("end_date")),
            slug=_req(row, "slug"),
            event_slug=_req(row, "event_slug"),
            negative_risk=_req(row, "negative_risk"),
            title=_name(row, "title"),
            outcome=_name(row, "outcome"),
        )
    except ValidationError as exc:
        raise DataApiParseError(f"bad position row: {exc}") from exc


def is_lost(p: WalletPosition) -> bool:
    """The only lost flag: ``current_price == 0`` (``run`` is not one)."""
    return p.current_price == 0


def parse_trade(row: Row) -> WalletTrade:
    """Map one ``/v2/trades`` row; ``timestamp`` is epoch seconds."""
    try:
        return WalletTrade(
            token_id=_req(row, "token_id"),
            condition_id=_req(row, "condition_id"),
            outcome_index=_req(row, "outcome_index"),
            side=_req(row, "side"),
            price=_dec(row, "price"),
            size=_dec(row, "size"),
            at=_epoch(_req(row, "timestamp"), "timestamp"),
            event_slug=_req(row, "event_slug"),
            tx_hash=_req(row, "transaction_hash"),
            title=_name(row, "title"),
            outcome=_name(row, "outcome"),
        )
    except ValidationError as exc:
        raise DataApiParseError(f"bad trade row: {exc}") from exc


_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.ASCII)


def parse_leaderboard(text: str) -> tuple[list[str], str | None]:
    """Lower-cased ``user_id``s in rank order, and the next cursor."""
    page = parse_page(text)
    ranked: list[tuple[int, str]] = []
    for row in page.rows:
        rank, user = _req(row, "rank"), _req(row, "user_id")
        if not isinstance(rank, int) or not isinstance(user, str):
            raise DataApiParseError(f"bad leaderboard row: rank={rank!r} user_id={user!r}")
        wallet = user.lower()
        if not _ADDRESS.fullmatch(wallet):
            raise DataApiParseError(f"bad leaderboard user_id (not a 0x address): {user!r}")
        ranked.append((rank, wallet))
    ranked.sort()
    return [user for _, user in ranked], page.next_cursor


# DAA-RQ4: league, two team tokens, then a YYYY-MM-DD or MM-DD date, then an optional suffix.
_GAME_SLUG = re.compile(
    r"(([a-z0-9]+)-[a-z0-9]+-[a-z0-9]+-(?:\d{4}-)?\d{2}-\d{2})(?:-.*)?", re.ASCII
)


def league_of(event_slug: str) -> str | None:
    """The first slug token of a game slug, else ``None``. Callers pick which leagues count."""
    m = _GAME_SLUG.fullmatch(event_slug)
    return m.group(2) if m else None


def game_of(event_slug: str) -> str | None:
    """The slug up to and including its date, grouping companion events under one game."""
    m = _GAME_SLUG.fullmatch(event_slug)
    return m.group(1) if m else None
