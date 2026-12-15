"""RN5 criterion 6: a real 180 s smoke run. ``@pytest.mark.live``; excluded by default.

Hits real Gamma and the CLOB WebSocket. Writes only under ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from polymake.events import FeedStatus, FeedStatusKind, parse_event
from polymake.runner import RunnerConfig, SessionDeps, SystemClock, run_session

pytestmark = pytest.mark.live


async def test_live_session_records_for_180s(tmp_path: Path) -> None:
    from polymake.discovery.gamma_client import HttpGammaClient
    from polymake.marketdata.transport import WebsocketsTransport

    cfg = RunnerConfig(data_dir=tmp_path / "data", min_free_disk_gb=Decimal(0))
    stop = asyncio.Event()
    async with HttpGammaClient(cfg.discovery) as gamma:
        deps = SessionDeps(
            run_id=uuid4(),
            clock=SystemClock(),
            gamma=gamma,
            ws=WebsocketsTransport(cfg.marketdata),
            stop=stop,
        )
        task = asyncio.create_task(run_session(cfg, deps))
        await asyncio.sleep(180)
        stop.set()
        assert await asyncio.wait_for(task, 120) == 0

    (store_file,) = [p for p in cfg.data_dir.glob("*.sqlite")]
    con = sqlite3.connect(f"file:{store_file}?mode=ro", uri=True)
    try:
        counts = dict(con.execute("SELECT type, count(*) FROM events GROUP BY type"))
        band_snapshots = con.execute("SELECT count(*) FROM book_event WHERE is_snapshot = 1")
        n_band_snapshots = int(band_snapshots.fetchone()[0])
    finally:
        con.close()
    assert counts.get("market.discovered", 0) >= 1
    # Band events live in the book tables, not in ``events`` (plan M5 criterion 20).
    assert n_band_snapshots >= 1
    assert not [t for t in counts if str(t).startswith("book.")]
    con = sqlite3.connect(f"file:{store_file}?mode=ro", uri=True)
    try:
        bodies = [b for (b,) in con.execute("SELECT body FROM events WHERE type = 'feed.status'")]
    finally:
        con.close()
    kinds = {cast(FeedStatus, parse_event(b)).payload.kind for b in bodies}
    assert FeedStatusKind.STARTED in kinds
    assert FeedStatusKind.STOPPED in kinds

    (run_dir,) = list((cfg.data_dir / "runs").iterdir())
    last = json.loads((run_dir / "measure.jsonl").read_text().splitlines()[-1])
    assert last["final"] is True
    assert last["store_bytes"] > 0
