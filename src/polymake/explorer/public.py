"""Public-safe mode for ``polymake-explorer --public``: short wallet ids, bounded work.

Pure apart from the request gate. Every 40-hex address in a response becomes ``0x6ac5…4b6e``
(longer hex such as condition ids is left alone), and the short form is mapped back to the one
known wallet it fits. Only the current stored set is used. Sizes: ``limit`` (Signals rows),
``rank_from`` and ``rank_to`` are capped at 500; trade windows (Wallets, Markets, wallet and
market pages, strategy wallets) span at most 90 days; every list in a response, at any depth,
is cut at ``ROWS`` (a dict then names its cut lists in ``truncated``; the top-level lists of
``/api/wallets`` and ``/api/markets`` are cut silently). Signals ``from``/``to`` are not bounded:
they only filter rows already held. New live-price fetches are rate-limited by
``PriceBudget``. Plan: docs/plans/strategies-explorer.md (P1).
"""

from __future__ import annotations

import base64
import hashlib
import re
import threading
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast
from urllib.parse import unquote

__all__ = [
    "CAPS",
    "MAX_RANGE",
    "ROWS",
    "Ambiguous",
    "Bucket",
    "Gate",
    "PriceBudget",
    "headers",
    "query",
    "resolve",
    "scrub",
    "short",
]

_ADDRESS = re.compile(r"(?<![0-9A-Za-z])0x[0-9a-fA-F]{40}(?![0-9A-Za-z])")
_SHORT = re.compile(r"0x([0-9a-f]{4})(?:…|\.\.\.)([0-9a-f]{4})")
_DROPPED = ("set", "scope", "orders")
"""Query params public mode ignores: an earlier stored set, every stored wallet, every order."""
CAPS = {"limit": 500, "rank_from": 500, "rank_to": 500}
MAX_RANGE = timedelta(days=90)
"""The longest trade window (start to end date)."""
ROWS = 2000


class Ambiguous(ValueError):
    pass


def short(address: str) -> str:
    a = address.lower()
    return f"{a[:6]}…{a[-4:]}"


def _text(text: str, hidden: Mapping[str, str]) -> str:
    for secret, shown in hidden.items():
        if secret:
            text = text.replace(secret, shown)
    return _ADDRESS.sub(lambda m: short(m.group()), text)


def scrub(body: object, hidden: Mapping[str, str] | None = None, rows: int | None = None) -> object:
    """``body`` with every address shortened and each ``hidden`` text replaced, keys included;
    with ``rows``, every list cut to that many items."""
    hide = hidden or {}
    if isinstance(body, str):
        return _text(body, hide)
    if isinstance(body, Mapping):
        items = list(cast(Mapping[object, object], body).items())
        out: dict[str, object] = {_text(str(k), hide): scrub(v, hide, rows) for k, v in items}
        cut = [str(k) for k, v in items if rows is not None and _long(v, rows)]
        if cut:
            out["truncated"] = cut
        return out
    if isinstance(body, list | tuple):
        values = list(cast(Iterable[object], body))
        return [scrub(v, hide, rows) for v in values[:rows]]
    return body


def _long(value: object, rows: int) -> bool:
    return isinstance(value, list | tuple) and len(cast(list[object], value)) > rows


def resolve(text: str, known: Iterable[str]) -> str:
    """The known wallet a short id stands for; other text unchanged (lower-cased).

    ``Ambiguous`` if the short id fits more than one known wallet.
    """
    text = unquote(text).strip().lower()
    m = _SHORT.fullmatch(text)
    if m is None:
        return text
    head, tail = "0x" + m.group(1), m.group(2)
    found = sorted({w for w in known if w.startswith(head) and w.endswith(tail) and len(w) == 42})
    if len(found) > 1:
        raise Ambiguous(f"wallet {short(found[0])} is ambiguous ({len(found)} wallets)")
    return found[0] if found else text


def query(q: Mapping[str, str], wallet: Callable[[str], str]) -> dict[str, str]:
    """``q`` with the ignored params dropped, the list sizes capped and ``wallet`` resolved.

    A size is parsed as the route parses it (``int``), so ``+9``, `` 9`` and ``9_000`` are capped
    too; text ``int`` refuses is left for the route to reject.
    """
    out = {k: v for k, v in q.items() if k not in _DROPPED}
    for key, cap in CAPS.items():
        if not out.get(key):
            continue
        try:
            n = int(out[key])
        except ValueError:
            continue
        if n > cap:
            out[key] = str(cap)
    if out.get("wallet"):
        out["wallet"] = wallet(out["wallet"])
    return out


# --- live price budget ------------------------------------------------------------------


@dataclass(frozen=True)
class PriceBudget:
    """How much visitors can make the live price cache fetch."""

    markets_per_min: int = 200
    tokens_per_min: int = 400
    markets_per_request: int = 50
    max_markets: int = 2000
    """Most markets watched at once (least recently shown dropped first)."""
    max_tokens: int = 2000


class Bucket:
    """A token bucket refilled at ``per_min`` a minute, holding at most one minute's worth."""

    def __init__(self, per_min: int, now: datetime) -> None:
        self._rate = per_min
        self._level = float(per_min)
        self._at = now

    def take(self, n: int, now: datetime) -> int:
        """How many of ``n`` the budget allows now (taken from it)."""
        minutes = max((now - self._at).total_seconds(), 0.0) / 60
        self._level = min(float(self._rate), self._level + minutes * self._rate)
        self._at = now
        got = min(n, int(self._level))
        self._level -= got
        return got


# --- requests ---------------------------------------------------------------------------


class Gate:
    """At most ``n`` requests at once; the rest are turned away, not queued."""

    def __init__(self, n: int) -> None:
        self._free = threading.BoundedSemaphore(n) if n > 0 else None

    @contextmanager
    def slot(self) -> Generator[bool]:
        ok = self._free is not None and self._free.acquire(blocking=False)
        try:
            yield ok
        finally:
            if ok and self._free is not None:
                self._free.release()


def headers(page: str) -> dict[str, str]:
    """Security headers for every public response; the CSP allows only the page's own inline
    script (by its hash) and requests to this origin."""
    script = re.search(r"<script>(.*?)</script>", page, re.S)
    digest = hashlib.sha256((script.group(1) if script else "").encode()).digest()
    csp = (
        f"default-src 'none'; script-src 'sha256-{base64.b64encode(digest).decode()}'; "
        "style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
    }
