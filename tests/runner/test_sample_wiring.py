"""R3: ``_sample`` wiring of market-data counters into ``Sample`` and the hourly report.

Criterion 6 of R3 plus the carried ``book_mismatch_at_seq`` (cumulative passthrough). The
market-data service is subclassed so its stats are preloaded and then mutated in place, as
the live service does: a ``Sample`` that aliased those dicts would show no change.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

import polymake.runner as runner
from polymake.marketdata.service import MarketDataService
from polymake.runner import Sample
from tests.discovery.service_helpers import NOW
from tests.runner.session_helpers import empty_gamma, make_rig, quiet_config
from tests.runner.test_measure import T0, row, sample


def test_sample_book_mismatch_at_seq_defaults_to_zero() -> None:
    assert sample().book_mismatch_at_seq == 0
    with pytest.raises(ValueError):
        Sample.model_validate({**sample().model_dump(), "book_mismatch_at_seq": -1})


def test_report_passes_book_mismatch_at_seq_through_cumulatively() -> None:
    a = sample(T0, book_mismatch_at_seq=2)
    b = sample(T0 + timedelta(hours=1), book_mismatch_at_seq=5)
    assert row(a)["book_mismatch_at_seq"] == 2
    assert row(a, b)["book_mismatch_at_seq"] == 5
    assert row(sample())["book_mismatch_at_seq"] == 0


async def test_sample_copies_marketdata_counters_so_hourly_rates_see_the_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live: list[MarketDataService] = []
    sessions: list[runner._Session] = []  # pyright: ignore[reportPrivateUsage]

    class Capturing(runner._Session):  # pyright: ignore[reportPrivateUsage]
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            sessions.append(self)

    class Preloaded(MarketDataService):
        async def start(self) -> None:
            await super().start()
            s = self.stats
            s.resyncs_by_reason["seq_gap"] = 3
            s.dropped_by_reason["out_of_band"] = 10
            s.mirror["binary"] = {"ok": 4, "violation": 1}
            s.mirror["neg_risk"] = {"ok": 0, "violation": 0}
            s.book_mismatch_at_seq = 2
            s.overflow_frames_dropped = 7
            s.overflow_trades_lost = 1
            s.inbound_overflows = 1
            live.append(self)

    monkeypatch.setattr(runner, "MarketDataService", Preloaded)
    monkeypatch.setattr(runner, "_Session", Capturing)
    cfg = quiet_config(tmp_path / "data")
    rig = make_rig(cfg, gamma=empty_gamma(cfg, lambda: NOW))
    rig.start()
    await rig.wait_started()
    first = rig.rows()[0]
    assert first["mirror"] == {
        "binary": {"ok": 4, "violation": 1},
        "neg_risk": {"ok": 0, "violation": 0},
    }
    assert first["book_mismatch_at_seq"] == 2
    assert (first["overflow_frames_dropped"], first["overflow_trades_lost"]) == (7, 1)
    assert first["inbound_overflows"] == 1

    s = live[0].stats  # the live service mutates its dicts in place
    s.resyncs_by_reason["seq_gap"] = 9
    s.dropped_by_reason["out_of_band"] = 70
    s.mirror["binary"]["ok"] = 10
    s.book_mismatch_at_seq = 5
    s.overflow_frames_dropped = 8
    before = len(rig.rows())
    await rig.vt.advance(3600)
    rows: list[dict[str, Any]] = rig.rows()
    assert len(rows) == before + 1
    hourly = rows[-1]
    assert hourly["resyncs_per_hour"]["seq_gap"] == 6
    assert hourly["md_dropped_per_hour"]["out_of_band"] == 60
    assert hourly["mirror"]["binary"] == {"ok": 10, "violation": 1}
    assert hourly["book_mismatch_at_seq"] == 5
    assert hourly["overflow_frames_dropped"] == 8
    # The session's first Sample must not alias the live dicts (nested ones included).
    first_sample = sessions[0].history[0]
    assert first_sample.at == NOW
    assert first_sample.mirror["binary"] == {"ok": 4, "violation": 1}
    assert first_sample.resyncs_by_reason["seq_gap"] == 3
    assert first_sample.dropped_by_reason["out_of_band"] == 10
    assert first_sample.book_mismatch_at_seq == 2
    assert await rig.finish() == 0
