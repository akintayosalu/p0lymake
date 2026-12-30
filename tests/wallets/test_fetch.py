"""S6: seed and incremental positions fetch (plan docs/plans/phase2-wallets.md, step S6).

Fixtures are the recordings in tests/fixtures/data_api/ behind a scripted fake
``DataApiSource`` (no network). Terminal pages, cursors and the odd synthetic row are built
here and are synthetic: recorded pages all carry a live cursor.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from polymake.events.base import EventBase
from polymake.events.primitives import Component
from polymake.events.wallet import (
    PositionRun,
    WalletPosition,
    WalletPositionsFetched,
    WalletPositionsPayload,
)
from polymake.wallets import data_api, fetch
from polymake.wallets.data_api import DataApiError, DataApiResponse, iter_pages
from polymake.wallets.fetch import (
    PAGE_CAP,
    FetchReport,
    fetch_wallet,
    seed,
)
from polymake.wallets.parse import Page, parse_page, parse_position
from polymake.wallets.parse import Row as ParsedRow

from ..conftest import T0, FixedClock
from .stored import index_of

_FIX = Path(__file__).resolve().parent.parent / "fixtures" / "data_api"
W = "0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e"
Row = dict[str, Any]


async def run_fetch(
    src: data_api.DataApiSource, stored: Sequence[EventBase], **kw: Any
) -> tuple[list[WalletPositionsFetched], FetchReport]:
    return await fetch.run_fetch(src, await index_of(stored), **kw)


async def watermarks(events: Sequence[EventBase]) -> dict[str, datetime]:
    return (await index_of(events)).position_marks


def _rows(name: str) -> list[Row]:
    return json.loads((_FIX / f"v2_{name}.json").read_text())["data"]


def _page(rows: list[Row], nxt: str | None) -> str:
    pag = {"has_more": nxt is not None, "next_cursor": nxt}
    return json.dumps({"data": rows, "pagination": pag})


def _chain(*pages: list[Row]) -> list[str]:
    """Pages linked by cursors c1, c2, ...; the last one is a synthetic terminal page."""
    return [_page(r, f"c{i + 1}" if i + 1 < len(pages) else None) for i, r in enumerate(pages)]


class Scripted:
    """Serves ``scripts[key]`` pages, keyed by status (positions) or time_period (leaderboard)."""

    def __init__(self, scripts: dict[str, list[str]], fail_users: frozenset[str] = frozenset()):
        self.scripts = scripts
        self.fail_users = fail_users
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def get(self, path: str, params: Mapping[str, str]) -> DataApiResponse:
        self.calls.append((path, dict(params)))
        if params.get("user") in self.fail_users:
            raise DataApiError("boom", status=503)
        key = params.get("status") or params.get("time_period") or ""
        pages = self.scripts.get(key, [_page([], None)])
        idx = int(params["cursor"][1:]) if "cursor" in params else 0
        return DataApiResponse(url=path, status=200, text=pages[idx])

    def params_for(self, key: str) -> list[dict[str, str]]:
        return [p for _, p in self.calls if (p.get("status") or p.get("time_period")) == key]


def _positions_source(**extra: list[str]) -> Scripted:
    scripts = {
        "REDEEMABLE": _chain(_rows("positions_redeemable")),
        "REDEEMABLE_LOST": _chain(_rows("positions_redeemable_lost")),
        "CLOSED": _chain(_rows("positions_closed_p1"), _rows("positions_closed_p2"), []),
    }
    scripts.update(extra)
    return Scripted(scripts)


# --- seed ------------------------------------------------------------------------


async def test_seed_union_dedupe_first_seen_order_and_top_n() -> None:
    p1, p2 = _rows("leaderboard_sports_p1"), _rows("leaderboard_sports_p2")
    ids1 = [r["user_id"].lower() for r in p1]
    ids2 = [r["user_id"].lower() for r in p2]

    # top_n == len(p1): reads p1 only and sends limit=top_n.
    src = Scripted({"all": _chain(p1, p2, [])})
    assert await seed(src, periods=("all",), top_n=3) == ids1
    assert len(src.calls) == 1
    assert src.calls[0][1]["limit"] == "3"
    assert src.calls[0][1]["category"] == "sports"

    # top_n beyond the data: follows cursors to the synthetic terminal page.
    src = Scripted({"all": _chain(p1, p2, [])})
    assert await seed(src, periods=("all",), top_n=50) == ids1 + ids2
    assert len(src.calls) == 3

    # Two periods sharing a wallet: once, first-seen order (ranks set so order is explicit).
    month = [{**copy.deepcopy(p2[0]), "rank": 1}, {**copy.deepcopy(p1[0]), "rank": 2}]
    src = Scripted({"all": _chain(p1, []), "month": _chain(month, [])})
    got = await seed(src, periods=("all", "month"), top_n=50)
    assert got == [*ids1, ids2[0]]
    assert [c[1]["time_period"] for c in src.calls if "cursor" not in c[1]] == ["all", "month"]


# --- fetch_wallet ----------------------------------------------------------------


async def test_status_runs_order_start_only_on_closed_and_union() -> None:
    src = _positions_source()
    ev = await fetch_wallet(src, W, since=None, known={})
    assert ev is not None
    firsts = [p for _, p in src.calls if "cursor" not in p]
    assert [p["status"] for p in firsts] == ["REDEEMABLE", "REDEEMABLE_LOST", "CLOSED"]
    for p in firsts:
        assert p["user"] == W
        assert (p["sort_by"], p["sort_direction"], p["limit"]) == ("TIMESTAMP", "DESC", "1000")
    assert all("start" not in p for _, p in src.calls)

    pos = {p.token_id: p for p in ev.payload.positions}
    assert len(ev.payload.positions) == len(pos) == 15  # 5 shared lost + 10 closed
    lost_ids = {r["token_id"] for r in _rows("positions_redeemable")}
    assert {pos[i].run for i in lost_ids} == {"REDEEMABLE_LOST"}  # tie: later run wins
    assert all(pos[i].current_price == 0 for i in lost_ids)
    assert ev.payload.since is None and ev.payload.capped is False

    since = T0
    src = _positions_source()
    ev = await fetch_wallet(src, W, since=since, known={})
    assert ev is not None and ev.payload.since == since
    expected = str(int((since - timedelta(days=1)).timestamp()))
    for status, want in (("REDEEMABLE", None), ("REDEEMABLE_LOST", None), ("CLOSED", expected)):
        assert {p.get("start") for p in src.params_for(status)} == {want}


@pytest.mark.parametrize(
    ("lost_delta", "winner"), [(0, "CLOSED"), (-5, "CLOSED"), (5, "REDEEMABLE_LOST")]
)
async def test_cross_run_dedupe_greater_last_event_wins_tie_goes_to_later_run(
    lost_delta: int, winner: str
) -> None:
    closed = copy.deepcopy(_rows("positions_closed_p1")[0])
    lost = {**copy.deepcopy(_rows("positions_redeemable_lost")[0]), "token_id": closed["token_id"]}
    lost["current_price"] = 0.0
    lost["last_event_at"] = closed["last_event_at"] + lost_delta
    src = Scripted(
        {"REDEEMABLE": _chain([]), "REDEEMABLE_LOST": _chain([lost]), "CLOSED": _chain([closed])}
    )
    ev = await fetch_wallet(src, W, since=None, known={})
    assert ev is not None
    (only,) = ev.payload.positions
    assert only.token_id == closed["token_id"]
    assert only.run == winner


async def test_known_rows_are_skipped_but_changed_rows_are_kept() -> None:
    first = await fetch_wallet(_positions_source(), W, since=None, known={})
    assert first is not None
    known = {p.token_id: p for p in first.payload.positions}
    again = await fetch_wallet(_positions_source(), W, since=None, known=known)
    assert again is not None and again.payload.positions == ()

    changed_id = first.payload.positions[0].token_id
    known[changed_id] = known[changed_id].model_copy(update={"total_pnl": 1})
    again = await fetch_wallet(_positions_source(), W, since=None, known=known)
    assert again is not None
    assert [p.token_id for p in again.payload.positions] == [changed_id]


async def test_page_cap_sets_capped_and_keeps_rows_read() -> None:
    base = _rows("positions_closed_p1")[0]
    pages = [
        [
            {
                **copy.deepcopy(base),
                "token_id": str(i + 1),
                "last_event_at": base["last_event_at"] - i,
            }
        ]
        for i in range(PAGE_CAP + 1)
    ]
    src = Scripted({"CLOSED": _chain(*pages)})
    ev = await fetch_wallet(src, W, since=None, known={})
    assert ev is not None
    assert ev.payload.capped is True
    assert len(src.params_for("CLOSED")) == PAGE_CAP
    assert len(ev.payload.positions) == PAGE_CAP


async def test_bad_row_is_skipped_and_counted_and_failed_wallet_yields_none() -> None:
    bad = {**copy.deepcopy(_rows("positions_closed_p1")[0]), "last_event_at": 0}
    good = _rows("positions_closed_p2")[:2]
    scripts = {"CLOSED": _chain([bad, *good])}
    src = Scripted(scripts)
    ev = await fetch_wallet(src, W, since=None, known={})
    assert ev is not None
    assert [p.token_id for p in ev.payload.positions] == [r["token_id"] for r in good]

    other = "0x" + "2" * 40
    board = [{"rank": i + 1, "user_id": u} for i, u in enumerate((W, other))]
    scripts["all"] = _chain(board)
    src = Scripted(scripts, fail_users=frozenset({other}))
    events, report = await run_fetch(
        src, [], periods=("all",), top_n=2, clock=FixedClock(), store_leagues=("*",)
    )
    assert len(events) == 1 and events[0].payload.wallet == W
    assert report.bad_rows == 1
    assert report.failed == 1

    assert await fetch_wallet(src, other, since=None, known={}) is None


# --- watermarks and stored versions -------------------------------------------------


def _event(positions: list[WalletPosition], *, ts_s: int) -> WalletPositionsFetched:
    payload = WalletPositionsPayload(wallet=W, since=None, capped=False, positions=tuple(positions))
    return WalletPositionsFetched(
        ts=T0 + timedelta(seconds=ts_s), source=Component.WALLETS, payload=payload
    )


async def test_watermark_spans_every_stored_event() -> None:
    def exact(name: str) -> list[ParsedRow]:
        return parse_page((_FIX / f"v2_{name}.json").read_text()).rows

    runs: tuple[tuple[ParsedRow, PositionRun], ...] = (
        (exact("positions_closed_p1")[0], "CLOSED"),
        (exact("positions_closed_p1")[1], "CLOSED"),
        (exact("positions_redeemable")[0], "REDEEMABLE"),
    )
    a, b, c = (parse_position(r, run=run) for r, run in runs)
    a2 = a.model_copy(
        update={"total_pnl": a.total_pnl + 1, "last_event_at": a.last_event_at + timedelta(hours=1)}
    )
    e1 = _event([a, b], ts_s=1)
    e2 = _event([a2, c], ts_s=2)
    wm = await watermarks([e1, e2])
    assert wm == {W: max(p.last_event_at for p in (a2, b, c))}
    assert wm[W].tzinfo is not None and wm[W].utcoffset() == UTC.utcoffset(None)
    assert isinstance(wm[W], datetime)


# --- iter_pages switch (C1) ------------------------------------------------------


async def test_iter_pages_yields_page_with_one_parse_per_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polymake.wallets import parse

    calls: list[str] = []
    real = parse.parse_page

    def spy(text: str) -> Page:
        calls.append(text)
        return real(text)

    monkeypatch.setattr(data_api, "parse_page", spy)
    texts = _chain(_rows("positions_closed_p1"), _rows("positions_closed_p2"), [])
    src = Scripted({"CLOSED": texts})
    pages = [
        pg async for pg in iter_pages(src, "/v2/positions", {"status": "CLOSED"}, max_pages=10)
    ]
    assert all(isinstance(pg, Page) for pg in pages)
    assert [pg.next_cursor for pg in pages] == ["c1", "c2", None]
    assert len(pages[0].rows) == 5
    assert calls == texts  # exactly one parse per response


async def test_seed_failure_fails_the_run() -> None:
    class Down:
        async def get(self, path: str, params: Mapping[str, str]) -> DataApiResponse:
            raise DataApiError("down", status=503)

    with pytest.raises(DataApiError):
        await run_fetch(
            Down(), [], periods=("all",), top_n=3, clock=FixedClock(), store_leagues=("*",)
        )


def _board(*wallets: str) -> list[str]:
    return _chain([{"rank": i + 1, "user_id": u} for i, u in enumerate(wallets)])


async def test_no_league_filter_and_rows_by_league() -> None:
    src = Scripted({"all": _board(W), "CLOSED": _chain(_rows("positions_closed_nongame"))})
    events, report = await run_fetch(
        src, [], periods=("all",), top_n=1, clock=FixedClock(), store_leagues=("*",)
    )
    (ev,) = events
    assert "next-ceo-of-nvidia" in {p.event_slug for p in ev.payload.positions}
    assert report.rows_by_league == {"untagged": 1, "nba": len(ev.payload.positions) - 1}
    assert report.capped == 0
    assert report.requests == len(src.calls)


async def test_seed_top_n_between_p1_and_p1_plus_p2_reads_two_pages() -> None:
    p1, p2 = _rows("leaderboard_sports_p1"), _rows("leaderboard_sports_p2")
    ids = [r["user_id"].lower() for r in p1 + p2]
    src = Scripted({"all": _chain(p1, p2, [])})
    assert await seed(src, periods=("all",), top_n=5) == ids[:5]
    assert len(src.calls) == 2


async def test_run_fetch_second_run_is_unchanged_and_stored_wallets_refetch_from_watermark() -> (
    None
):
    other = "0x" + "2" * 40
    scripts = {
        "REDEEMABLE": _chain(_rows("positions_redeemable")),
        "REDEEMABLE_LOST": _chain(_rows("positions_redeemable_lost")),
        "CLOSED": _chain(_rows("positions_closed_p1"), _rows("positions_closed_p2")),
        "all": _board(W),
    }
    clock = FixedClock()
    events1, r1 = await run_fetch(
        Scripted(scripts), [], periods=("all",), top_n=1, clock=clock, store_leagues=("*",)
    )
    assert r1.new == 15 and r1.unchanged == 0

    events2, r2 = await run_fetch(
        Scripted(scripts), events1, periods=("all",), top_n=1, clock=clock, store_leagues=("*",)
    )
    assert r2.new == 0 and r2.unchanged == 15
    assert events2[0].payload.positions == ()

    # A stored wallet that is no longer in the seed is refetched from its watermark.
    wm = (await watermarks(events1))[W]
    src = Scripted({**scripts, "all": _board(other)})
    events3, r3 = await run_fetch(
        src, events1, periods=("all",), top_n=1, clock=clock, store_leagues=("*",)
    )
    assert {e.payload.wallet for e in events3} == {W, other}
    assert r3.fetched == 2 and r3.seeded == 1
    starts = {p["user"]: p["start"] for p in src.params_for("CLOSED") if "start" in p}
    assert starts == {W: str(int((wm - timedelta(days=1)).timestamp()))}
    assert all("start" not in p for p in src.params_for("CLOSED") if p["user"] == other)
    assert r3.requests == len(src.calls)


async def test_fetched_rows_are_compared_with_the_latest_stored_version() -> None:
    row = _rows("positions_closed_p1")[0]
    kw: dict[str, Any] = {"periods": ("all",), "top_n": 1, "clock": FixedClock()}
    kw["store_leagues"] = ("*",)
    scripts = {"all": _board(W), "CLOSED": _chain([row])}
    (now,), _ = await run_fetch(Scripted(scripts), [], **kw)
    (p,) = now.payload.positions
    old = _event([p.model_copy(update={"total_pnl": p.total_pnl + 1})], ts_s=1)
    _, report = await run_fetch(Scripted(scripts), [old, now], **kw)
    assert (report.new, report.unchanged) == (0, 1)
    _, report = await run_fetch(Scripted(scripts), [now, old], **kw)
    assert (report.new, report.unchanged) == (1, 0)


async def test_only_a_few_wallets_are_fetched_at_once() -> None:
    wallets = [f"0x{i:040x}" for i in range(30)]
    busy: set[str] = set()
    most = 0

    class Slow(Scripted):
        async def get(self, path: str, params: Mapping[str, str]) -> DataApiResponse:
            nonlocal most
            if "user" in params:
                busy.add(params["user"])
                most = max(most, len(busy))
                await asyncio.sleep(0)
                if params["status"] == "CLOSED":
                    busy.discard(params["user"])
            return await super().get(path, params)

    events, _ = await run_fetch(
        Slow({"all": _board(*wallets)}),
        [],
        periods=("all",),
        top_n=30,
        clock=FixedClock(),
        store_leagues=("*",),
    )
    assert [e.payload.wallet for e in events] == wallets
    assert 1 < most <= 8


# --- store_leagues filter and --full ------------------------------------------------


async def _league_run(
    store_leagues: tuple[str, ...], store_events: list[WalletPositionsFetched] | None = None
) -> tuple[list[WalletPositionsFetched], Any, Scripted]:
    src = Scripted({"all": _board(W), "CLOSED": _chain(_rows("positions_closed_nongame"))})
    events, report = await run_fetch(
        src,
        store_events or [],
        periods=("all",),
        top_n=1,
        clock=FixedClock(),
        store_leagues=store_leagues,
    )
    return events, report, src


async def test_store_leagues_drops_other_and_untagged_rows_and_counts_them() -> None:
    events, report, _ = await _league_run(("nba",))
    (ev,) = events
    slugs = {p.event_slug for p in ev.payload.positions}
    assert "next-ceo-of-nvidia" not in slugs
    assert report.rows_by_league == {"nba": len(ev.payload.positions)}
    assert report.dropped_by_league == {"untagged": 1}
    assert report.new == len(ev.payload.positions)

    events, report, _ = await _league_run(("epl",))  # no nba row kept either
    assert events[0].payload.positions == ()
    assert report.rows_by_league == {}
    assert report.dropped_by_league["untagged"] == 1 and report.dropped_by_league["nba"] > 0


async def test_store_leagues_star_keeps_every_row() -> None:
    events, report, _ = await _league_run(("*",))
    (ev,) = events
    assert "next-ceo-of-nvidia" in {p.event_slug for p in ev.payload.positions}
    assert report.rows_by_league == {"untagged": 1, "nba": len(ev.payload.positions) - 1}
    assert not report.dropped_by_league


async def test_dropped_rows_are_not_compared_to_known_or_counted_unchanged() -> None:
    # Widen later: a first run under "*" stores the row; a narrow run neither re-emits it
    # nor counts it unchanged.
    first, _, _ = await _league_run(("*",))
    _, report, _ = await _league_run(("nba",), first)
    assert report.dropped_by_league == {"untagged": 1}
    assert report.new == 0 and report.unchanged == len(first[0].payload.positions) - 1


async def test_full_ignores_watermark_but_still_skips_unchanged_rows() -> None:
    first, _, _ = await _league_run(("*",))
    src = Scripted({"all": _board(W), "CLOSED": _chain(_rows("positions_closed_nongame"))})
    events, report = await run_fetch(
        src, first, periods=("all",), top_n=1, clock=FixedClock(), store_leagues=("*",), full=True
    )
    assert all("start" not in p for p in src.params_for("CLOSED"))
    assert events[0].payload.positions == () and report.new == 0
    assert report.unchanged == len(first[0].payload.positions)

    src = Scripted({"all": _board(W), "CLOSED": _chain(_rows("positions_closed_nongame"))})
    await run_fetch(src, first, periods=("all",), top_n=1, clock=FixedClock(), store_leagues=("*",))
    assert any("start" in p for p in src.params_for("CLOSED"))  # without full: watermark


# --- scanned_through (watermark hold-back) -------------------------------------------


def _all_closed_nongame() -> list[WalletPosition]:
    rows = parse_page((_FIX / "v2_positions_closed_nongame.json").read_text()).rows
    return [parse_position(r, run="CLOSED") for r in rows]


async def test_wallet_with_no_stored_rows_still_advances_its_watermark() -> None:
    newest = max(p.last_event_at for p in _all_closed_nongame())
    src = Scripted({"all": _board(W), "CLOSED": _chain(_rows("positions_closed_nongame"))})
    kw: dict[str, Any] = {"periods": ("all",), "top_n": 1, "clock": FixedClock()}
    events1, _ = await run_fetch(src, [], store_leagues=("epl",), **kw)
    (ev,) = events1
    assert ev.payload.positions == ()  # every row is outside store_leagues
    assert ev.payload.scanned_through == newest
    assert await watermarks(events1) == {W: newest}

    src2 = Scripted({"all": _board(W), "CLOSED": _chain([])})
    await run_fetch(src2, events1, store_leagues=("epl",), **kw)
    starts = [p["start"] for p in src2.params_for("CLOSED") if p["user"] == W]
    assert starts == [str(int((newest - timedelta(days=1)).timestamp()))]


async def test_nothing_read_leaves_scanned_through_none() -> None:
    src = Scripted({"all": _board(W)})
    events, _ = await run_fetch(
        src, [], periods=("all",), top_n=1, clock=FixedClock(), store_leagues=("*",)
    )
    assert events[0].payload.scanned_through is None


async def test_watermark_is_max_of_stored_rows_and_scanned_through() -> None:
    (pos,) = _all_closed_nongame()[:1]
    later = pos.last_event_at + timedelta(hours=5)
    earlier = pos.last_event_at - timedelta(hours=5)

    def ev(scanned: datetime | None) -> WalletPositionsFetched:
        payload = WalletPositionsPayload(
            wallet=W, since=None, capped=False, positions=(pos,), scanned_through=scanned
        )
        return WalletPositionsFetched(ts=T0, source=Component.WALLETS, payload=payload)

    assert await watermarks([ev(later)]) == {W: later}
    assert await watermarks([ev(earlier)]) == {W: pos.last_event_at}
    assert await watermarks([ev(None)]) == {W: pos.last_event_at}  # old events: stored rows only
    only_scan = WalletPositionsPayload(
        wallet=W, since=None, capped=False, positions=(), scanned_through=later
    )
    assert await watermarks(
        [WalletPositionsFetched(ts=T0, source=Component.WALLETS, payload=only_scan)]
    ) == {W: later}


def test_old_event_without_scanned_through_still_parses() -> None:
    payload = WalletPositionsPayload.model_validate(
        {"wallet": W, "since": None, "capped": False, "positions": []}
    )
    assert payload.scanned_through is None


# --- names (title, outcome) ----------------------------------------------------------


def _nameless(p: WalletPosition) -> WalletPosition:
    return p.model_copy(update={"title": None, "outcome": None})


async def test_refetch_that_only_adds_names_is_not_a_new_version() -> None:
    first = await fetch_wallet(_positions_source(), W, since=None, known={})
    assert first is not None and first.payload.positions
    assert all(p.title and p.outcome for p in first.payload.positions)
    # Rows stored before names existed decode with None; the same rows re-fetched now carry names.
    known = {p.token_id: _nameless(p) for p in first.payload.positions}
    again = await fetch_wallet(_positions_source(), W, since=None, known=known)
    assert again is not None and again.payload.positions == ()

    changed = first.payload.positions[0]
    known[changed.token_id] = _nameless(changed).model_copy(update={"total_pnl": 1})
    again = await fetch_wallet(_positions_source(), W, since=None, known=known)
    assert again is not None and again.payload.positions == (changed,)
