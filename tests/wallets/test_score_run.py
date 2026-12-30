"""S9: ``WalletsConfig`` and ``score_all`` (plan docs/plans/phase2-wallets.md, S9, OP1, OP6, OP10).

Positions are synthetic copies of a recorded golden row (Phase 1 convention). The only
non-pure input is the injected clock.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polymake.contracts.plugins import PluginRef
from polymake.discovery.config import DiscoveryConfig
from polymake.events import DEFAULT_LEAGUE_CODES, Component, dump_event, parse_event
from polymake.events.wallet import (
    SmartWalletSet,
    WalletPosition,
    WalletPositionsFetched,
    WalletPositionsPayload,
)
from polymake.wallets import scorers
from polymake.wallets.config import WalletsConfig
from polymake.wallets.history import History, fold
from polymake.wallets.score import ScoringRun, score_all
from tests.conftest import T0, FixedClock

GOLDEN = Path(__file__).parents[1] / "fixtures" / "events" / "golden"
AS_OF = T0
QUALIFYING_A = "0x" + "a" * 40
QUALIFYING_B = "0x" + "b" * 40
WEAK = "0x" + "c" * 40
_SCORER = {"kind": "wallet_scorer", "definition_id": "sports_pnl", "version": "1"}


def _base_row() -> dict[str, Any]:
    golden = json.loads((GOLDEN / "wallet.positions_fetched.json").read_text())
    return dict(golden["payload"]["positions"][0])


def _market(i: int, pnl: str) -> WalletPosition:
    """One CLOSED NBA market: cost 1,000 (2,000 shares at 0.5), one game per market."""
    day = AS_OF - timedelta(days=10 + i)
    return WalletPosition.model_validate(
        {
            **_base_row(),
            "token_id": f"tok{i}",
            "condition_id": f"0xcond{i}",
            "run": "CLOSED",
            "current_price": "1",
            "avg_price": "0.5",
            "total_size": "2000",
            "entry_fees_usdc": "0",
            "realized_pnl": pnl,
            "total_pnl": pnl,
            "event_slug": f"nba-aaa-bbb-2026-01-{i + 1:02d}",
            "slug": f"nba-aaa-bbb-2026-01-{i + 1:02d}",
            "end_date": day.date().isoformat(),
            "last_event_at": day.isoformat(),
            "first_entry_at": (day - timedelta(hours=3)).isoformat(),
        }
    )


def _fetched(wallet: str, pnl: str, *, capped: bool = False) -> WalletPositionsFetched:
    positions = tuple(_market(i, pnl) for i in range(30))
    # Token ids must be unique within one payload; reuse across wallets is fine.
    return WalletPositionsFetched(
        ts=AS_OF,
        source=Component.WALLETS,
        payload=WalletPositionsPayload(
            wallet=wallet, since=None, capped=capped, positions=positions
        ),
    )


def _history() -> History:
    return fold(
        [
            _fetched(QUALIFYING_A, "100", capped=True),  # roi 0.10, capped
            _fetched(QUALIFYING_B, "150"),  # roi 0.15
            _fetched(WEAK, "10"),  # roi 0.01, not selected
        ]
    )


def _cfg(*refs: dict[str, str]) -> WalletsConfig:
    return WalletsConfig.model_validate(
        {"store_path": "/tmp/wallets.sqlite", "scorers": list(refs) or [_SCORER]}
    )


# config


def test_config_defaults() -> None:
    cfg = WalletsConfig.model_validate({"store_path": "/data/wallets.sqlite"})
    assert cfg.store_path == Path("/data/wallets.sqlite")
    assert cfg.recording_store_path is None
    assert cfg.seed_periods == ("all", "month")
    assert cfg.seed_top_n == 500
    assert cfg.scorers == (
        PluginRef(kind="wallet_scorer", definition_id="sports_pnl", version="1"),
    )


def test_store_leagues_default_and_overrides() -> None:
    base = {"store_path": "/data/w.sqlite"}
    default = ("nba", "nfl", "epl", "lal", "bun", "sea", "fl1", "ucl")
    assert WalletsConfig.model_validate(base).store_leagues == default
    assert WalletsConfig.model_validate({**base, "store_leagues": ["*"]}).store_leagues == ("*",)
    assert WalletsConfig.model_validate({**base, "store_leagues": ["nhl"]}).store_leagues == (
        "nhl",
    )


def test_default_leagues_are_shared_by_discovery_and_wallets() -> None:
    wallets = WalletsConfig.model_validate({"store_path": "/data/w.sqlite"})
    discovery = tuple(lg.code for lg in DiscoveryConfig().leagues)
    assert discovery == DEFAULT_LEAGUE_CODES == wallets.store_leagues


@pytest.mark.parametrize(
    "bad",
    [
        {"store_leagues": []},
        {"store_leagues": ["*", "nba"]},
        {"store_leagues": ["NBA"]},
        {"store_leagues": ["nba", "nba"]},
        {"surprise": 1},
        {"scorers": [{**_SCORER, "kind": "signal_rule"}]},
        {"scorers": [{**_SCORER, "version": "9"}]},
        {"scorers": [{**_SCORER, "definition_id": "nope"}]},
        {"scorers": []},
        {"scorers": [_SCORER, _SCORER]},
        {"seed_top_n": 0},
        {"seed_top_n": 2001},
        {"seed_periods": ["year"]},
        {"seed_periods": []},
        {"seed_periods": ["all", "all"]},
    ],
)
def test_config_rejects_bad_input(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        WalletsConfig.model_validate({"store_path": "/data/w.sqlite", **bad})


# scoring run


def test_score_all_one_set_with_candidates_capped_flags_and_order() -> None:
    clock = FixedClock(AS_OF + timedelta(hours=1))
    [event] = score_all(_history(), _cfg(), as_of=AS_OF, clock=clock)

    assert isinstance(event, SmartWalletSet)
    assert event.source is Component.WALLETS
    assert event.ts == clock.now()
    p = event.payload
    assert (p.definition_id, p.version, p.as_of) == ("sports_pnl", "1", AS_OF)
    assert p.candidates == 3
    assert [(w.wallet, w.score, w.capped) for w in p.wallets] == [
        (QUALIFYING_B, Decimal("0.1500"), False),
        (QUALIFYING_A, Decimal("0.1000"), True),
    ]
    assert parse_event(dump_event(event)) == event


def test_score_all_candidates_follow_the_as_of_cut() -> None:
    # Before any position is knowable, no wallet is a candidate and nothing is selected.
    early = datetime(2025, 1, 1, tzinfo=UTC)
    [event] = score_all(_history(), _cfg(), as_of=early, clock=FixedClock())
    assert event.payload.candidates == 0
    assert event.payload.wallets == ()
    assert event.payload.as_of == early


def test_score_all_two_refs_give_two_events_in_config_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Twin(scorers.SportsPnlV1):
        @property
        def version(self) -> str:
            return "2"

    monkeypatch.setitem(scorers.REGISTRY, ("sports_pnl", "2"), Twin)  # type: ignore[arg-type]
    v2 = {**_SCORER, "version": "2"}
    events = score_all(_history(), _cfg(v2, _SCORER), as_of=AS_OF, clock=FixedClock())
    assert [e.payload.version for e in events] == ["2", "1"]
    assert all(parse_event(dump_event(e)) == e for e in events)


def test_score_all_is_deterministic_apart_from_event_ids() -> None:
    a = score_all(_history(), _cfg(), as_of=AS_OF, clock=FixedClock())
    b = score_all(_history(), _cfg(), as_of=AS_OF, clock=FixedClock())
    assert [e.payload for e in a] == [e.payload for e in b]
    assert [e.ts for e in a] == [e.ts for e in b]


def test_score_all_default_as_of_is_the_clock() -> None:
    clock = FixedClock(AS_OF)
    [event] = score_all(_history(), _cfg(), clock=clock)
    assert event.payload.as_of == AS_OF
    assert event.ts == AS_OF


def test_score_all_raises_when_scorer_identity_differs_from_its_registry_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Key says version "2" but the scorer reports version "1".
    monkeypatch.setitem(scorers.REGISTRY, ("sports_pnl", "2"), scorers.SportsPnlV1)
    cfg = _cfg({**_SCORER, "version": "2"})
    with pytest.raises(ValueError):
        score_all(_history(), cfg, as_of=AS_OF, clock=FixedClock())


def test_score_all_raises_when_as_of_is_after_the_clock() -> None:
    clock = FixedClock(AS_OF)
    with pytest.raises(ValueError):
        score_all(_history(), _cfg(), as_of=AS_OF + timedelta(seconds=1), clock=clock)


def test_scoring_wallets_one_at_a_time_gives_the_same_sets() -> None:
    v2 = {**_SCORER, "version": "2"}
    run = ScoringRun(_cfg(_SCORER, v2), as_of=AS_OF, clock=FixedClock())
    for event in (
        _fetched(WEAK, "10"),
        _fetched(QUALIFYING_A, "100", capped=True),
        _fetched(QUALIFYING_B, "150"),
    ):
        run.add(fold([event]))
    whole = score_all(_history(), _cfg(_SCORER, v2), as_of=AS_OF, clock=FixedClock())
    assert [s.payload for s in run.sets()] == [s.payload for s in whole]
    assert len(whole[0].payload.wallets) == 2
