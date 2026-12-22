"""Event envelope shared by every event type.

Plan: docs/plans/phase1-foundation.md section 2.2 (decision O5).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_validator

from polymake.events.primitives import Component, UtcDatetime

__all__ = ["EventBase", "child_id"]

if TYPE_CHECKING:
    from typing import TypeVar

    _T = TypeVar("_T")

    def _declared_as(tp: type[_T]) -> _T: ...


class EventBase(BaseModel):
    """Frozen envelope. Subclasses narrow ``type``, ``schema_version`` and ``payload``.

    ``ts`` is when the source component created the event (from its injected
    ``Clock``). Exchange or venue timestamps belong in the payload, and the time the
    store recorded an event lives on ``StoredEvent.recorded_at``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: UUID = Field(default_factory=uuid4)
    ts: UtcDatetime
    source: Component
    correlation_id: UUID | None = None
    causation_id: UUID | None = None
    """``event_id`` of the event that caused this one (O5)."""

    @model_validator(mode="before")
    @classmethod
    def _reject_bare_envelope(cls, data: Any) -> Any:
        """``EventBase`` is abstract: only concrete subclasses may be built."""
        if cls is EventBase:
            raise TypeError("EventBase cannot be instantiated directly; use a concrete event")
        return data

    if TYPE_CHECKING:
        # Type-checking only: pydantic never sees these, so a subclass that forgets to
        # declare ``payload`` rejects one (``extra="forbid"``) instead of silently
        # dropping it into a bare ``BaseModel``. They are unannotated so subclasses can
        # narrow them (``Literal`` type/version, concrete payload) without tripping
        # pyright's invariant-override check.
        type = _declared_as(str)
        schema_version = _declared_as(int)
        payload = _declared_as(BaseModel)


def child_id(parent: UUID, tag: str) -> UUID:
    """Deterministic ``event_id`` for an event derived from ``parent``, so a replay of the
    same inputs gives the same ids."""
    return uuid5(parent, tag)
