"""S10: the ``polymake-wallets`` job end to end, offline (plan docs/plans/phase2-wallets.md, S10).

``HttpDataApiClient`` runs over ``httpx.MockTransport`` serving the recorded fixtures in
``tests/fixtures/data_api/`` (see its README). The recorded paged lists are pages 1 and 2 of
longer lists, so the terminal pages (empty, no cursor) are built here and are SYNTHETIC.
The recorded positions are for one wallet W; the mock serves them for every seeded wallet.

Assumed CLI seam (follows Phase 1 ``runner.main`` plus injection kwargs):
``polymake.wallets_cli.main(argv, *, transport=None, clock=None, sleep=None) -> int`` with
subcommands ``fetch --config PATH`` and ``score --config PATH [--as-of ISO] [--no-save]``.
``sleep`` replaces the client's pacing sleep so the test never waits. The config file is flat
TOML keys of ``WalletsConfig`` (an optional ``config_version`` key is tolerated).
No network, no real clock.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from polymake.events import EventBase
from polymake.events.wallet import SmartWalletSet, WalletPositionsFetched
from polymake.store.sqlite import SqliteEventStore
from polymake.wallets_cli import load_config, main
from tests.conftest import FixedClock, t

# After every as-of used below (score_all rejects an as_of later than now).
NOW = datetime(2026, 12, 21, tzinfo=UTC)
FIX = Path(__file__).parent.parent / "fixtures" / "data_api"
REPO = Path(__file__).parent.parent.parent

LB_P1 = json.loads((FIX / "v2_leaderboard_sports_p1.json").read_text())
LB_P2 = json.loads((FIX / "v2_leaderboard_sports_p2.json").read_text())
# SYNTHETIC: last pages (no cursor), absent from the recordings.
TERMINAL: dict[str, object] = {
    "data": [],
    "pagination": {"limit": 5, "offset": 0, "has_more": False, "next_cursor": None},
}


def _load(name: str) -> dict[str, object]:
    return json.loads((FIX / f"{name}.json").read_text())


class Api:
    """Mock Data API; records every request's query params."""

    def __init__(self, fail_user: str | None = None) -> None:
        self.fail_user = fail_user
        self.requests: list[dict[str, str]] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        q = dict(request.url.params)
        self.requests.append({"path": request.url.path, **q})
        if self.fail_user is not None and q.get("user") == self.fail_user:
            return httpx.Response(422, json={"error": "unprocessable"})
        body: object = TERMINAL
        if request.url.path == "/v2/leaderboard":
            if "cursor" not in q:
                body = LB_P1
            elif q["cursor"] == LB_P1["pagination"]["next_cursor"]:
                body = LB_P2
        elif request.url.path == "/v2/positions" and "cursor" not in q:
            status = q["status"]
            if status == "CLOSED":
                body = _load(
                    "v2_positions_closed_since" if "start" in q else "v2_positions_closed_p1"
                )
            else:
                body = _load(
                    "v2_positions_redeemable_lost"
                    if status == "REDEEMABLE_LOST"
                    else "v2_positions_redeemable"
                )
        elif (
            request.url.path == "/v2/positions"
            and q["status"] == "CLOSED"
            and "start" not in q
            and q["cursor"] == _load("v2_positions_closed_p1")["pagination"]["next_cursor"]  # type: ignore[index]
        ):
            body = _load("v2_positions_closed_p2")
        return httpx.Response(200, json=body)

    def closed(self) -> list[dict[str, str]]:
        return [r for r in self.requests if r.get("status") == "CLOSED" and "cursor" not in r]


async def _nosleep(_: float) -> None:
    return None


def _write_cfg(tmp_path: Path, extra: str = "") -> Path:
    cfg = tmp_path / "wallets.toml"
    cfg.write_text(
        f'store_path = "{tmp_path / "wallets.sqlite"}"\n'
        'seed_periods = ["month"]\nseed_top_n = 6\n' + extra
    )
    return cfg


def run(api: Api, cfg: Path, *args: str, now: FixedClock | None = None) -> int:
    return main(
        [args[0], "--config", str(cfg), *args[1:]],
        transport=api.transport,
        clock=now or FixedClock(NOW),
        sleep=_nosleep,
    )


async def _events(tmp_path: Path) -> list[EventBase]:
    store = await SqliteEventStore.open(tmp_path / "wallets.sqlite", clock=FixedClock(t(0)))
    try:
        return [se.event async for se in store.replay()]
    finally:
        await store.close()


def events(tmp_path: Path) -> list[EventBase]:
    return asyncio.run(_events(tmp_path))


def smart_sets(evs: list[EventBase]) -> list[SmartWalletSet]:
    return [e for e in evs if isinstance(e, SmartWalletSet)]


def fetched(evs: list[EventBase]) -> list[WalletPositionsFetched]:
    return [e for e in evs if isinstance(e, WalletPositionsFetched)]


def n_rows(evs: list[EventBase]) -> int:
    return sum(len(e.payload.positions) for e in fetched(evs))


def test_fetch_then_score_stores_one_event_per_wallet_and_a_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    caplog.set_level(logging.INFO)
    assert run(api, cfg, "fetch") == 0
    assert run(api, cfg, "score", "--as-of", "2026-12-20T00:00:00Z") == 0
    assert "store: duplicate_conflicts=0" in caplog.text
    evs = events(tmp_path)
    assert len(fetched(evs)) == 6  # 3 + 3 leaderboard wallets
    assert len({e.payload.wallet for e in fetched(evs)}) == 6
    (s,) = smart_sets(evs)
    assert (s.payload.definition_id, s.payload.version) == ("sports_pnl", "1")
    assert s.payload.candidates == 6


def test_second_fetch_sends_start_on_closed_only_and_skips_unchanged(tmp_path: Path) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    first_rows = n_rows(events(tmp_path))
    assert first_rows > 0
    assert all("start" not in r for r in api.requests)

    api.requests.clear()
    assert run(api, cfg, "fetch") == 0
    positions = [r for r in api.requests if r["path"] == "/v2/positions"]
    closed = [r for r in positions if r["status"] == "CLOSED" and "cursor" not in r]
    assert len(closed) == 6 and all("start" in r for r in closed)
    assert all("start" not in r for r in positions if r["status"] != "CLOSED")
    # Same rows served again: nothing new is stored.
    assert n_rows(events(tmp_path)) == first_rows


def test_score_no_save_appends_nothing_and_prints_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    before = events(tmp_path)
    capsys.readouterr()
    assert run(api, cfg, "score", "--as-of", "2026-12-20T00:00:00Z", "--no-save") == 0
    out = capsys.readouterr().out
    assert "sports_pnl" in out
    assert len(events(tmp_path)) == len(before)
    assert smart_sets(events(tmp_path)) == []


def test_earlier_as_of_honours_the_cut_end_to_end(tmp_path: Path) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    # RQ10b: fetched after every fixture row, yet earlier as-ofs must not see them.
    assert run(api, cfg, "fetch", now=FixedClock(datetime(2026, 12, 17, tzinfo=UTC))) == 0
    for as_of in ("2026-12-20T00:00:00Z", "2026-12-12T12:00:00Z", "2026-12-13T12:00:00Z"):
        assert run(api, cfg, "score", "--as-of", as_of) == 0
    full, before_any, one_row = smart_sets(events(tmp_path))
    assert full.payload.candidates == 6
    # Earliest row (a REDEEMABLE loser, end_date 2026-12-11) is known at 2026-12-13T00:00Z.
    assert before_any.payload.candidates == 0
    assert one_row.payload.candidates == 6
    assert before_any.payload.as_of.isoformat().startswith("2026-12-12T12:00:00")


def test_unknown_scorer_config_returns_2_and_opens_no_store(tmp_path: Path) -> None:
    api = Api()
    bad = _write_cfg(
        tmp_path,
        '[[scorers]]\nkind = "wallet_scorer"\ndefinition_id = "nope"\nversion = "1"\n',
    )
    assert run(api, bad, "score") == 2
    assert run(api, bad, "fetch") == 2
    assert not (tmp_path / "wallets.sqlite").exists()
    assert api.requests == []


def test_committed_default_config_loads() -> None:
    cfg = load_config(REPO / "config" / "wallets.toml")
    assert cfg.store_path.name == "wallets.sqlite"
    assert cfg.scorers[0].definition_id == "sports_pnl"


def test_fetch_report_prints_rows_per_league(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    assert "nba=" in capsys.readouterr().out


def test_one_wallet_failing_exits_1_and_stores_the_others(tmp_path: Path) -> None:
    bad = LB_P1["data"][0]["user_id"]
    api, cfg = Api(fail_user=bad), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 1
    wallets = {e.payload.wallet for e in fetched(events(tmp_path))}
    assert len(wallets) == 5
    assert bad not in wallets


@pytest.mark.parametrize(
    "extra",
    [
        'recording_store_path = "{store}"\n',
        "config_version = true\n",
        "config_version = 1.0\n",
    ],
)
def test_config_conflicts_return_2_and_open_no_store(tmp_path: Path, extra: str) -> None:
    api = Api()
    cfg = _write_cfg(tmp_path, extra.format(store=tmp_path / "wallets.sqlite"))
    assert run(api, cfg, "fetch") == 2
    assert not (tmp_path / "wallets.sqlite").exists()
    assert api.requests == []


def test_score_as_of_after_now_exits_1(tmp_path: Path) -> None:
    api, cfg = Api(), _write_cfg(tmp_path)
    assert run(api, cfg, "fetch") == 0
    assert run(api, cfg, "score", "--as-of", "2026-12-22T00:00:00Z") == 1
    assert smart_sets(events(tmp_path)) == []
