"""The research history's cut-offs over a temporary wallets store."""

from __future__ import annotations

import asyncio
from pathlib import Path

from polymake.store.sqlite import SqliteEventStore
from research._common import load_history
from tests.conftest import FixedClock
from tests.explorer.golden import DAY, NOW, WD, A, B, C, E, H, wallet_events


def test_a_later_fetch_counts_only_for_wallets_already_known(tmp_path: Path) -> None:
    """At the cut-off A is known by a trades fetch; its H-old fetch and the other wallets'
    come later."""
    path = tmp_path / "wallets.sqlite"

    async def write() -> None:
        store = await SqliteEventStore.open(path, clock=FixedClock(NOW))
        try:
            await store.append_many(wallet_events())
        finally:
            await store.close()

    asyncio.run(write())
    cutoff = NOW - 2 * DAY
    at_cutoff, before = asyncio.run(load_history(path, until=cutoff))
    known, newest = asyncio.run(load_history(path, known_by=cutoff))
    everyone, _ = asyncio.run(load_history(path))
    assert (before, newest) == (NOW - 4 * DAY, NOW - H)
    assert set(at_cutoff.trades) == set(known.trades) == {A}
    assert known.trades[A] == everyone.trades[A] and len(known.trades[A]) > len(at_cutoff.trades[A])
    assert set(everyone.trades) == {A, B, C, WD, E}
    assert known.closes == everyone.closes != {}
