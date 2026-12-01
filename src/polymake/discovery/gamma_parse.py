"""Pure parsing helpers for Gamma response bodies and fields.

Plan: docs/plans/phase1-discovery.md step S4 (facts F-K, F-PAGE, F-OUT, F-LIQ in
``tests/fixtures/gamma/README.md``).

JSON is parsed with stdlib ``json.loads`` (default float handling). Exact numbers are
read only from string-typed fields, never from JSON numbers.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, cast

__all__ = [
    "GammaParseError",
    "MarketsPage",
    "Page",
    "parse_decimal_str",
    "parse_json_list",
    "parse_kickoff",
    "parse_markets_body",
    "parse_markets_page",
    "parse_page",
    "parse_sports",
]


class GammaParseError(ValueError):
    """A Gamma body or field is not in the expected shape."""


@dataclass(frozen=True, slots=True)
class Page:
    """One keyset page (F-PAGE): its events and the cursor for the next page, if any."""

    items: tuple[Mapping[str, Any], ...]
    next_cursor: str | None
    skipped: int = 0
    """Entries of ``events`` that were not JSON objects and were dropped."""


# F-K: exactly "YYYY-MM-DD HH:MM:SS+00" (22 characters, ASCII digits only).
_KICKOFF_RE = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2}) ([0-9]{2}):([0-9]{2}):([0-9]{2})\+00", re.ASCII
)

# A plain decimal literal: no whitespace, underscores, NaN or Infinity.
_DECIMAL_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", re.ASCII)


def _loads(text: object, what: str) -> object:
    if not isinstance(text, str):
        raise GammaParseError(f"{what}: expected a JSON string, got {type(text).__name__}")
    try:
        return cast("object", json.loads(text))
    except json.JSONDecodeError as exc:
        raise GammaParseError(f"{what}: invalid JSON ({exc.msg})") from exc


def parse_json_list(value: object) -> tuple[str, ...]:
    """Parse a JSON-encoded list of strings (``outcomes``, ``outcomePrices``, ``clobTokenIds``)."""
    data = _loads(value, "json list")
    if not isinstance(data, list):
        raise GammaParseError(f"json list: expected a list, got {type(data).__name__}")
    items = cast("list[object]", data)
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise GammaParseError(f"json list: expected string items, got {type(item).__name__}")
        out.append(item)
    return tuple(out)


def parse_kickoff(value: object) -> datetime | None:
    """Parse a Gamma ``gameStartTime`` in the F-K form into an aware UTC datetime.

    ``None`` and ``""`` give ``None``. Any other form (including datetimes and epoch
    numbers) raises ``GammaParseError``.
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise GammaParseError(f"kickoff: expected a string, got {type(value).__name__}")
    match = _KICKOFF_RE.fullmatch(value)
    if match is None:
        raise GammaParseError(f"kickoff: not in 'YYYY-MM-DD HH:MM:SS+00' form: {value!r}")
    year, month, day, hour, minute, second = (int(g) for g in match.groups())
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC)
    except ValueError as exc:
        raise GammaParseError(f"kickoff: not a real instant: {value!r}") from exc


def parse_decimal_str(value: object) -> Decimal | None:
    """Read an exact finite decimal from a string field; anything else gives ``None``."""
    if not isinstance(value, str) or _DECIMAL_RE.fullmatch(value) is None:
        return None
    try:
        result = Decimal(value)
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def parse_page(text: str) -> Page:
    """Parse a keyset listing body ``{"events": [...], "next_cursor": ...}`` (F-PAGE).

    An absent, ``null`` or ``""`` cursor gives ``next_cursor=None``. Entries of
    ``events`` that are not objects are dropped and counted in ``Page.skipped``.
    """
    data = _loads(text, "page")
    if not isinstance(data, dict):
        raise GammaParseError(f"page: expected an object, got {type(data).__name__}")
    body = cast("dict[str, object]", data)
    events = body.get("events")
    if not isinstance(events, list):
        raise GammaParseError("page: 'events' is missing or not a list")
    items: list[Mapping[str, Any]] = []
    skipped = 0
    for event in cast("list[object]", events):
        if isinstance(event, dict):
            items.append(cast("dict[str, Any]", event))
        else:
            skipped += 1
    cursor = body.get("next_cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise GammaParseError(f"page: 'next_cursor' is not a string: {type(cursor).__name__}")
    return Page(items=tuple(items), next_cursor=cursor or None, skipped=skipped)


@dataclass(frozen=True, slots=True)
class MarketsPage:
    """One by-id page (F-ID): its markets and the cursor Gamma gave, if any."""

    items: tuple[Mapping[str, Any], ...]
    next_cursor: str | None
    """Set only when the asked ids exceed ``limit``: the page is truncated."""


def parse_markets_body(text: str) -> MarketsPage:
    """Parse a by-id body of ``GET /markets/keyset`` (F-ID, settled by spike run 2).

    The body is ``{"markets": [...], "next_cursor": ...}``. The object items of
    ``markets`` are returned in order; non-object items are dropped. An absent, ``null``
    or ``""`` cursor gives ``next_cursor=None``. Anything else (a bare list, a missing or
    non-list ``markets``, a non-string cursor, an error body, invalid JSON) raises
    ``GammaParseError``.
    """
    data = _loads(text, "markets page")
    if not isinstance(data, dict):
        raise GammaParseError(f"markets page: expected an object, got {type(data).__name__}")
    body = cast("dict[str, object]", data)
    markets = body.get("markets")
    if not isinstance(markets, list):
        raise GammaParseError("markets page: 'markets' is missing or not a list")
    items = cast("list[object]", markets)
    cursor = body.get("next_cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise GammaParseError(
            f"markets page: 'next_cursor' is not a string: {type(cursor).__name__}"
        )
    return MarketsPage(
        items=tuple(cast("dict[str, Any]", item) for item in items if isinstance(item, dict)),
        next_cursor=cursor or None,
    )


def parse_markets_page(text: str) -> tuple[Mapping[str, Any], ...]:
    """The markets of a by-id body (see ``parse_markets_body``), ignoring ``next_cursor``."""
    return parse_markets_body(text).items


def parse_sports(text: str) -> Mapping[str, int]:
    """Parse the ``/sports`` body into a map of sport code to ``primaryTagId``.

    Non-JSON or a non-list body raises. Malformed rows (not an object, no non-empty
    string ``sport``, or no integer ``primaryTagId``) are skipped. For a duplicate
    code the first row wins.
    """
    data = _loads(text, "sports")
    if not isinstance(data, list):
        raise GammaParseError(f"sports: expected a list, got {type(data).__name__}")
    out: dict[str, int] = {}
    for row in cast("list[object]", data):
        if not isinstance(row, dict):
            continue
        fields = cast("dict[str, object]", row)
        code = fields.get("sport")
        tag_id = fields.get("primaryTagId")
        if not isinstance(code, str) or not code:
            continue
        if not isinstance(tag_id, int) or isinstance(tag_id, bool):
            continue
        out.setdefault(code, tag_id)
    return out
