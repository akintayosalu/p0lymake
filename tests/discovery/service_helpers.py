"""Shared fakes and builders for the S12/S13 tests (plan docs/plans/phase1-discovery.md).

- ``ScriptedGammaSource``: serves fixture texts from ``tests/fixtures/gamma/``; records its calls.
- ``RecordingBus``: an ``EventBus`` that records published events and can raise ``BusClosedError``.
- ``expected_poll``: what a first poll must publish, computed from the fixtures with the merged
  pure functions (``extract_observations`` and ``step``), never from ``service.py``.

Fixture source: see ``tests/fixtures/gamma/README.md`` (curated from spike run 20261129T201328Z).
No network, no real clock, no sleeping.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from polymake.contracts.bus import BackpressurePolicy, BusClosedError, E, Subscription
from polymake.discovery.config import DiscoveryConfig
from polymake.discovery.gamma_client import GammaError, GammaResponse
from polymake.discovery.gamma_parse import parse_page, parse_sports
from polymake.discovery.lifecycle import step
from polymake.discovery.mapping import extract_observations
from polymake.discovery.model import (
    DiscoveredOut,
    DiscoveryState,
    LeagueRef,
    Track,
)
from polymake.events import (
    EventBase,
    LifecycleState,
    MarketDiscovered,
    MarketInfo,
    MarketLifecycleChanged,
    OutcomeToken,
    Sport,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "gamma"
NOW = datetime(2026, 11, 29, 20, 30, tzinfo=UTC)
"""Just after the spike capture (20:13Z on 2026-11-29)."""
EMPTY_PAGE = '{"events":[]}'
EMPTY_MARKETS = '{"markets":[]}'
"""The by-id body when none of the asked ids exists: unknown ids are silently omitted (F-ID)."""

S = LifecycleState


def read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# --- the scripted Gamma source ------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    kind: str
    """``"sports"``, ``"list_events"`` or ``"get_markets"``."""
    at: datetime | None = None
    tag_id: int | None = None
    after_cursor: str | None = None
    end_date_max: datetime | None = None
    market_ids: tuple[str, ...] = ()


Listings = Mapping[int, Mapping[str | None, str]]
"""``tag_id`` to ``{after_cursor: body}``; the first page is keyed by ``None``."""


def fixture_listings(cfg: DiscoveryConfig | None = None) -> tuple[str, Listings]:
    """``(sports_text, listings)`` from the curated fixtures: all eight leagues, chained pages."""
    sports_text = read_fixture("sports.json")
    tags = parse_sports(sports_text)
    listings: dict[int, dict[str | None, str]] = {}
    for league in (cfg or DiscoveryConfig()).leagues:
        pages: dict[str | None, str] = {}
        cursor: str | None = None
        n = 1
        while True:
            path = FIXTURES / f"events_{league.code}_p{n}.json"
            if not path.exists():
                break
            text = path.read_text(encoding="utf-8")
            pages[cursor] = text
            cursor = parse_page(text).next_cursor
            if cursor is None:
                break
            n += 1
        if league.code in tags:
            listings[tags[league.code]] = pages
    return sports_text, listings


class ScriptedGammaSource:
    """Returns fixture texts and records every call (``calls``).

    ``get_markets`` returns ``markets_text`` for every call; the default is the realistic F-ID body
    for ids that do not exist, ``{"markets":[]}`` (not a bare list).
    """

    def __init__(
        self,
        *,
        sports_text: str,
        listings: Listings,
        markets_text: str = EMPTY_MARKETS,
        markets_error: GammaError | None = None,
        stamp: Callable[[], datetime] | None = None,
        sports_failures: int = 0,
        failing_tags: set[int] | None = None,
        on_call: Callable[[Call], Awaitable[None]] | None = None,
    ) -> None:
        self.sports_text = sports_text
        self.listings = listings
        self.markets_text = markets_text
        self.markets_error = markets_error
        self.calls: list[Call] = []
        self.sports_failures = sports_failures
        self.failing_tags: set[int] = failing_tags if failing_tags is not None else set()
        self._stamp = stamp
        self._on_call = on_call

    def _record(self, call: Call) -> Call:
        self.calls.append(call)
        return call

    def _at(self) -> datetime | None:
        return None if self._stamp is None else self._stamp()

    async def get_sports(self) -> GammaResponse:
        call = self._record(Call("sports", at=self._at()))
        if self._on_call is not None:
            await self._on_call(call)
        if self.sports_failures > 0:
            self.sports_failures -= 1
            raise GammaError("scripted /sports failure")
        return GammaResponse(url="scripted://sports", status=200, text=self.sports_text)

    async def list_events(
        self, *, tag_id: int, after_cursor: str | None, end_date_max: datetime | None
    ) -> GammaResponse:
        call = self._record(
            Call(
                "list_events",
                at=self._at(),
                tag_id=tag_id,
                after_cursor=after_cursor,
                end_date_max=end_date_max,
            )
        )
        if self._on_call is not None:
            await self._on_call(call)
        if tag_id in self.failing_tags:
            raise GammaError(f"scripted listing failure for tag {tag_id}")
        pages = self.listings.get(tag_id, {})
        text = pages.get(after_cursor, EMPTY_PAGE)
        return GammaResponse(url=f"scripted://events/{tag_id}", status=200, text=text)

    async def get_markets(self, *, market_ids: Sequence[str]) -> GammaResponse:
        if not 1 <= len(market_ids) <= 100:
            raise ValueError("1 to 100 ids")
        call = self._record(Call("get_markets", at=self._at(), market_ids=tuple(market_ids)))
        if self._on_call is not None:
            await self._on_call(call)
        if self.markets_error is not None:
            raise self.markets_error
        return GammaResponse(url="scripted://markets", status=200, text=self.markets_text)

    def of_kind(self, kind: str) -> list[Call]:
        return [c for c in self.calls if c.kind == kind]


# --- the recording bus ---------------------------------------------------------------------------


class RecordingBus:
    """Records published events. ``fail_at=n`` raises ``BusClosedError`` on the n-th attempt."""

    def __init__(self, *, fail_at: int | None = None) -> None:
        self.events: list[EventBase] = []
        self.attempts = 0
        self.fail_at = fail_at

    async def publish(self, event: EventBase) -> None:
        self.attempts += 1
        if self.fail_at is not None and self.attempts == self.fail_at:
            raise BusClosedError("scripted: bus closed")
        self.events.append(event)

    def subscribe(
        self,
        *event_types: type[E],
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[E]:
        raise NotImplementedError

    def subscribe_all(
        self,
        *,
        name: str,
        maxsize: int = 1024,
        policy: BackpressurePolicy = BackpressurePolicy.BLOCK,
    ) -> Subscription[EventBase]:
        raise NotImplementedError

    async def close(self, *, drain: bool = True) -> None:
        return None


# --- clocks --------------------------------------------------------------------------------------


class AdvancingClock:
    """Every ``now()`` call returns the current value, records it, then advances 1 microsecond."""

    def __init__(self, start: datetime) -> None:
        self._next = start
        self.history: list[datetime] = []

    def now(self) -> datetime:
        current = self._next
        self.history.append(current)
        self._next = current + timedelta(microseconds=1)
        return current

    def set(self, value: datetime) -> None:
        self._next = value


# --- builders ------------------------------------------------------------------------------------

Signature = tuple[str, str, LifecycleState | None, LifecycleState | None]


def signature(event: EventBase) -> Signature:
    """``(type, market_id, from_state, to_state)``; ids and timestamps are left out."""
    if isinstance(event, MarketDiscovered):
        return (event.type, event.payload.market.market_id, None, None)
    assert isinstance(event, MarketLifecycleChanged), type(event)
    p = event.payload
    return (event.type, p.market_id, p.from_state, p.to_state)


def market_id_of(event: EventBase) -> str:
    return signature(event)[1]


def synthetic_track(
    market_id: str,
    *,
    state: LifecycleState,
    kickoff: datetime | None,
    league: str = "nba",
    sport: Sport = Sport.NBA,
    closed_since: datetime | None = None,
    accepting: bool | None = True,
) -> Track:
    info = MarketInfo(
        market_id=market_id,
        condition_id=f"0xcond-{market_id}",
        slug=f"{league}-synthetic-{market_id}",
        question=f"Will {market_id} win?",
        sport=sport,
        outcomes=(
            OutcomeToken(token_id=f"{market_id}-a", outcome="Yes"),
            OutcomeToken(token_id=f"{market_id}-b", outcome="No"),
        ),
        game_start_at=kickoff,
        liquidity=None,
        event_slug=f"{league}-synthetic",
        accepting_orders=accepting,
        league=league,
    )
    return Track(
        info=info,
        state=state,
        game_start_at=kickoff,
        accepting_orders=accepting,
        closed_since=closed_since,
        last_event_id=None,
    )


def state_of(*tracks: Track) -> DiscoveryState:
    return DiscoveryState(tracks={t.info.market_id: t for t in tracks})


# --- what a first poll over the fixtures must publish -------------------------------------------


@dataclass
class ExpectedPoll:
    """Computed from the fixtures with ``extract_observations`` and ``step`` only."""

    order: list[str] = field(default_factory=lambda: list[str]())
    """Market ids in publish order: (kickoff, market_id), unknown kickoffs last."""
    signatures: dict[str, list[Signature]] = field(
        default_factory=lambda: dict[str, list[Signature]]()
    )
    infos: dict[str, MarketInfo] = field(default_factory=lambda: dict[str, MarketInfo]())
    tracks: dict[str, Track] = field(default_factory=lambda: dict[str, Track]())
    rejected: Counter[str] = field(default_factory=lambda: Counter[str]())

    def flat(self) -> list[Signature]:
        return [s for mid in self.order for s in self.signatures[mid]]


def expected_poll(
    *, cfg: DiscoveryConfig, listings: Listings, sports_text: str, now: datetime
) -> ExpectedPoll:
    tags = parse_sports(sports_text)
    result = ExpectedPoll()
    rows: list[tuple[bool, datetime, str]] = []
    for lg in cfg.leagues:
        tag_id = tags[lg.code]
        items: list[Mapping[str, Any]] = []
        cursor: str | None = None
        pages = listings.get(tag_id, {})
        while cursor in pages:
            page = parse_page(pages[cursor])
            items.extend(page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        league = LeagueRef(code=lg.code, sport=lg.sport, tag_id=tag_id)
        extracted = extract_observations(items, league=league, cfg=cfg)
        result.rejected.update(extracted.rejected)
        for obs in extracted.observations:
            res = step(None, obs, now=now, cfg=cfg)
            if not res.outputs:
                continue
            mid = obs.info.market_id
            sigs: list[Signature] = []
            for out in res.outputs:
                if isinstance(out, DiscoveredOut):
                    sigs.append(("market.discovered", mid, None, None))
                else:
                    sigs.append(("market.lifecycle_changed", mid, out.from_state, out.to_state))
            result.signatures[mid] = sigs
            result.infos[mid] = obs.info
            assert res.track is not None
            result.tracks[mid] = res.track
            kickoff = obs.info.game_start_at
            rows.append((kickoff is None, kickoff or datetime.min.replace(tzinfo=UTC), mid))
    result.order = [mid for _, _, mid in sorted(rows)]
    return result


def dump(events: Sequence[EventBase]) -> str:
    return json.dumps([signature(e) for e in events], default=str)
