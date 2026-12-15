"""Helpers for S4/S5 tests: recorded CLOB frames from ``tests/fixtures/clob_ws/``.

Fixture provenance is in ``tests/fixtures/clob_ws/README.md``. Synthetic variants are made
in test code by copying a real frame and changing named fields (plan section 3).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "clob_ws"

HEAT = "59490342765540652472651479540315795977047738195355152963363673935979337300804"
CAVS = "63086340633867374166296916716767345159121388286341018941116828465599669741959"
# price_change frame (source line 159780, tick_size_change.jsonl line 1)
PC_TOKEN_A = "34324528756612244876509712860372276651051265110935381835845397336560656123675"
PC_TOKEN_B = "96745805657984835486562641019562771910887929650192453524600609926871726609551"
TRADE_TOKEN = "8325324968383275403862075101310300376868491449815003582773479932620728915340"
# nex_session.jsonl (F1, post-cutover): Spurs vs. Cavaliers moneyline, negRisk false
NEX_SPURS = "39573345916856861604839133489592666737360226874878187609588315388190075903383"
NEX_CAVS = "17577591869547368391896610621568921850445705281657944094886770383352712588058"
TICK_TOKEN_1 = "6270573028079045942054954077592444362976286307206176856205152355119320230059"
GAME_TOKEN_1 = "85340161720019873838486164968554865535415648825540419709314361747889257815275"
GAME_TOKEN_2 = "62492720046684371288489378906002882649295479089399528005869449296940175108432"


def lines(name: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(cast("dict[str, Any]", json.loads(line)))
    return out


def data_at(name: str, line_no: int) -> str:
    """The ``data`` string of the 1-based line ``line_no`` of a curated fixture."""
    return cast("str", lines(name)[line_no - 1]["data"])


def recv_data(name: str) -> list[str]:
    return [cast("str", ln["data"]) for ln in lines(name) if ln["dir"] == "recv"]


def price_change_frame() -> str:
    return data_at("tick_size_change.jsonl", 1)


def trade_frame() -> str:
    return data_at("custom_feature.jsonl", 2)


def best_bid_ask_frame() -> str:
    return data_at("custom_feature.jsonl", 1)


def new_market_frame() -> str:
    return data_at("custom_feature.jsonl", 5)


def tick_size_frame() -> str:
    return data_at("tick_size_change.jsonl", 2)


def game_dump() -> str:
    return data_at("game_nfl_car_tb_initial_dump.jsonl", 2)


def obj(text: str) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads(text))


def dumps(value: object) -> str:
    return json.dumps(value)


def arr(text: str) -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", json.loads(text))
