"""The scoring run: one ``SmartWalletSet`` per configured scorer (plan phase2-wallets, S9).

Pure apart from the injected clock. The history is cut at ``as_of`` and every scorer sees
the same cut; the run sets ``capped`` from ``History.capped`` (OP10). A run can take the
wallets in parts, so a caller never needs the whole history in memory.
"""

from __future__ import annotations

from datetime import datetime

from polymake.contracts.clock import Clock
from polymake.events.primitives import Component
from polymake.events.wallet import SmartWalletSet, SmartWalletSetPayload, WalletScore
from polymake.wallets.config import WalletsConfig
from polymake.wallets.history import History, cut
from polymake.wallets.scorers import resolve

__all__ = ["ScoringRun", "score_all"]


class ScoringRun:
    """One scoring at ``as_of`` (default ``clock.now()``) with each configured scorer.

    Raises ``ValueError`` if ``as_of`` is after ``clock.now()`` (a future cut would be
    mislabelled) or if a resolved scorer's id and version differ from its ref.
    """

    def __init__(self, cfg: WalletsConfig, *, as_of: datetime | None = None, clock: Clock) -> None:
        self._now = clock.now()
        self._as_of = self._now if as_of is None else as_of
        if self._as_of > self._now:
            raise ValueError(
                f"as_of {self._as_of.isoformat()} is after now {self._now.isoformat()}"
            )
        self._candidates = 0
        self._scorers = [resolve(ref) for ref in cfg.scorers]
        self._selected: list[list[WalletScore]] = [[] for _ in self._scorers]
        for ref, scorer in zip(cfg.scorers, self._scorers, strict=True):
            if (scorer.definition_id, scorer.version) != (ref.definition_id, ref.version):
                raise ValueError(
                    f"registry maps {ref.definition_id}@{ref.version} to a scorer that reports "
                    f"{scorer.definition_id}@{scorer.version}"
                )

    def add(self, history: History) -> None:
        """Score more wallets; each wallet's whole history must come in one call."""
        data = cut(history, self._as_of)
        self._candidates += len(data.positions.keys() | data.trades.keys())
        for scorer, selected in zip(self._scorers, self._selected, strict=True):
            selected += (
                w.model_copy(update={"capped": w.wallet in history.capped})
                for w in scorer.score(data, as_of=self._as_of)
            )

    def sets(self) -> list[SmartWalletSet]:
        """One set per configured scorer, in config order."""
        return [
            SmartWalletSet(
                ts=self._now,
                source=Component.WALLETS,
                payload=SmartWalletSetPayload(
                    definition_id=scorer.definition_id,
                    version=scorer.version,
                    as_of=self._as_of,
                    candidates=self._candidates,
                    wallets=tuple(sorted(selected, key=lambda w: (-w.score, w.wallet))),
                ),
            )
            for scorer, selected in zip(self._scorers, self._selected, strict=True)
        ]


def score_all(
    history: History,
    cfg: WalletsConfig,
    *,
    as_of: datetime | None = None,
    clock: Clock,
) -> list[SmartWalletSet]:
    """Score a whole ``history`` in one go."""
    run = ScoringRun(cfg, as_of=as_of, clock=clock)
    run.add(history)
    return run.sets()
