"""M8: offline mirror check ``scripts/check_mirror.py`` (plan phase1-book-storage.md, M8; BS21).

The script is run as ``python -I scripts/check_mirror.py <ws.jsonl> [--neg-risk MAP.json]`` in a
subprocess. Pinned CLI and output contract (the implementer must match it):

* Positional argument: a ``ws.jsonl`` capture in the ``scripts/spike_capture.py`` format
  (``recv_ns``, ``conn``, ``dir``, ``data``). Optional ``--neg-risk MAP.json``: a JSON object of
  condition id -> bool (plan M8). Without a mapping the class is ``unknown``.
* Exit code 0 on success. Reads only; writes no file; no network.
* One line per market on stdout, whitespace-separated ``key=value`` tokens, exactly::

      market=<id> class=<neg_risk|binary|unknown> a_ok=<n> a_violation=<n>
          b_ok=<n> b_violation=<n> b_skew=<n> c_ok=<n> c_violation=<n>

  (all on ONE line, single spaces; <id> is the condition id)

  (a) counts entry pairs (a pair is ok when its two token entries mirror, an unmatched
  entry is a violation), (b) counts nearest ``book`` pairs with equal ``timestamp``
  (a consecutive pair with different
  timestamps counts under ``b_skew``, not ``b_violation``), (c) counts frames at which the
  independently rebuilt books mirror. Other lines may be printed; only lines starting with
``market=`` are parsed.

Synthetic NEX-shaped captures are a real ``snapshot_check.jsonl`` slice plus ``epoch`` and
``seq`` added in test code (``tests/fixtures/README.md``); both entries of a frame share one
``seq``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_mirror.py"
FIXTURES = ROOT / "tests" / "fixtures" / "clob_ws"
DUMP = FIXTURES / "game_nfl_car_tb_initial_dump.jsonl"
SNAP = FIXTURES / "snapshot_check.jsonl"
NEX_SESSION = FIXTURES / "nex_session.jsonl"

RECONNECT_MARKET = "0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184"
SKEW_MARKET = "0xab439ee176ba20c4223847b1652e163e706c2b27e41a0e7910bf048e31b3e110"
RECONNECT = FIXTURES / "reconnect.jsonl"
DUMP_MARKET = "0xe5b053ad780524af3cb1789a70e5269db7cd9ecbe1f25b4d4f02bce3ed896bbc"
SNAP_MARKET = "0x44af95c871127be21c2a6879c7887001f43b8d6789a6a884ab91f0b4c172493a"
EPOCH = "6f1c2f7a-0a54-4b8e-9d1d-3a1f2c0e7b11"
KEYS = ("a_ok", "a_violation", "b_ok", "b_violation", "b_skew", "c_ok", "c_violation")
LINE = re.compile(r"^market=(\S+) class=(\S+)((?: \w+=\d+)+)$")


def run(path: Path, *extra: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(path), *extra],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=cwd,
        check=False,
    )


def parse(stdout: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for line in stdout.splitlines():
        if not line.startswith("market="):
            continue
        m = LINE.match(line.strip())
        assert m, f"unparseable market line: {line!r}"
        row: dict[str, Any] = {"class": m.group(2)}
        for kv in m.group(3).split():
            k, v = kv.split("=")
            row[k] = int(v)
        assert set(KEYS) <= set(row), line
        out[m.group(1)] = row
    return out


def read_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def write_lines(path: Path, lines: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines))


def synthetic_nex(tmp_path: Path) -> Path:
    """Two subscribe-reply books, price_change frames 3..10 with epoch/seq, then two later books."""
    src = read_lines(SNAP)
    out: list[dict[str, Any]] = []
    seq = 0
    for i in [0, 1, *range(3, 11), 11, 12]:
        line = dict(src[i])
        if i in range(3, 11):
            frame = json.loads(line["data"])
            seq += 1
            for entry in frame["price_changes"]:
                entry["epoch"] = EPOCH
                entry["seq"] = seq
            line["data"] = json.dumps(frame, separators=(",", ":"))
        out.append(line)
    path = tmp_path / "ws.jsonl"
    write_lines(path, out)
    return path


def mutate_one_size(path: Path) -> Path:
    """Copy of the capture with one price_change entry's size changed (criterion 3)."""
    lines = read_lines(path)
    for line in lines:
        if line["dir"] != "recv" or "price_changes" not in line["data"]:
            continue
        frame = json.loads(line["data"])
        entry = frame["price_changes"][0]
        entry["size"] = str(float(entry["size"]) + 1)
        line["data"] = json.dumps(frame, separators=(",", ":"))
        break
    out = path.with_name("mutated") / "ws.jsonl"
    out.parent.mkdir()
    write_lines(out, lines)
    return out


# --- criterion 1: the initial dump ---------------------------------------------------------------


def test_initial_dump_b_has_no_violation(tmp_path: Path) -> None:
    res = run(DUMP, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    rows = parse(res.stdout)
    assert set(rows) == {DUMP_MARKET}
    row = rows[DUMP_MARKET]
    assert row["b_violation"] == 0
    assert row["b_ok"] == 1
    assert row["a_ok"] == 0 and row["a_violation"] == 0  # no price_change frames in the dump
    assert row["class"] == "unknown"


def test_unsequenced_old_engine_capture_pairs_by_position(tmp_path: Path) -> None:
    res = run(SNAP, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    row = parse(res.stdout)[SNAP_MARKET]
    assert row["a_ok"] == 8 and row["a_violation"] == 0
    assert row["b_violation"] == 0 and row["b_ok"] >= 1


# --- criterion 2: NEX session -------------------------------------------------------------------


def check_all_three_print_per_market(
    res: subprocess.CompletedProcess[str],
) -> dict[str, dict[str, Any]]:
    assert res.returncode == 0, res.stderr
    rows = parse(res.stdout)
    assert rows
    for row in rows.values():
        assert row["a_ok"] + row["a_violation"] > 0
        assert row["b_ok"] + row["b_violation"] > 0
        assert row["c_ok"] + row["c_violation"] > 0
    return rows


def test_nex_session_fixture_prints_all_three_checks(tmp_path: Path) -> None:
    if not NEX_SESSION.exists():
        pytest.skip("tests/fixtures/clob_ws/nex_session.jsonl not created yet (F1)")
    check_all_three_print_per_market(run(NEX_SESSION, cwd=tmp_path))


def test_synthetic_nex_capture_prints_all_three_checks(tmp_path: Path) -> None:
    rows = check_all_three_print_per_market(run(synthetic_nex(tmp_path), cwd=tmp_path))
    assert set(rows) == {SNAP_MARKET}
    row = rows[SNAP_MARKET]
    assert (row["a_ok"], row["a_violation"]) == (8, 0)
    assert row["b_violation"] == 0 and row["b_ok"] == 2  # the subscribe pair and the later pair
    assert row["c_violation"] == 0 and row["c_ok"] > 0


# --- criterion 3: one changed size ---------------------------------------------------------------


def test_one_changed_size_is_exactly_one_a_violation(tmp_path: Path) -> None:
    mutated = mutate_one_size(synthetic_nex(tmp_path))
    res = run(mutated, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    row = parse(res.stdout)[SNAP_MARKET]
    assert row["a_violation"] == 1
    assert row["a_ok"] == 7


def test_one_changed_size_unsequenced_capture(tmp_path: Path) -> None:
    res = run(mutate_one_size(snap_copy(tmp_path)), cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    assert parse(res.stdout)[SNAP_MARKET]["a_violation"] == 1


def snap_copy(tmp_path: Path) -> Path:
    path = tmp_path / "snap.jsonl"
    path.write_text(SNAP.read_text())
    return path


def test_unmatched_sequenced_entry_is_a_violation(tmp_path: Path) -> None:
    """Dropping one token's entry leaves its seq partner unmatched: exactly one violation."""
    lines = read_lines(synthetic_nex(tmp_path))
    for line in lines:
        if line["dir"] == "recv" and "price_changes" in line["data"]:
            frame = json.loads(line["data"])
            frame["price_changes"] = frame["price_changes"][:1]
            line["data"] = json.dumps(frame, separators=(",", ":"))
            break
    path = tmp_path / "unmatched" / "ws.jsonl"
    path.parent.mkdir()
    write_lines(path, lines)
    row = parse(run(path, cwd=tmp_path).stdout)[SNAP_MARKET]
    assert row["a_violation"] == 1
    assert row["a_ok"] == 7


def test_pairing_is_by_seq_not_position(tmp_path: Path) -> None:
    """Swapping the two entries within a frame still pairs (same seq): no violation."""
    lines = read_lines(synthetic_nex(tmp_path))
    for line in lines:
        if line["dir"] == "recv" and "price_changes" in line["data"]:
            frame = json.loads(line["data"])
            frame["price_changes"].reverse()
            line["data"] = json.dumps(frame, separators=(",", ":"))
    path = tmp_path / "swapped" / "ws.jsonl"
    path.parent.mkdir()
    write_lines(path, lines)
    row = parse(run(path, cwd=tmp_path).stdout)[SNAP_MARKET]
    assert (row["a_ok"], row["a_violation"]) == (8, 0)


# --- negRisk class -------------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "expected"), [(True, "neg_risk"), (False, "binary")])
def test_neg_risk_mapping_sets_class(tmp_path: Path, value: bool, expected: str) -> None:
    mapping = tmp_path / "neg_risk.json"
    mapping.write_text(json.dumps({SNAP_MARKET: value}))
    res = run(synthetic_nex(tmp_path), "--neg-risk", str(mapping), cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    assert parse(res.stdout)[SNAP_MARKET]["class"] == expected


def test_market_missing_from_mapping_is_unknown(tmp_path: Path) -> None:
    mapping = tmp_path / "neg_risk.json"
    mapping.write_text(json.dumps({"0xother": True}))
    res = run(synthetic_nex(tmp_path), "--neg-risk", str(mapping), cwd=tmp_path)
    assert parse(res.stdout)[SNAP_MARKET]["class"] == "unknown"


# --- hygiene -------------------------------------------------------------------------------------


def test_exit_zero_writes_nothing_and_leaves_input_unchanged(tmp_path: Path) -> None:
    capture = synthetic_nex(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    before_input = (capture.read_bytes(), capture.stat().st_mtime_ns)
    before_dir = sorted(p.name for p in tmp_path.iterdir())
    res = run(capture, cwd=work)
    assert res.returncode == 0, res.stderr
    assert list(work.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == before_dir
    assert (capture.read_bytes(), capture.stat().st_mtime_ns) == before_input


def test_script_has_no_network_imports() -> None:
    text = SCRIPT.read_text()
    imports = re.findall(r"^\s*(?:import|from)\s+([\w.]+)", text, flags=re.MULTILINE)
    banned = {
        "socket",
        "ssl",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "websockets",
        "polymake",
    }
    assert not {i.split(".")[0] for i in imports} & banned


# --- review fixes: reconnect reset, book timestamp skew, missing asset_id, bad mapping ---------


def _reconnect_capture(tmp_path: Path, books: list[int], *, same_conn: bool) -> Path:
    """Conn 1 sends snapshot_check lines 0 and 1; a reconnect follows (events from the
    reconnect fixture); conn 2 sends the snapshot_check lines in ``books``."""
    snap = read_lines(SNAP)
    events = [x for x in read_lines(RECONNECT) if x["dir"] == "event" and x["conn"] == 2]
    lines = [snap[0], snap[1], *events[:2], *(snap[i] for i in books)]
    lines = [dict(x) for x in lines]
    for line in lines[4:]:
        line["conn"] = 2
    if same_conn:
        for line in lines:
            line["conn"] = 1
    path = tmp_path / ("same_conn" if same_conn else "new_conn") / "ws.jsonl"
    path.parent.mkdir()
    write_lines(path, lines)
    return path


def test_reconnect_fixture_has_no_c_violation(tmp_path: Path) -> None:
    res = run(RECONNECT, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    assert parse(res.stdout)[RECONNECT_MARKET]["c_violation"] == 0


@pytest.mark.parametrize("same_conn", [False, True])
def test_reconnect_or_open_event_resets_rebuilt_books(tmp_path: Path, same_conn: bool) -> None:
    """Conn 2's books (lines 11, 12) differ from conn 1's and arrive one token at a time."""
    path = _reconnect_capture(tmp_path, [11, 12], same_conn=same_conn)
    res = run(path, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    row = parse(res.stdout)[SNAP_MARKET]
    assert row["c_violation"] == 0
    assert row["b_violation"] == 0 and row["b_ok"] == 2


@pytest.mark.parametrize("same_conn", [False, True])
def test_reconnect_or_open_event_clears_pending_book_pair(tmp_path: Path, same_conn: bool) -> None:
    """Token one's book before the reconnect and token two's after never form a pair."""
    capture = _reconnect_capture(tmp_path, [12], same_conn=same_conn)
    lines = read_lines(capture)
    del lines[1]  # keep only the first token's book before the reconnect
    write_lines(capture, lines)
    res = run(capture, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    row = parse(res.stdout)[SNAP_MARKET]
    assert row["b_ok"] + row["b_violation"] + row["b_skew"] == 0


def test_different_timestamp_book_pair_is_skew_not_violation(tmp_path: Path) -> None:
    res = run(SNAP, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    rows = parse(res.stdout)
    assert rows[SKEW_MARKET]["b_violation"] == 0
    assert rows[SKEW_MARKET]["b_skew"] == 1
    assert rows[SKEW_MARKET]["b_ok"] == 0
    assert rows[SNAP_MARKET]["b_skew"] == 0


def test_entries_and_books_without_string_asset_id_are_skipped(tmp_path: Path) -> None:
    lines = read_lines(synthetic_nex(tmp_path))
    bad_book: dict[str, Any] = {
        "market": SNAP_MARKET,
        "event_type": "book",
        "timestamp": "1",
        "bids": [],
        "asks": [],
    }
    bad_changes: dict[str, Any] = {
        "market": SNAP_MARKET,
        "event_type": "price_change",
        "timestamp": "2",
        "price_changes": [
            {"price": "0.5", "size": "10", "side": "BUY", "best_bid": "0.5", "best_ask": "0.6"},
            {"asset_id": 123, "price": "0.5", "size": "10", "side": "SELL"},
        ],
    }
    base = lines[-1]
    for msg in (bad_book, bad_changes):
        lines.append({**base, "data": json.dumps(msg, separators=(",", ":"))})
    path = tmp_path / "noasset" / "ws.jsonl"
    path.parent.mkdir()
    write_lines(path, lines)
    res = run(path, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    assert "None" not in res.stdout
    rows = parse(res.stdout)
    assert set(rows) == {SNAP_MARKET}
    row = rows[SNAP_MARKET]
    assert (row["a_ok"], row["a_violation"]) == (8, 0)
    assert row["c_violation"] == 0 and row["c_ok"] > 0


@pytest.mark.parametrize("bad", ["yes", 1, None])
def test_non_boolean_neg_risk_value_warns_and_is_unknown(tmp_path: Path, bad: object) -> None:
    mapping = tmp_path / "neg_risk.json"
    mapping.write_text(json.dumps({SNAP_MARKET: bad}))
    res = run(synthetic_nex(tmp_path), "--neg-risk", str(mapping), cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    assert res.stderr.strip() != ""
    assert parse(res.stdout)[SNAP_MARKET]["class"] == "unknown"
