"""``polymake-paper status`` restores from a real (temporary) paper store, read-only, and marks
open positions from the band books stored there."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from polymake.events.base import EventBase
from polymake.events.feed import FeedStatus, FeedStatusKind, FeedStatusPayload
from polymake.events.primitives import Component
from polymake.paper import format_status, markets_by_token, status
from polymake.paper_cli import main
from polymake.store.sqlite import SqliteEventStore
from tests.conftest import RUN1, T0, FixedClock, make_band_delta, make_band_snapshot
from tests.paper.scenario import Harness, config, market, seen, smart_set

TOML = """
config_version = 1
wallets_config = "{dir}/wallets.toml"
store_path = "{dir}/paper.sqlite"

[[followings]]
name = "f1"
rule = {{ definition_id = "follow", version = "1" }}
set = {{ definition_id = "sports_pnl", version = "1" }}
"""

NOW = T0 + timedelta(minutes=16, seconds=12)
NAME = "Arsenal vs Chelsea? · Arsenal"
# The position (opened at T0 + 12.5 min): 232.55 tokA at 0.42, cost 97.67, entry fee 3.94.
# At a 0.45 bid: unrealized 3.04, less 4.00 US fee to sell = -0.96 (as in test_engine).
MARKED = "unrealized 3.04 (if sold now -0.96)"
AT_COST = "unrealized -3.94 (if sold now -3.94)"

OWN_BOOK = (
    make_band_snapshot(
        ts=T0 + timedelta(minutes=15), bids=(("0.40", "500"),), asks=(("0.42", "1000"),)
    ),
    make_band_delta(ts=NOW - timedelta(seconds=12), changes=(("BUY", "0.45", "300"),)),
)
# tokB's best ask 0.55 is tokA's 0.45 bid.
SIBLING_BOOK = (
    make_band_snapshot(
        ts=NOW - timedelta(seconds=12),
        token_id="tokB",
        bids=(("0.52", "100"),),
        asks=(("0.58", "100"), ("0.55", "100")),
    ),
)


# own book 40 min old (bid 0.30), sibling fresh: marked from the sibling.
STALE_OWN_FRESH_SIBLING = (
    make_band_snapshot(ts=NOW - timedelta(minutes=40), bids=(("0.30", "100"),)),
    *(e.model_copy(update={"ts": NOW - timedelta(seconds=10)}) for e in SIBLING_BOOK),
)
STALE = "note: no fresh book (newer than 15m) for 1 of 1 open positions, valued at cost; "


def _stopped(ts: datetime) -> FeedStatus:
    payload = FeedStatusPayload(run_id=RUN1, kind=FeedStatusKind.STOPPED)
    return FeedStatus(ts=ts, source=Component.MARKETDATA, payload=payload)


async def _write_store(tmp: Path, *extra: EventBase) -> None:
    h = Harness(config(tmp))
    await h.feed(market(), smart_set(), seen(1))
    store = await SqliteEventStore.open(tmp / "paper.sqlite", clock=FixedClock())
    try:
        await store.append_many([*h.stored, *extra])
    finally:
        await store.close()


def _config(tmp: Path) -> Path:
    path = tmp / "paper.toml"
    path.write_text(TOML.format(dir=tmp))
    return path


def _status(tmp: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    assert main(["status", "--config", str(_config(tmp))], clock=FixedClock(NOW)) == 0
    return capsys.readouterr().out.splitlines()


def test_status_prints_the_restored_portfolio(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    asyncio.run(_write_store(tmp_path))
    before = (tmp_path / "paper.sqlite").stat().st_mtime_ns
    out = "\n".join(_status(tmp_path, capsys))
    assert "== f1" in out and "open 1 / 25" in out and "risk: approved=1" in out
    assert NAME in out and "tokA" not in out and "  soccer: 97.67 / 2,500.00" in out
    assert (tmp_path / "paper.sqlite").stat().st_mtime_ns == before


@pytest.mark.parametrize(
    ("book", "age"),
    [(OWN_BOOK, "12s"), (SIBLING_BOOK, "12s"), (STALE_OWN_FRESH_SIBLING, "10s")],
    ids=["own", "sibling", "stale-own-fresh-sibling"],
)
def test_status_marks_at_the_latest_stored_bid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], book: tuple[EventBase, ...], age: str
) -> None:
    asyncio.run(_write_store(tmp_path, *book))
    lines = _status(tmp_path, capsys)
    row = next(line for line in lines if NAME in line)
    assert f"0.450 · {age} ago" in row
    assert any(MARKED in line for line in lines)
    assert not any(line.startswith("note:") for line in lines)


@pytest.mark.parametrize(
    ("book", "note"),
    [
        ((), STALE + "newest book event: none in the last 2h. Is `polymake-paper run` running?"),
        (
            (make_band_snapshot(ts=NOW - timedelta(minutes=20)),),
            STALE + "newest book event: 20m ago. Is `polymake-paper run` running?",
        ),
        (
            (*OWN_BOOK, _stopped(NOW - timedelta(seconds=5))),
            "note: no usable book for 1 of 1 open positions, valued at cost: the feed "
            "disconnected, resynced or stopped since the last snapshot.",
        ),
    ],
    ids=["no-book", "old-book", "feed-stopped"],
)
def test_status_without_a_fresh_book_values_at_cost(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], book: tuple[EventBase, ...], note: str
) -> None:
    asyncio.run(_write_store(tmp_path, *book))
    lines = _status(tmp_path, capsys)
    row = next(line for line in lines if NAME in line)
    assert " - " in row and "ago" not in row
    assert any(AT_COST in line for line in lines)
    assert [line for line in lines if line.startswith("note:")] == [note]


async def test_status_reads_while_run_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    await _write_store(tmp_path, *OWN_BOOK)
    path = tmp_path / "paper.sqlite"
    writer = await SqliteEventStore.open(path, clock=FixedClock())
    try:
        seq = await writer.last_seq()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        argv = ["status", "--config", str(_config(tmp_path))]
        assert await asyncio.to_thread(main, argv, clock=FixedClock(NOW)) == 0
        assert "0.450 · 12s ago" in capsys.readouterr().out
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        assert await writer.last_seq() == seq
        # no lock left behind: the writer still appends
        await writer.append(_stopped(NOW))
        assert await writer.last_seq() == seq + 1
    finally:
        await writer.close()


@pytest.mark.parametrize(
    ("question", "label"),
    [
        ("Arsenal vs Chelsea?", NAME),
        (
            "Will Arsenal beat Chelsea at the Emirates on Saturday?",
            "Will Arsenal beat Chelsea… · Arsenal",
        ),
        (None, "tokA"),
    ],
)
async def test_position_names(tmp_path: Path, question: str | None, label: str) -> None:
    h = Harness(config(tmp_path))
    await h.feed(market(), smart_set(), seen(1))
    m = market()
    if question is not None:
        info = m.payload.market.model_copy(update={"question": question})
        m = m.model_copy(update={"payload": m.payload.model_copy(update={"market": info})})
    markets = {} if question is None else markets_by_token([m])
    row = next(
        line
        for line in format_status(status(h.engine, markets=markets)).splitlines()
        if "soccer " in line
    )
    assert row.startswith(f"  {label} ")


@pytest.mark.parametrize(
    ("argv", "setup", "code", "message"),
    [
        (["status"], "config", 1, "no paper store"),
        (["status"], "bad", 2, "config_version"),
        (["run"], "bad", 2, "config_version"),
    ],
)
def test_config_and_store_failures(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    setup: str,
    code: int,
    message: str,
) -> None:
    path = _config(tmp_path)
    if setup == "bad":
        path.write_text("config_version = 2\n")
    assert main([*argv, "--config", str(path)]) == code
    assert message in capsys.readouterr().err
    assert not (tmp_path / "paper.sqlite").exists()
