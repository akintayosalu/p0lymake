"""Book-storage E2: the removal guard (plan docs/plans/phase1-book-storage.md, step E2).

The legacy book event types, raw-frame retention, the scope ranker, the drift backstop and
their settings are gone. This file fails if any of those names comes back into ``src/``,
``tests/``, ``config/`` or the two book scripts. Every name is built from parts, so this
file never matches itself (and is the only file in ``tests/`` that may name them).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

import polymake.events as events_pkg
from polymake.events import UnknownEventTypeError, parse_event

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
GOLDEN = TESTS / "fixtures" / "events" / "golden"
THIS_FILE = Path(__file__).resolve()


def _j(*parts: str) -> str:
    return "".join(parts)


# Identifiers: matched as plain substrings.
IDENTIFIERS: tuple[str, ...] = (
    _j("Book", "Snapshot"),
    _j("Book", "Delta"),
    _j("Book", "Meta"),
    _j("Level", "Change"),
    _j("strip_", "book_raw"),
    _j("retain_raw_", "book_events"),
    _j("record_raw_", "frames"),
    _j("RawBook", "Frame"),
    _j("raw_", "frames"),
    _j("raw_book_", "events"),
    _j("Scope", "Config"),
    _j("top_n_", "per_game"),
    _j("min_", "liquidity"),
    _j("moneyline_", "types"),
    _j("tokens_per_", "market"),
    _j("_top_", "lines"),
    _j("_rank_", "key"),
    _j("book_body_", "share"),
    _j("Drift", "Backstop"),
    _j("drift_", "backstop"),
    _j("min_resync_", "interval"),
    _j("BBO_", "MISMATCH"),
    _j("CROSSED_", "BOOK"),
    _j("bbo_", "mismatch"),
    _j("drift_", "cases"),
)
# Event type strings: matched only as quoted literals.
QUOTED_TYPES: tuple[str, ...] = (
    _j("book", ".snapshot"),
    _j("book", ".delta"),
    _j("book", ".raw_frame"),
)
QUOTED_NEEDLES: tuple[str, ...] = tuple(q + t + q for t in QUOTED_TYPES for q in ('"', "'"))

IDENTIFIER_RES = tuple(re.compile(rf"(?<![A-Za-z0-9_]){n}(?![A-Za-z0-9_])") for n in IDENTIFIERS)
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache"}


def _scanned_files() -> list[Path]:
    files = [ROOT / "scripts" / "bench_book_store.py", ROOT / "scripts" / "check_mirror.py"]
    for root in (ROOT / "src", TESTS, ROOT / "config"):
        files.extend(
            p
            for p in root.rglob("*")
            if p.is_file() and not SKIP_DIRS & set(p.parts) and p.suffix != ".pyc"
        )
    return sorted(p for p in files if p.resolve() != THIS_FILE)


def _hits(text: str) -> list[str]:
    found = [n for n, rx in zip(IDENTIFIERS, IDENTIFIER_RES, strict=True) if rx.search(text)]
    found.extend(n for n in QUOTED_NEEDLES if n in text)
    return found


def test_scan_covers_the_expected_trees() -> None:
    assert (ROOT / "scripts" / "bench_book_store.py").exists()
    assert (ROOT / "scripts" / "check_mirror.py").exists()
    rels = {str(p.relative_to(ROOT)) for p in _scanned_files()}
    assert "scripts/bench_book_store.py" in rels
    assert "scripts/check_mirror.py" in rels
    assert any(r.startswith("src/polymake/events/") for r in rels)
    assert any(r.startswith("tests/events/") for r in rels)
    assert any(r.startswith("config/") for r in rels)
    assert "tests/test_removed_names.py" not in rels


def test_needles_are_not_written_literally_in_this_file() -> None:
    assert _hits(THIS_FILE.read_text(encoding="utf-8")) == []


def test_no_file_names_a_removed_identifier_or_event_type() -> None:
    hits: dict[str, list[str]] = {}
    for path in _scanned_files():
        found = _hits(path.read_text(encoding="utf-8", errors="ignore"))
        if found:
            hits[str(path.relative_to(ROOT))] = found
    assert hits == {}


def test_hits_use_word_boundaries() -> None:
    assert _hits("x = " + _j("Book", "Delta")) != []
    assert _hits(_j("My", "Book", "Delta", "Payload")) == []
    assert _hits(_j("'book", ".delta'")) != []
    assert _hits(_j("book", ".delta_extra")) == []


# ---- registry and exports ------------------------------------------------------------


@pytest.mark.parametrize("legacy", [_j("book", ".delta"), _j("book", ".snapshot")])
def test_parse_event_rejects_legacy_types(legacy: str) -> None:
    body: dict[str, Any] = json.loads((GOLDEN / "book.band_delta.json").read_text(encoding="utf-8"))
    body["type"] = legacy
    with pytest.raises(UnknownEventTypeError):
        parse_event(json.dumps(body))


@pytest.mark.parametrize("name", [n for n in IDENTIFIERS if n[0].isupper()])
def test_package_does_not_export_removed_names(name: str) -> None:
    assert not hasattr(events_pkg, name)
    assert name not in events_pkg.__all__


def test_legacy_payload_names_are_gone() -> None:
    import polymake.events.marketdata as md

    for stem in ("Snapshot", "Delta"):
        for name in (_j("Book", stem), _j("Book", stem, "Payload")):
            assert not hasattr(events_pkg, name)
            assert not hasattr(md, name)


def test_price_level_if_present_is_the_band_one() -> None:
    import polymake.events.marketdata as md
    from polymake.events import book

    for owner in (events_pkg, md):
        level = getattr(owner, "PriceLevel", None)
        assert level is None or level is book.PriceLevel


@pytest.mark.parametrize("name", ["book.snapshot.json", "book.delta.json"])
def test_deleted_goldens_do_not_exist(name: str) -> None:
    assert not (GOLDEN / name).exists()
