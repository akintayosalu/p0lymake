"""The scoring run: one ``SmartWalletSet`` per configured scorer (plan phase2-wallets, S9).

Pure apart from the injected clock. The history is cut once at ``as_of`` and every
scorer sees the same cut; the run sets ``capped`` from ``History.capped`` (OP10).
"""

from __future__ import annotations

from datetime import datetime

from polymake.contracts.clock import Clock
from polymake.events.primitives import Component
from polymake.events.wallet import SmartWalletSet, SmartWalletSetPayload
from polymake.wallets.config import WalletsConfig
from polymake.wallets.history import History, cut
from polymake.wallets.scorers import resolve

__all__ = ["score_all"]


def score_all(
    history: History,
    cfg: WalletsConfig,
    *,
    as_of: datetime | None = None,
    clock: Clock,
) -> list[SmartWalletSet]:
    """Score ``history`` cut at ``as_of`` (default ``clock.now()``) with each ref in order.

    Raises ``ValueError`` if ``as_of`` is after ``clock.now()`` (a future cut would be
    mislabelled) or if a resolved scorer's id and version differ from its ref.
    """
    now = clock.now()
    at = now if as_of is None else as_of
    if at > now:
        raise ValueError(f"as_of {at.isoformat()} is after now {now.isoformat()}")
    data = cut(history, at)
    candidates = len(data.positions.keys() | data.trades.keys())
    events: list[SmartWalletSet] = []
    for ref in cfg.scorers:
        scorer = resolve(ref)
        if (scorer.definition_id, scorer.version) != (ref.definition_id, ref.version):
            raise ValueError(
                f"registry maps {ref.definition_id}@{ref.version} to a scorer that reports "
                f"{scorer.definition_id}@{scorer.version}"
            )
        wallets = tuple(
            w.model_copy(update={"capped": w.wallet in history.capped})
            for w in scorer.score(data, as_of=at)
        )
        events.append(
            SmartWalletSet(
                ts=now,
                source=Component.WALLETS,
                payload=SmartWalletSetPayload(
                    definition_id=scorer.definition_id,
                    version=scorer.version,
                    as_of=at,
                    candidates=candidates,
                    wallets=wallets,
                ),
            )
        )
    return events
