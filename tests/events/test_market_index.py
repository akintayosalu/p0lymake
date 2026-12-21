"""C2: `MarketIndex` (plan docs/plans/phase3-signals.md, C2 criteria 1 and 2)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from polymake.events.market import MarketDiscovered, MarketIndex, MarketLifecycleChanged
from polymake.events.primitives import Sport

GOLDEN = Path(__file__).parents[1] / "fixtures/events/golden"
T = datetime(2026, 11, 27, 20, 0, tzinfo=UTC)
T2 = T + timedelta(hours=2)
COND = "0xcond1"


def _golden(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / name).read_text().splitlines()[0])


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.isoformat(timespec="microseconds")


def discovered(start: datetime | None) -> MarketDiscovered:
    d = _golden("market.discovered.json")
    d["payload"]["market"].update(
        game_start_at=_iso(start), league="epl", sports_market_type="moneyline"
    )
    return MarketDiscovered.model_validate(d)


def moved(new_start: datetime | None) -> MarketLifecycleChanged:
    d = _golden("market.lifecycle_changed.kickoff_moved.json")
    d["payload"]["new_game_start_at"] = _iso(new_start)
    return MarketLifecycleChanged.model_validate(d)


def resolved(golden: str, kind: str | None = None) -> MarketLifecycleChanged:
    d = _golden(golden)
    if kind is not None:
        d["payload"].update(resolution_kind=kind, winning_token_id=None, winning_outcome=None)
    return MarketLifecycleChanged.model_validate(d)


def test_kickoff_is_as_applied_so_far_and_unknown_removes_it() -> None:
    index = MarketIndex()
    index.apply(discovered(T))
    before = index.context(COND)
    assert before is not None and before.kickoff_at == T

    index.apply(moved(T2))
    after = index.context(COND)
    assert after is not None and after.kickoff_at == T2
    assert before.kickoff_at == T

    index.apply(moved(None))
    unknown = index.context(COND)
    assert unknown is not None and unknown.kickoff_at is None


def test_context_by_token_carries_market_fields() -> None:
    index = MarketIndex()
    index.apply(moved(T2))  # not discovered yet: ignored
    assert index.context(COND) is None
    index.apply(discovered(T))

    ctx = index.token("tokB")
    assert ctx is not None
    assert (ctx.condition_id, ctx.token_ids, ctx.kickoff_at) == (COND, ("tokA", "tokB"), T)
    assert (ctx.sport, ctx.league, ctx.market_type) == (Sport.SOCCER, "epl", "moneyline")
    assert index.token("tokZ") is None


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([resolved("market.lifecycle_changed.resolved_normal.json")], "won:tokA"),
        ([resolved("market.lifecycle_changed.resolved_fifty_fifty.json")], "half"),
        ([resolved("market.lifecycle_changed.resolved_fifty_fifty.json", "unknown")], None),
        ([moved(T2)], None),
        ([], None),
    ],
)
def test_outcome_from_resolution(
    events: list[MarketLifecycleChanged], expected: str | None
) -> None:
    index = MarketIndex()
    index.apply(discovered(T))
    for e in events:
        index.apply(e)
    assert index.outcome(COND) == expected
