"""Every explorer route on the golden stores, in local and public mode, equals its stored body.

``POLYMAKE_GOLDEN_UPDATE=1`` rewrites the files under ``tests/fixtures/explorer_golden`` and
skips. Plan: docs/plans/explorer-memory.md (G1).
"""

from __future__ import annotations

import asyncio
import gc
import json
import os
import weakref
from pathlib import Path
from typing import Any, cast

import pytest

from polymake.explorer import public
from polymake.explorer_cli import App, BadRequest
from tests.explorer import golden
from tests.explorer.golden import CR, M1, OLD1, WD, A, B, C, E

UPDATE = os.environ.get("POLYMAKE_GOLDEN_UPDATE") == "1"
VOLATILE = frozenset({"replay_s"})
"""Timed; every other field is fixed by the clock and the stores."""
F1 = "/api/strategy/f1"
NONE = {"start": "2026-10-01", "end": "2026-10-07"}

REQUESTS: list[tuple[str, str, dict[str, str]]] = [
    ("health", "/api/health", {}),
    ("meta", "/api/meta", {}),
    ("wallets", "/api/wallets", {}),
    ("wallets_all", "/api/wallets", {"scope": "all"}),
    ("wallets_older_set", "/api/wallets", {"set": str(OLD1.event_id)}),
    ("wallets_rank2", "/api/wallets", {"rank_from": "2", "rank_to": "2"}),
    ("wallets_none", "/api/wallets", NONE),
    ("wallet", "/api/wallet", {"wallet": A}),
    ("wallet_b", "/api/wallet", {"wallet": B}),
    ("wallet_c", "/api/wallet", {"wallet": C}),
    ("wallet_d", "/api/wallet", {"wallet": WD}),
    ("wallet_e", "/api/wallet", {"wallet": E}),
    # A's M4 bet: bought on the 23rd, sold after the window's end
    ("wallet_window", "/api/wallet", {"wallet": A, "start": "2026-11-23", "end": "2026-11-23"}),
    ("wallet_strategy", "/api/wallet", {"wallet": A, "strategy": "f1"}),
    ("markets", "/api/markets", {}),
    ("markets_all", "/api/markets", {"scope": "all"}),
    ("markets_league", "/api/markets", {"league": "nba"}),
    ("markets_q", "/api/markets", {"q": "celtics"}),
    ("markets_recorded", "/api/markets", {"recorded_only": "1"}),
    ("market_recorded", "/api/market", {"cid": CR}),
    ("market_unrecorded", "/api/market", {"cid": M1}),
    ("market_strategy", "/api/market", {"cid": CR, "strategy": "f1"}),
    ("strategies", "/api/strategies", {}),
    ("strategy", F1, {}),
    ("strategy_wallets", f"{F1}/wallets", {}),
    ("signals", f"{F1}/signals", {}),
    ("signals_orders_all", f"{F1}/signals", {"orders": "all"}),
    ("signals_markets_all", f"{F1}/signals", {"markets": "all"}),
    ("signals_wallet", f"{F1}/signals", {"wallet": A}),
    ("paper", "/api/paper", {}),
    ("paper_portfolio", "/api/paper/f1", {}),
    ("bad_wallet", "/api/wallet", {"wallet": "0x" + "f" * 40}),
    ("bad_set", "/api/wallets", {"set": "not-a-stored-set"}),
]


def _stable(body: object) -> object:
    if isinstance(body, dict):
        items = cast(dict[str, object], body).items()
        return {k: _stable(v) for k, v in items if k not in VOLATILE}
    if isinstance(body, list):
        return [_stable(v) for v in cast(list[object], body)]
    return body


def respond(app: App, path: str, q: dict[str, str]) -> object:
    """The route's body, or ``{"status": 400, "error": ...}``; public mode asks by short id."""
    if app.public and "wallet" in q:
        q = {**q, "wallet": public.short(q["wallet"])}
    try:
        return app.handle(path, q)
    except BadRequest as e:
        return {"status": 400, "error": str(e)}


@pytest.fixture(scope="module")
def apps(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    stores = golden.build(tmp_path_factory.mktemp("golden"))
    local, shown = golden.app(stores, public=False), golden.app(stores, public=True)
    return {"root": str(stores.root), "local": local, "public": shown}


@pytest.mark.parametrize("mode", ["local", "public"])
@pytest.mark.parametrize(("name", "path", "q"), REQUESTS, ids=[r[0] for r in REQUESTS])
def test_route_matches_its_golden_file(
    apps: dict[str, Any], mode: str, name: str, path: str, q: dict[str, str]
) -> None:
    body = _stable(respond(apps[mode], path, q))
    # the local paper route names the store's (temporary) path
    text = json.dumps(body, indent=1, ensure_ascii=False).replace(apps["root"], "$STORES") + "\n"
    file = golden.GOLDEN_DIR / mode / f"{name}.json"
    if UPDATE:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        pytest.skip("golden file rewritten")
    assert file.is_file(), f"no golden file {file}: run with POLYMAKE_GOLDEN_UPDATE=1"
    assert text == file.read_text(encoding="utf-8")


@pytest.mark.parametrize("public_mode", [False, True])
def test_a_refresh_equals_a_fresh_load_and_frees_the_old_state(
    tmp_path: Path, public_mode: bool
) -> None:
    """A later fetch and set: M1 now lost, D ranked first."""
    stores = golden.build(tmp_path)
    app = golden.app(stores, public=public_mode)
    respond(app, "/api/wallet", {"wallet": A})  # public mode remembers the state's wallets
    old = weakref.ref(app.data)
    asyncio.run(golden.append_later_fetch(stores))
    assert app.refresh_stores() and app.refresh_stores()
    gc.collect()
    assert old() is None
    fresh = golden.app(stores, public=public_mode)
    for name, path, q in REQUESTS:
        if name != "health":
            assert _stable(respond(app, path, q)) == _stable(respond(fresh, path, q)), name
    wallets = cast(list[dict[str, Any]], app.handle("/api/wallets", {}))
    assert wallets[0]["wallet"].startswith(WD[:6])


def test_no_stale_golden_files() -> None:
    names = {f"{name}.json" for name, _, _ in REQUESTS}
    for mode in ("local", "public"):
        assert {p.name for p in (golden.GOLDEN_DIR / mode).glob("*.json")} == names
