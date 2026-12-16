"""R4: docs/runbook-phase1.md carries every item of the book-storage runbook step."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

RUNBOOK = Path(__file__).resolve().parents[1] / "docs" / "runbook-phase1.md"


@pytest.fixture(scope="module")
def text() -> str:
    return RUNBOOK.read_text(encoding="utf-8")


def _lines(text: str) -> list[str]:
    return text.splitlines()


def test_fresh_data_dir_not_old_capture_paths(text: str) -> None:
    # The old paths may be named (as archives), but a fresh data_dir section must exist.
    assert re.search(r"fresh\s+`?data_dir`?", text, re.IGNORECASE)
    assert "/Volumes/poly/polymake-3h" in text
    assert "/Volumes/poly/polymake-nex" in text
    assert re.search(r"(neither|not|never|do not|don't)[^\n]*(reuse|point|use)", text, re.I)
    # No data_dir assignment may point at either old capture.
    for line in _lines(text):
        if re.match(r"\s*data_dir\s*=", line):
            assert "polymake-3h" not in line
            assert "polymake-nex" not in line


def test_o1_tag(text: str) -> None:
    assert "store-format-1" in text


def test_reading_format_1_archives(text: str) -> None:
    assert "sqlite3 -readonly" in text
    assert "git checkout store-format-1" in text
    # both archive paths are covered by the reading instructions
    assert "polymake-3h" in text
    assert "polymake-nex" in text


@pytest.mark.parametrize(
    "key",
    ["book_bytes_per_day", "seq_gap", "unsequenced_entry", "mirror", "book_mismatch_at_seq"],
)
def test_report_keys(text: str, key: str) -> None:
    assert key in text


def test_post_run_mirror_procedure(text: str) -> None:
    assert re.search(r"mirror counters", text, re.IGNORECASE)
    assert "scripts/spike_capture.py" in text
    assert re.search(r"30[\s-]*(minute|min)", text, re.IGNORECASE)
    assert "scripts/check_mirror.py" in text
    assert "both_books" in text
    # order: counters, capture, check, decision
    i_cap = text.index("scripts/spike_capture.py")
    i_chk = text.index("scripts/check_mirror.py")
    i_dec = text.index("both_books", i_chk)
    assert i_cap < i_chk < i_dec


def test_retention(text: str) -> None:
    assert "book_retention" in text
    assert "retention_interval" in text
    assert re.search(r"1[\s-]*day", text, re.IGNORECASE)
    assert re.search(r"lower bound", text, re.IGNORECASE)
    assert re.search(r"clock", text, re.IGNORECASE)
    assert re.search(r"forward", text, re.IGNORECASE)
    assert re.search(r"jump", text, re.IGNORECASE)
    assert re.search(r"recent", text, re.IGNORECASE)


def test_benchmark_on_the_drive(text: str) -> None:
    assert "scripts/bench_book_store.py" in text
    assert "--dir" in text


def test_md9_raw_section_gone(text: str) -> None:
    assert "MD9" not in text
    assert not re.search(r"^#+\s.*\braw\b", text, re.IGNORECASE | re.MULTILINE)


def test_no_raw_retention_key(text: str) -> None:
    key = "_".join(["retain", "raw", "book", "events"])
    assert key not in text
    assert "retain_raw" not in text


def test_legacy_share_query_gone(text: str) -> None:
    assert "sum(length(body))" not in text
    assert not re.search(r"share query", text, re.IGNORECASE)
    assert "GROUP BY type" not in text


def test_no_command_sets_live_flag(text: str) -> None:
    flag = "POLYMAKE" + "_" + "LIVE"
    pattern = re.compile(rf"\b{flag}\s*=|\bexport\s+{flag}\b|\benv\s+{flag}\b")
    offenders = [line for line in _lines(text) if pattern.search(line)]
    assert offenders == []
