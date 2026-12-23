"""The heartbeat that drives time-based checks (watchers).

Emitted by the composition root (live: every 10 s) or the replay driver (synthetic). It is
not registered, so the event store refuses it: ticks are never stored.

Plan: docs/plans/phase4-paper.md section 2.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from polymake.events.base import EventBase

__all__ = ["Tick", "TickPayload"]


class TickPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Tick(EventBase):
    type: Literal["clock.tick"] = "clock.tick"
    schema_version: Literal[1] = 1
    payload: TickPayload = TickPayload()
