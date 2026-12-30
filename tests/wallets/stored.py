"""``StoredWallets`` over a list of events, numbered in order."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any, cast

from polymake.contracts.store import StoredEvent
from polymake.events.base import EventBase
from polymake.wallets.stored import StoredWallets

from ..conftest import T0


async def index_of(events: Sequence[EventBase]) -> StoredWallets:
    rows = {
        i: StoredEvent(seq=i, recorded_at=T0, event=cast(Any, e)) for i, e in enumerate(events, 1)
    }

    async def replay() -> AsyncIterator[StoredEvent]:
        for row in rows.values():
            yield row

    async def read(seqs: Sequence[int]) -> list[StoredEvent]:
        return [rows[s] for s in seqs]

    return await StoredWallets.index(replay(), read)
