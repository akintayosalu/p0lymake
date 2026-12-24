"""Readable names for markets outside the recording, from their Polymarket slugs.

A game slug is ``<league>-<a>-<b>-<yyyy-mm-dd>[-<suffix>]`` (the shape ``research/_common.py``
``slug_kind`` reads). Side names follow ``outcome_index`` only for the shapes checked against
the recorded Gamma and Data API fixtures (plain game: team a, team b; ``-<a>``/``-<b>``/
``-draw``: Yes, No; ``total-``, ``first-half-total-``, ``corners-total-``: Over, Under;
``spread-home``: Home, Away; ``spread-away``: Away, Home); every other shape keeps
``outcome N``. Only slugs led by one of our leagues are read as games: any other prefix
(esports, politics...) shows its words plainly, with the date, and ``outcome N`` sides. A
stored title or outcome name, when there is one, wins over the slug.
Plan: docs/plans/strategies-explorer.md (Wallets tab revisions).
"""

from __future__ import annotations

import re
from datetime import date

from polymake.events.leagues import DEFAULT_LEAGUE_CODES

__all__ = ["market_title", "side_name"]

_GAME = re.compile(
    r"^(?P<league>[a-z0-9]+)-(?P<a>[a-z0-9]+)-(?P<b>[a-z0-9]+)-(?P<day>\d{4}-\d{2}-\d{2})"
    r"(?:-(?P<rest>[a-z0-9-]+))?$"
)
_POINT = re.compile(r"(\d+)pt(\d+)")
_TOTALS = ("total-", "first-half-total-", "corners-total-")
_OURS = frozenset(DEFAULT_LEAGUE_CODES)


def _words(text: str) -> str:
    words = _POINT.sub(r"\1.\2", text).replace("-", " ")
    return words[:1].upper() + words[1:]


def _day(text: str) -> str:
    try:
        d = date.fromisoformat(text)
    except ValueError:
        return text
    return f"{d.day} {d:%b}"


def market_title(slug: str | None, event_slug: str, stored: str | None = None) -> str:
    """``slug`` is the market's own slug when known; ``event_slug`` names only the game."""
    if stored:
        return stored
    raw = slug or event_slug
    m = _GAME.match(raw)
    if m is None:
        return _words(raw)
    rest = m["rest"] if slug else None
    if m["league"] not in _OURS:
        plain = f"{_words(raw[: m.start('day') - 1])} · {_day(m['day'])}"
        return plain if rest is None else f"{plain} · {_words(rest)}"
    a, b = m["a"].upper(), m["b"].upper()
    head = f"{m['league'].upper()} · {a} vs {b} · {_day(m['day'])}"
    if rest is None:
        return head
    if rest in (m["a"], m["b"]):
        return f"{head} · {rest.upper()} to win"
    return f"{head} · {'Draw' if rest == 'draw' else _words(rest)}"


def side_name(slug: str | None, index: int, stored: str | None = None) -> str:
    """The name of outcome ``index`` of the market with this (market) slug."""
    if stored:
        return stored
    m = None if slug is None else _GAME.match(slug)
    if m is None or m["league"] not in _OURS or index not in (0, 1):
        return f"outcome {index}"
    rest = m["rest"]
    if rest is None:
        names = (m["a"].upper(), m["b"].upper())
    elif rest in (m["a"], m["b"], "draw"):
        names = ("Yes", "No")
    elif rest.startswith("spread-home-"):
        names = ("Home", "Away")
    elif rest.startswith("spread-away-"):
        names = ("Away", "Home")
    elif rest.startswith(_TOTALS):
        names = ("Over", "Under")
    else:
        return f"outcome {index}"
    return names[index]
