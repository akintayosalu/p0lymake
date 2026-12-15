"""S2: curated CLOB WebSocket fixtures (plan S2 and sections 4.1, 4.2).

Offline checks over `tests/fixtures/clob_ws/` and its README, which is the fixture manifest.
The helpers that fold books and find best-bid/ask mismatch episodes are test-only references
(the plan's S14 helper has the same rule). They never import `src/`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "clob_ws"
README = FIXTURES / "README.md"
RUN_1 = "20261129T201328Z"
RUN_GAME = "game-nfl-car-tb-2026-12-01-20261130T023953Z"
RUN_NEX = "20261215T133157Z"  # post-cutover (NEX) spike capture, plan step F1
NEX_FILE = "nex_session.jsonl"
SIZE_CAP = 1_500_000
KEYS = ["recv_ns", "conn", "dir", "data"]

HEAT_MARKET = "0xb44baeecc0fa83f75ac0a97c56e6df8c680bbcc3ec1a38c27eafe0055c7f5184"
HEAT = "59490342765540652472651479540315795977047738195355152963363673935979337300804"
CAVS = "63086340633867374166296916716767345159121388286341018941116828465599669741959"
TICK_MARKET = "0xaf3d9867e1de4088651760babba08d4dc9a119dd9d3bdfec79538e56c303250d"
TICK_TOKENS = {
    "6270573028079045942054954077592444362976286307206176856205152355119320230059",
    "95948528752652559674013055290035455600465120034590562505246042926051993810166",
}
DRAW_TOKENS = {
    "51983426328698738666383468967845600826067476360743667817514665393029842482379",
    "20173525141554431822080450124559154979536915762509118268339391525175744776290",
}
GAME_TOKENS = [
    "85340161720019873838486164968554865535415648825540419709314361747889257815275",
    "62492720046684371288489378906002882649295479089399528005869449296940175108432",
]

PLANNED_FILES = {
    "session_nba_ml.jsonl",
    "reconnect.jsonl",
    "midstream_subscribe.jsonl",
    "tick_size_change.jsonl",
    "snapshot_check.jsonl",
    "custom_feature.jsonl",
    "game_nfl_car_tb_initial_dump.jsonl",
}
# Old-engine files plus the post-cutover one: the structural checks cover all of them.
ALL_FILES = PLANNED_FILES | {NEX_FILE}
SETTLED_IDS = {
    "W-ABS",
    "W-BOOK",
    "W-ORDER",
    "W-ARRAY",
    "W-TSMONO",
    "W-SUBOP",
    "W-RECON",
    "W-TYPES",
    "W-PING",
    "W-AUTH",
    "W-MIRROR",
    "W-PAIR",
    "W-FIRSTBOOK",
    "W-LAG",
    "W-LIQ",
    "W-NOWALLET",
}
S2_IDS = {
    "W-ARRAYSHAPE",
    "W-TRADEPAIR",
    "W-TICK",
    "W-NEWMKT",
    "W-DRIFT",
    "W-SNAPCHECK",
    "W-SENTINEL",
}
UNSETTLED_IDS = {
    "W-CUSTOM",
    "W-ONE",
    "W-RESUB",
    "W-LIMIT",
    "W-IDLE",
    "W-SLOW",
    "W-RATE",
    "W-CLEAR",
    "W-RESOLVED",
    "W-V2",
}
FORBIDDEN_KEYS = (
    "authorization",
    "cookie",
    "set-cookie",
    "api_key",
    "apikey",
    "secret",
    "passphrase",
    "private_key",
    "signature",
    "password",
)

Rec = dict[str, Any]


# ---------------------------------------------------------------- helpers


def jsonl_names() -> list[str]:
    return sorted(p.name for p in FIXTURES.glob("*.jsonl"))


def raw_lines(name: str) -> list[str]:
    text = (FIXTURES / name).read_text(encoding="utf-8")
    assert text.endswith("\n"), name
    return text[:-1].split("\n")


def records(name: str) -> list[Rec]:
    return [cast("Rec", json.loads(line)) for line in raw_lines(name)]


def parsed(rec: Rec) -> Any:
    """The decoded `data` of a received frame (list, dict) or the text for PONG."""
    data = cast("str", rec["data"])
    return data if data == "PONG" else json.loads(data)


def recv_frames(name: str) -> list[tuple[int, Rec, Any]]:
    out: list[tuple[int, Rec, Any]] = []
    for i, rec in enumerate(records(name)):
        if rec["dir"] == "recv" and rec["data"] != "PONG":
            out.append((i, rec, parsed(rec)))
    return out


def array_frames(name: str) -> list[list[Rec]]:
    return [cast("list[Rec]", obj) for _, _, obj in recv_frames(name) if isinstance(obj, list)]


def kind_of(obj: Any) -> str:
    if isinstance(obj, list):
        return "array"
    d = cast("Rec", obj)
    return cast("str", d.get("event_type", "unknown"))


def iso_utc(ns: int) -> str:
    """recv_ns as ISO UTC with microseconds and a Z suffix (integer arithmetic, no floats)."""
    dt = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=ns // 1000)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def section(title: str) -> str:
    text = README.read_text(encoding="utf-8")
    parts = re.split(r"^## ", text, flags=re.MULTILINE)
    for part in parts:
        if part.startswith(title):
            return part
    raise AssertionError(f"README has no section {title!r}")


def table_rows(text: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for line in text.splitlines():
        if line.startswith("|") and not re.match(r"^\|[-| ]+\|$", line):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
    return rows[1:]  # drop the header row


def file_entries() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for row in table_rows(section("Files")):
        m = re.match(r"^`([^`]+\.jsonl)`$", row[0])
        assert m, row
        out[m.group(1)] = row[1:]
    return out


def fact_rows() -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    for row in table_rows(section("Facts")):
        out[row[0]] = (row[1], row[2])
    return out


def elements_of(data: str) -> list[str]:
    """Split an array frame's `data` into its element substrings (verbatim)."""
    decoder = json.JSONDecoder()
    assert data.startswith("[")
    pos = 1
    out: list[str] = []
    while True:
        _, end = decoder.raw_decode(data, pos)
        out.append(data[pos:end])
        if data[end] == ",":
            pos = end + 1
        else:
            assert data[end] == "]"
            assert data[end + 1 :] in ("", "\n")
            return out


def walk_keys(obj: Any) -> list[str]:
    keys: list[str] = []
    if isinstance(obj, dict):
        for k, v in cast("dict[str, Any]", obj).items():
            keys.append(k)
            keys.extend(walk_keys(v))
    elif isinstance(obj, list):
        for v in cast("list[Any]", obj):
            keys.extend(walk_keys(v))
    return keys


# ----------------------------------------- reference book fold (test only)


@dataclass
class LocalBook:
    bids: dict[Decimal, Decimal] = field(default_factory=lambda: {})
    asks: dict[Decimal, Decimal] = field(default_factory=lambda: {})

    def replace(self, element: Rec) -> None:
        self.bids = {Decimal(x["price"]): Decimal(x["size"]) for x in element["bids"]}
        self.asks = {Decimal(x["price"]): Decimal(x["size"]) for x in element["asks"]}

    def apply(self, side: str, price: str, size: str) -> None:
        book = self.bids if side == "BUY" else self.asks
        if Decimal(size) == 0:
            book.pop(Decimal(price), None)
        else:
            book[Decimal(price)] = Decimal(size)

    def best(self) -> tuple[Decimal | None, Decimal | None]:
        return (
            max(self.bids) if self.bids else None,
            min(self.asks) if self.asks else None,
        )

    def crossed(self) -> bool:
        bid, ask = self.best()
        return bid is not None and ask is not None and bid >= ask


@dataclass
class Episode:
    token: str
    start: int
    end: int | None
    end_kind: str  # "match", "snapshot" or "open_at_end"
    duration_ms: Decimal
    crossed: bool
    trigger: tuple[str, str, str]  # side, price, size
    ours: tuple[Decimal | None, Decimal | None]
    theirs: tuple[str, str]


@dataclass
class SnapPair:
    token: str
    first: int
    second: int
    exact: bool
    differing_levels: int
    deltas_between: int


def matches(
    ours: tuple[Decimal | None, Decimal | None], theirs: tuple[str, str], *, empty_sides: bool
) -> bool:
    """Compare local best bid/ask with the exchange's.

    `empty_sides=True` reads the exchange's `"0"` bid and `"1"` ask as an empty side (W-SENTINEL).
    `empty_sides=False` is the plan's literal rule, where an empty side is "no level" and never
    equals a reported value.
    """
    bid, ask = ours
    if empty_sides:
        bid = Decimal(0) if bid is None else bid
        ask = Decimal(1) if ask is None else ask
    return bid == Decimal(theirs[0]) and ask == Decimal(theirs[1])


def fold(name: str, *, empty_sides: bool) -> tuple[list[Episode], list[SnapPair], int, int]:
    """Replay a fixture. Returns (episodes, snapshot pairs, delta entries, matching entries)."""
    books: dict[str, LocalBook] = {}
    open_ep: dict[str, tuple[int, int, bool, tuple[str, str, str], Any, tuple[str, str]]] = {}
    last_snap: dict[str, int] = {}
    deltas: dict[str, int] = {}
    episodes: list[Episode] = []
    pairs: list[SnapPair] = []
    entries = 0
    matched = 0
    last_ns = 0

    def close(token: str, i: int | None, ns: int, kind: str) -> None:
        if token in open_ep:
            start, start_ns, crossed, trig, ours, theirs = open_ep.pop(token)
            episodes.append(
                Episode(
                    token,
                    start,
                    i,
                    kind,
                    Decimal(ns - start_ns) / Decimal(1_000_000),
                    crossed,
                    trig,
                    ours,
                    theirs,
                )
            )

    def snapshot(element: Rec, i: int, ns: int) -> None:
        token = cast("str", element["asset_id"])
        book = books.setdefault(token, LocalBook())
        if token in last_snap:
            fresh = LocalBook()
            fresh.replace(element)
            levels = {
                (s, p)
                for s, a, b in (("b", book.bids, fresh.bids), ("a", book.asks, fresh.asks))
                for p in set(a) | set(b)
                if a.get(p) != b.get(p)
            }
            pairs.append(
                SnapPair(token, last_snap[token], i, not levels, len(levels), deltas.get(token, 0))
            )
        close(token, i, ns, "snapshot")
        book.replace(element)
        last_snap[token] = i
        deltas[token] = 0

    for i, rec in enumerate(records(name)):
        ns = cast("int", rec["recv_ns"])
        last_ns = ns
        if rec["dir"] != "recv" or rec["data"] == "PONG":
            continue
        obj = parsed(rec)
        if isinstance(obj, list):
            for element in cast("list[Rec]", obj):
                snapshot(element, i, ns)
        elif obj["event_type"] == "book":
            snapshot(cast("Rec", obj), i, ns)
        elif obj["event_type"] == "price_change":
            for change in cast("list[Rec]", obj["price_changes"]):
                token = cast("str", change["asset_id"])
                if token not in books:
                    continue
                book = books[token]
                book.apply(change["side"], change["price"], change["size"])
                deltas[token] = deltas.get(token, 0) + 1
                theirs = (cast("str", change["best_bid"]), cast("str", change["best_ask"]))
                entries += 1
                if matches(book.best(), theirs, empty_sides=empty_sides):
                    matched += 1
                    close(token, i, ns, "match")
                elif token not in open_ep:
                    trig = (change["side"], change["price"], change["size"])
                    open_ep[token] = (i, ns, book.crossed(), trig, book.best(), theirs)
    for token in list(open_ep):
        close(token, None, last_ns, "open_at_end")
    return episodes, pairs, entries, matched


# ------------------------------------------------------------- 1. files


def test_planned_files_are_present() -> None:
    assert set(jsonl_names()) >= PLANNED_FILES


def test_every_listed_file_exists() -> None:
    entries = file_entries()
    assert entries
    for name in entries:
        assert (FIXTURES / name).is_file(), name


def test_every_jsonl_file_is_listed() -> None:
    assert set(jsonl_names()) == set(file_entries())


@pytest.mark.parametrize("name", sorted(ALL_FILES))
def test_every_line_is_a_wrapper_with_the_four_keys(name: str) -> None:
    lines = raw_lines(name)
    assert lines
    for line in lines:
        rec = cast("Rec", json.loads(line))
        assert list(rec) == KEYS
        assert isinstance(rec["recv_ns"], int)
        assert isinstance(rec["conn"], int)
        assert rec["dir"] in {"sent", "recv", "event"}
        assert isinstance(rec["data"], str)
        # compact separators, ASCII escapes: the line is what json.dumps would write
        assert json.dumps(rec, separators=(",", ":")) == line


@pytest.mark.parametrize("name", sorted(ALL_FILES))
def test_recv_ns_never_decreases(name: str) -> None:
    ns = [cast("int", r["recv_ns"]) for r in records(name)]
    assert ns == sorted(ns)


@pytest.mark.parametrize("name", sorted(ALL_FILES))
def test_file_is_under_the_size_cap(name: str) -> None:
    assert (FIXTURES / name).stat().st_size <= SIZE_CAP


# ------------------------------------------------------------ 2. README


def test_readme_entries_have_run_window_times_and_trimming_note() -> None:
    entries = file_entries()
    window = re.compile(r"^\d+(-\d+)?(, \d+(-\d+)?)*$")
    for name, cells in entries.items():
        run, win, kept, n_lines, n_bytes, conns, first, last, trimming = cells
        assert run in {RUN_1, RUN_GAME, RUN_NEX}, name
        assert window.match(win), (name, win)
        assert re.match(r"^\d+-\d+$", kept), (name, kept)
        assert first.endswith("Z")
        assert last.endswith("Z")
        assert trimming, name
        recs = records(name)
        assert int(n_lines) == len(recs), name
        assert int(n_bytes) == (FIXTURES / name).stat().st_size, name
        assert conns == ",".join(str(c) for c in sorted({r["conn"] for r in recs})), name
        assert first == iso_utc(cast("int", recs[0]["recv_ns"])), name
        assert last == iso_utc(cast("int", recs[-1]["recv_ns"])), name


def test_each_file_is_attributed_to_its_capture() -> None:
    for name, cells in file_entries().items():
        expected = RUN_GAME if name.startswith("game_") else RUN_NEX if name == NEX_FILE else RUN_1
        assert cells[0] == expected, name


def test_readme_names_both_capture_ids_and_excludes_the_failed_run_from_use() -> None:
    text = README.read_text(encoding="utf-8")
    assert RUN_1 in text
    assert RUN_GAME in text
    assert "20261129T200357Z" in text  # named only as not used
    assert "failed run" in text


def test_chosen_markets_appear_in_their_files() -> None:
    rows = table_rows(section("Chosen markets"))
    assert rows
    seen_files: set[str] = set()
    for row in rows:
        name = row[0].strip("`")
        condition = row[1].strip("`")
        tokens = re.findall(r"`(\d{20,})`", row[2])
        assert len(tokens) == 2, row
        assert row[3], row
        text = (FIXTURES / name).read_text(encoding="utf-8")
        assert condition in text, (name, condition)
        for token in tokens:
            assert token in text, (name, token)
        seen_files.add(name)
    assert {
        "session_nba_ml.jsonl",
        "reconnect.jsonl",
        "midstream_subscribe.jsonl",
        "tick_size_change.jsonl",
        "snapshot_check.jsonl",
        "game_nfl_car_tb_initial_dump.jsonl",
    } <= seen_files


def test_session_and_reconnect_are_the_heat_cavaliers_moneyline() -> None:
    for name in ("session_nba_ml.jsonl", "reconnect.jsonl"):
        for _, _, obj in recv_frames(name):
            if isinstance(obj, list):
                assert {cast("str", e["asset_id"]) for e in cast("list[Rec]", obj)} == {HEAT, CAVS}
            else:
                assert obj["market"] == HEAT_MARKET


# --------------------------------------------------- facts table


def test_facts_table_has_every_id_with_the_right_status() -> None:
    facts = fact_rows()
    for fid in SETTLED_IDS:
        assert facts[fid][0] == "settled", fid
    for fid in S2_IDS:
        assert facts[fid][0] == "S2", fid
    for fid in UNSETTLED_IDS:
        assert facts[fid][0] == "UNSETTLED", fid
    assert set(facts) == SETTLED_IDS | S2_IDS | UNSETTLED_IDS


def test_s2_facts_carry_measured_numbers() -> None:
    facts = fact_rows()
    for fid in S2_IDS:
        assert re.search(r"\d", facts[fid][1]), fid
        assert len(facts[fid][1]) > 80, fid
    assert "60 s" in facts["W-DRIFT"][1]


# ------------------------------------------- 4. session_nba_ml (criterion 4)


def test_session_has_the_opening_frame_with_custom_features() -> None:
    recs = records("session_nba_ml.jsonl")
    sent = [r for r in recs if r["dir"] == "sent" and r["data"] != "PING"]
    opening = cast("Rec", json.loads(sent[0]["data"]))
    assert opening["type"] == "market"
    assert opening["custom_feature_enabled"] is True
    ids = cast("list[str]", opening["assets_ids"])
    assert HEAT in ids
    assert CAVS in ids
    assert recs[0]["data"] == sent[0]["data"]  # the opening frame comes first


def test_session_array_reply_has_books_for_both_tokens() -> None:
    arrays = array_frames("session_nba_ml.jsonl")
    assert len(arrays) == 1
    elements = arrays[0]
    assert [e["asset_id"] for e in elements] == [HEAT, CAVS]
    assert all(e["event_type"] == "book" for e in elements)


def test_session_has_the_required_frame_kinds() -> None:
    kinds = [kind_of(obj) for _, _, obj in recv_frames("session_nba_ml.jsonl")]
    assert kinds.count("price_change") >= 200
    assert kinds.count("last_trade_price") >= 1
    assert kinds.count("best_bid_ask") >= 1
    first_array = kinds.index("array")
    assert "book" in kinds[first_array + 1 :]  # an unprompted mid-stream snapshot


def test_session_has_at_least_three_ping_pong_pairs() -> None:
    recs = records("session_nba_ml.jsonl")
    pairs = 0
    waiting = False
    for r in recs:
        if r["dir"] == "sent" and r["data"] == "PING":
            waiting = True
        elif r["dir"] == "recv" and r["data"] == "PONG" and waiting:
            pairs += 1
            waiting = False
    assert pairs >= 3


def test_session_keeps_the_midstream_subscribe_sent_frame() -> None:
    sent = [r for r in records("session_nba_ml.jsonl") if r["dir"] == "sent"]
    ops = [cast("Rec", json.loads(r["data"])).get("operation") for r in sent if r["data"] != "PING"]
    assert ops == [None, "subscribe"]


def test_session_replays_under_absolute_sizes_and_the_empty_side_rule() -> None:
    _, _, entries, matched = fold("session_nba_ml.jsonl", empty_sides=True)
    assert entries >= 400
    assert matched / entries >= 0.99


# ------------------------------------------- 5. reconnect (criterion 5)


def test_reconnect_has_the_events_in_order() -> None:
    recs = records("reconnect.jsonl")
    events = [(r["conn"], r["data"]) for r in recs if r["dir"] == "event"]
    assert events == [
        (1, "closed_by_client"),
        (1, "reconnect_test"),
        (2, "connecting"),
        (2, "open"),
    ]
    idx = {r["data"]: i for i, r in enumerate(recs) if r["dir"] == "event"}
    assert idx["closed_by_client"] < idx["reconnect_test"] < idx["connecting"] < idx["open"]


def test_reconnect_then_sends_the_opening_frame_and_gets_an_array_with_both_tokens() -> None:
    recs = records("reconnect.jsonl")
    open_i = next(i for i, r in enumerate(recs) if r["data"] == "open")
    sent_i = next(i for i, r in enumerate(recs) if r["dir"] == "sent" and r["data"] != "PING")
    array_i = next(
        i for i, r in enumerate(recs) if r["dir"] == "recv" and r["data"].startswith("[")
    )
    assert open_i < sent_i < array_i
    assert recs[sent_i]["conn"] == 2
    assert recs[array_i]["conn"] == 2
    opening = cast("Rec", json.loads(recs[sent_i]["data"]))
    assert opening["custom_feature_enabled"] is True
    ids = cast("list[str]", opening["assets_ids"])
    assert len(ids) == 120  # conn 2 re-subscribed everything (W-RECON)
    assert HEAT in ids
    assert CAVS in ids
    assert {e["asset_id"] for e in cast("list[Rec]", parsed(recs[array_i]))} == {HEAT, CAVS}


def test_reconnect_has_twenty_price_changes_on_conn_2() -> None:
    frames = [
        (rec, obj)
        for _, rec, obj in recv_frames("reconnect.jsonl")
        if not isinstance(obj, list) and obj["event_type"] == "price_change"
    ]
    on_conn_2 = [rec for rec, _ in frames if rec["conn"] == 2]
    assert len(on_conn_2) >= 20
    assert all(rec["conn"] == 2 for rec, _ in frames)  # none came from conn 1 here


def test_reconnect_array_is_the_first_frame_of_conn_2() -> None:
    recs = records("reconnect.jsonl")
    conn2 = [r for r in recs if r["conn"] == 2 and r["dir"] == "recv" and r["data"] != "PONG"]
    assert conn2[0]["data"].startswith("[")


# ------------------------------------------- midstream_subscribe


def test_midstream_subscribe_frame_and_its_array_reply() -> None:
    recs = records("midstream_subscribe.jsonl")
    sent = [(i, r) for i, r in enumerate(recs) if r["dir"] == "sent" and r["data"] != "PING"]
    assert len(sent) == 1
    sent_i, sent_rec = sent[0]
    frame = cast("Rec", json.loads(sent_rec["data"]))
    assert frame["operation"] == "subscribe"
    assert "type" not in frame
    assert len(cast("list[str]", frame["assets_ids"])) == 60
    arrays = [(i, r) for i, r in enumerate(recs) if r["data"].startswith("[")]
    assert len(arrays) == 1
    array_i, array_rec = arrays[0]
    assert array_i > sent_i
    assert array_rec["recv_ns"] > sent_rec["recv_ns"]
    elements = cast("list[Rec]", parsed(array_rec))
    assert {e["asset_id"] for e in elements} == DRAW_TOKENS
    assert set(cast("list[str]", frame["assets_ids"])) >= DRAW_TOKENS


def test_midstream_market_frames_follow_the_reply() -> None:
    kinds = [kind_of(obj) for _, _, obj in recv_frames("midstream_subscribe.jsonl")]
    assert kinds[0] == "array"
    assert kinds.count("price_change") >= 10
    assert "book" in kinds
    assert "last_trade_price" in kinds


# ------------------------------------------- tick_size_change


def test_tick_size_change_frames_name_the_market_and_both_tokens() -> None:
    ticks = [
        cast("Rec", obj)
        for _, _, obj in recv_frames("tick_size_change.jsonl")
        if not isinstance(obj, list) and obj["event_type"] == "tick_size_change"
    ]
    assert len(ticks) == 4
    assert {t["asset_id"] for t in ticks} == TICK_TOKENS
    for t in ticks:
        assert t["market"] == TICK_MARKET
        assert t["old_tick_size"] == "0.01"
        assert t["new_tick_size"] == "0.001"
        assert set(t) == {
            "market",
            "asset_id",
            "old_tick_size",
            "new_tick_size",
            "timestamp",
            "event_type",
        }


def test_tick_file_has_the_neighbouring_price_change_and_the_frames_that_follow() -> None:
    frames = recv_frames("tick_size_change.jsonl")
    kinds = [kind_of(obj) for _, _, obj in frames]
    first_tick = kinds.index("tick_size_change")
    # the extra price_change the plan asks for, of another market, comes before the ticks
    before = [obj for _, _, obj in frames[:first_tick]]
    assert len(before) == 1
    assert before[0]["event_type"] == "price_change"
    assert before[0]["market"] != TICK_MARKET
    # no book follows the tick message in this file (W-TICK)
    assert "book" not in kinds
    # the later price_change frames of the market use 3-decimal prices
    after = [obj for _, _, obj in frames[first_tick:] if kind_of(obj) == "price_change"]
    assert len(after) >= 4
    prices = [c["price"] for obj in after for c in obj["price_changes"]]
    assert all(obj["market"] == TICK_MARKET for obj in after)
    assert any(len(p.split(".")[1]) > 2 for p in prices)


def test_ticks_come_in_identical_pairs() -> None:
    ticks = [
        cast("Rec", obj)
        for _, _, obj in recv_frames("tick_size_change.jsonl")
        if kind_of(obj) == "tick_size_change"
    ]
    by_token: dict[str, list[Rec]] = {}
    for t in ticks:
        by_token.setdefault(t["asset_id"], []).append(t)
    for pair in by_token.values():
        assert len(pair) == 2
        a, b = ({k: v for k, v in t.items() if k != "timestamp"} for t in pair)
        assert a == b
        assert 0 <= int(pair[1]["timestamp"]) - int(pair[0]["timestamp"]) <= 20


# ------------------------------------------- snapshot_check


def test_snapshot_check_has_an_exact_and_a_non_exact_reconstruction() -> None:
    _, pairs, _, _ = fold("snapshot_check.jsonl", empty_sides=True)
    exact = [p for p in pairs if p.exact]
    inexact = [p for p in pairs if not p.exact]
    assert exact
    assert inexact
    assert any(p.deltas_between >= 3 for p in exact)
    assert all(p.differing_levels >= 1 for p in inexact)
    assert min(p.differing_levels for p in inexact) == 1


def test_snapshot_check_snapshots_are_unprompted_book_objects() -> None:
    kinds = [kind_of(obj) for _, _, obj in recv_frames("snapshot_check.jsonl")]
    assert "array" not in kinds
    assert kinds.count("book") >= 4
    assert "price_change" in kinds


def test_snapshot_check_windows_end_with_the_second_snapshot() -> None:
    _, pairs, _, _ = fold("snapshot_check.jsonl", empty_sides=True)
    frames = recv_frames("snapshot_check.jsonl")
    for pair in pairs:
        # both ends of each pair are in the file as `book` frames of that token
        for i in (pair.first, pair.second):
            obj = next(o for j, _, o in frames if j == i)
            assert obj["event_type"] == "book"
            assert obj["asset_id"] == pair.token


# ------------------------------------------- custom_feature


def test_custom_feature_has_one_new_market_three_best_bid_ask_and_one_trade() -> None:
    kinds_by_line = [
        kind_of(json.loads(cast("str", r["data"]))) for r in records("custom_feature.jsonl")
    ]
    assert sorted(kinds_by_line) == ["best_bid_ask"] * 3 + ["last_trade_price", "new_market"]
    assert len(raw_lines("custom_feature.jsonl")) == 5


def test_new_market_frame_is_global_and_small() -> None:
    frame = next(
        cast("Rec", json.loads(r["data"]))
        for r in records("custom_feature.jsonl")
        if '"event_type":"new_market"' in r["data"] or '"event_type": "new_market"' in r["data"]
    )
    assert frame["event_type"] == "new_market"
    assert frame["market"] != HEAT_MARKET
    for key in ("id", "question", "slug", "market", "outcomes", "timestamp"):
        assert key in frame
    assert len(json.dumps(frame)) < 10_000  # the shortest of 113 in the capture


def test_best_bid_ask_frames_include_the_empty_bid_sentinel() -> None:
    frames = [
        cast("Rec", json.loads(r["data"]))
        for r in records("custom_feature.jsonl")
        if '"best_bid_ask"' in r["data"]
    ]
    assert len(frames) == 3
    for f in frames:
        assert set(f) == {
            "market",
            "asset_id",
            "best_bid",
            "best_ask",
            "spread",
            "timestamp",
            "event_type",
        }
    empties = [f for f in frames if f["best_bid"] == "0"]
    assert len(empties) == 1
    assert Decimal(empties[0]["spread"]) == Decimal(empties[0]["best_ask"]) - Decimal("0")


# ------------------------------------------- game dump


def test_game_dump_is_untrimmed_with_conn_1() -> None:
    recs = records("game_nfl_car_tb_initial_dump.jsonl")
    assert len(recs) == 2
    assert [r["conn"] for r in recs] == [1, 1]
    assert [r["dir"] for r in recs] == ["sent", "recv"]
    assert recs[0]["recv_ns"] < recs[1]["recv_ns"]
    sent = cast("Rec", json.loads(recs[0]["data"]))
    assert sent == {"assets_ids": GAME_TOKENS, "type": "market"}
    data = cast("str", recs[1]["data"])
    assert data.endswith("]\n")  # array frames end with a newline on the wire (W-ARRAYSHAPE)
    elements = elements_of(data)
    assert len(elements) == 2
    assert [cast("Rec", json.loads(e))["asset_id"] for e in elements] == GAME_TOKENS


# ------------------------------------------- shape facts over every fixture


def all_arrays() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for name in sorted(ALL_FILES):
        for rec in records(name):
            if rec["dir"] == "recv" and rec["data"].startswith("["):
                out.append((name, cast("str", rec["data"])))
    return out


def test_array_frames_are_compact_with_comma_separated_elements() -> None:
    arrays = all_arrays()
    assert len(arrays) >= 4  # six before the drift fixture was deleted (M5b)
    for name, data in arrays:
        for element in elements_of(data):
            obj = json.loads(element)
            assert json.dumps(obj, separators=(",", ":")) == element, name
            assert list(cast("Rec", obj)) == [
                "market",
                "asset_id",
                "timestamp",
                "hash",
                "bids",
                "asks",
                "tick_size",
                "event_type",
                "last_trade_price",
            ]
            assert obj["event_type"] == "book"


def test_trimmed_arrays_have_no_trailing_newline_and_the_untrimmed_one_does() -> None:
    for name, data in all_arrays():
        if name == "game_nfl_car_tb_initial_dump.jsonl":
            assert data.endswith("]\n")
        else:
            assert data.endswith("}]")
            assert data.startswith('[{"market"')


def test_object_frames_have_the_documented_shapes() -> None:
    seen: set[str] = set()
    for name in sorted(PLANNED_FILES):
        for _, _, obj in recv_frames(name):
            if isinstance(obj, list):
                continue
            kind = kind_of(obj)
            seen.add(kind)
            keys = list(cast("Rec", obj))
            if kind == "book":
                # unprompted snapshots carry no tick_size and no last_trade_price
                assert sorted(keys) == sorted(
                    ["market", "asset_id", "bids", "asks", "hash", "timestamp", "event_type"]
                ), name
            if kind == "price_change":
                assert sorted(keys) == sorted(
                    ["market", "price_changes", "timestamp", "event_type"]
                )
                for c in cast("list[Rec]", obj["price_changes"]):
                    assert sorted(c) == sorted(
                        ["asset_id", "price", "size", "side", "hash", "best_bid", "best_ask"]
                    )
                    assert c["side"] in {"BUY", "SELL"}
            if kind == "last_trade_price":
                assert "transaction_hash" in obj
                assert "wallet" not in obj
    assert {"book", "price_change", "last_trade_price", "best_bid_ask", "tick_size_change"} <= seen


def test_price_change_pairs_two_distinct_tokens_of_the_market() -> None:
    """W-PAIR: one entry per token of the market in each frame, never two for one token."""
    for name in sorted(PLANNED_FILES):
        for _, _, obj in recv_frames(name):
            if isinstance(obj, list) or obj["event_type"] != "price_change":
                continue
            tokens = [c["asset_id"] for c in cast("list[Rec]", obj["price_changes"])]
            assert len(tokens) == 2, name
            assert len(set(tokens)) == 2, name


def test_levels_are_worst_first_in_every_snapshot() -> None:
    """W-ORDER: bids ascending, asks descending; the best level is last."""
    checked = 0
    for name in sorted(PLANNED_FILES):
        for _, _, obj in recv_frames(name):
            elements = (
                cast("list[Rec]", obj)
                if isinstance(obj, list)
                else ([cast("Rec", obj)] if obj["event_type"] == "book" else [])
            )
            for e in elements:
                bids = [Decimal(x["price"]) for x in e["bids"]]
                asks = [Decimal(x["price"]) for x in e["asks"]]
                assert bids == sorted(bids), name
                assert asks == sorted(asks, reverse=True), name
                checked += 1
    assert checked > 50


def test_opening_arrays_mirror_between_the_two_tokens() -> None:
    """W-MIRROR: a bid at p for s on one token is an ask at 1 - p for s on the other."""
    checked = 0
    for name in ("game_nfl_car_tb_initial_dump.jsonl", "session_nba_ml.jsonl"):
        for array in array_frames(name):
            a, b = array
            bids_a = {(Decimal(x["price"]), Decimal(x["size"])) for x in a["bids"]}
            asks_b = {(1 - Decimal(x["price"]), Decimal(x["size"])) for x in b["asks"]}
            asks_a = {(Decimal(x["price"]), Decimal(x["size"])) for x in a["asks"]}
            bids_b = {(1 - Decimal(x["price"]), Decimal(x["size"])) for x in b["bids"]}
            assert bids_a == asks_b
            assert asks_a == bids_b
            checked += 1
    assert checked == 2


def test_each_trade_hash_appears_on_one_token_once() -> None:
    """W-TRADEPAIR: no hash repeated, so no trade is printed on both tokens."""
    for name in sorted(PLANNED_FILES):
        hashes = [
            cast("str", obj["transaction_hash"])
            for _, _, obj in recv_frames(name)
            if not isinstance(obj, list) and obj["event_type"] == "last_trade_price"
        ]
        assert len(hashes) == len(set(hashes)), name
        for h in hashes:
            assert re.match(r"^0x[0-9a-f]{64}$", h)


def test_timestamps_are_epoch_milliseconds_and_close_to_recv_time() -> None:
    """Exchange timestamps are strings of epoch ms; recv time is within a few seconds of them."""
    for name in ("session_nba_ml.jsonl", "reconnect.jsonl", "midstream_subscribe.jsonl"):
        for _, rec, obj in recv_frames(name):
            if isinstance(obj, list):
                continue
            ts = int(cast("str", obj["timestamp"]))
            recv_ms = cast("int", rec["recv_ns"]) // 1_000_000
            assert -2_000 <= recv_ms - ts <= 5_000, name


# ------------------------------------------- no secrets, no personal data


@pytest.mark.parametrize("name", sorted(ALL_FILES))
def test_fixtures_hold_no_credentials(name: str) -> None:
    for rec in records(name):
        data = cast("str", rec["data"])
        if data in {"PING", "PONG"} or rec["dir"] == "event":
            continue
        for key in walk_keys(json.loads(data)):
            assert key.lower() not in FORBIDDEN_KEYS, (name, key)
        if rec["dir"] == "sent":
            assert set(cast("Rec", json.loads(data))) <= {
                "assets_ids",
                "type",
                "operation",
                "custom_feature_enabled",
            }


def test_files_and_readme_hold_no_local_paths_emails_or_key_material() -> None:
    texts = [README.read_text(encoding="utf-8")] + [
        (FIXTURES / n).read_text(encoding="utf-8") for n in sorted(ALL_FILES)
    ]
    for text in texts:
        assert "/Users/" not in text
        assert "BEGIN PRIVATE KEY" not in text
        assert "BEGIN RSA" not in text
        assert not re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}", text)
        assert not re.search(r"(?i)bearer\s+[a-z0-9._-]{20,}", text)
        assert not re.search(r"(?i)\b(api[_-]?key|passphrase)\b", text)


def test_custom_feature_has_the_source_line_71_trade_next_to_line_64() -> None:
    frames = [cast("Rec", json.loads(r["data"])) for r in records("custom_feature.jsonl")]
    bba = next(f for f in frames if f["event_type"] == "best_bid_ask")
    trade = next(f for f in frames if f["event_type"] == "last_trade_price")
    assert trade["market"] == bba["market"]  # same market as source line 64
    assert trade["asset_id"] == bba["asset_id"]
    assert trade["price"] == "0.65"
    assert trade["size"] == "10002"
    assert trade["timestamp"] == "1795983221375"
    assert trade["side"] == "BUY"
    assert re.match(r"^0x[0-9a-f]{64}$", trade["transaction_hash"])


def test_readme_states_the_reconnect_sequence() -> None:
    text = README.read_text(encoding="utf-8")
    assert "one contiguous conn-1 to conn-2 sequence" in text


@pytest.mark.parametrize("name", sorted(ALL_FILES))
def test_fixture_text_has_no_credential_words(name: str) -> None:
    text = (FIXTURES / name).read_text(encoding="utf-8").lower()
    for word in ("authorization", "cookie", "api_key", "apikey", "secret", "passphrase"):
        assert word not in text, (name, word)


# ------------------------------------------- M5b: the drift fixture is gone (criterion 17)

_DRIFT_FIXTURE = "drift" + "_cases.jsonl"  # split so this file does not name it


def test_the_drift_fixture_is_deleted() -> None:
    assert not (FIXTURES / _DRIFT_FIXTURE).exists()
    assert _DRIFT_FIXTURE not in jsonl_names()


def test_no_file_under_tests_names_the_drift_fixture() -> None:
    tests_dir = Path(__file__).resolve().parents[1]
    needle = _DRIFT_FIXTURE.removesuffix(".jsonl")
    named = [
        str(p.relative_to(tests_dir))
        for p in tests_dir.rglob("*")
        if p.is_file()
        and p.suffix in {".py", ".md", ".jsonl", ".json", ".txt", ".toml"}
        and needle in p.read_text(encoding="utf-8", errors="ignore")
    ]
    assert named == []


# ------------------------------- F1: nex_session.jsonl (post-cutover, plan F1 criteria 2 and 4)

NEX_MARKET = "0xcfaa352a2fa15a51ba8f6cbe3b08d1ba5f520cec395b18c3836ca650cb60b303"
NEX_SPURS = "39573345916856861604839133489592666737360226874878187609588315388190075903383"
NEX_CAVS = "17577591869547368391896610621568921850445705281657944094886770383352712588058"
NEX_TOKENS = {NEX_SPURS, NEX_CAVS}


def nex_objects(event_type: str) -> list[Rec]:
    return [
        cast("Rec", obj)
        for _, _, obj in recv_frames(NEX_FILE)
        if not isinstance(obj, list) and obj["event_type"] == event_type
    ]


def test_nex_session_has_at_least_200_price_change_frames_with_epoch_and_seq_on_every_entry() -> (
    None
):
    frames = nex_objects("price_change")
    assert len(frames) >= 200
    for frame in frames:
        assert frame["market"] == NEX_MARKET
        for entry in cast("list[Rec]", frame["price_changes"]):
            assert isinstance(entry["epoch"], str) and entry["epoch"]
            assert isinstance(entry["seq"], int) and not isinstance(entry["seq"], bool)
            assert entry["asset_id"] in NEX_TOKENS


def test_nex_session_has_a_trade_an_unprompted_book_and_an_unsequenced_subscribe_reply() -> None:
    trades = nex_objects("last_trade_price")
    assert trades
    assert {t["asset_id"] for t in trades} <= NEX_TOKENS
    books = nex_objects("book")
    assert books
    for book in books:  # unprompted books are sequenced and are objects, not array elements
        assert book["market"] == NEX_MARKET
        assert isinstance(book["seq"], int)
        assert isinstance(book["epoch"], str)
    replies = array_frames(NEX_FILE)
    assert len(replies) == 1
    assert {e["asset_id"] for e in replies[0]} == NEX_TOKENS
    for element in replies[0]:
        assert "seq" not in element and "epoch" not in element  # the reply is unsequenced


def test_nex_session_starts_with_connecting_open_and_the_opening_subscribe() -> None:
    recs = records(NEX_FILE)
    assert [(r["dir"], r["data"]) for r in recs[:2]] == [("event", "connecting"), ("event", "open")]
    assert recs[2]["dir"] == "sent"
    opening = cast("Rec", json.loads(recs[2]["data"]))
    assert opening["type"] == "market"
    assert opening["custom_feature_enabled"] is True
    assert set(cast("list[str]", opening["assets_ids"])) >= NEX_TOKENS
    assert {r["conn"] for r in recs} == {1}


def test_nex_session_has_ping_pong_pairs_and_a_midstream_subscribe() -> None:
    recs = records(NEX_FILE)
    assert sum(1 for r in recs if r["dir"] == "sent" and r["data"] == "PING") >= 3
    assert sum(1 for r in recs if r["dir"] == "recv" and r["data"] == "PONG") >= 3
    ops = [
        cast("Rec", json.loads(r["data"]))
        for r in recs
        if r["dir"] == "sent" and r["data"] != "PING"
    ]
    assert [o.get("operation") for o in ops] == [None, "subscribe"]


def test_nex_session_seq_is_contiguous_and_shared_by_both_tokens() -> None:
    """One counter per market (F11): consecutive, and a change and its mirror share it."""
    seen: list[int] = []
    tokens_by_seq: dict[int, set[str]] = {}
    epochs: set[str] = set()
    for frame in nex_objects("price_change"):
        for entry in cast("list[Rec]", frame["price_changes"]):
            seq = cast("int", entry["seq"])
            epochs.add(cast("str", entry["epoch"]))
            tokens_by_seq.setdefault(seq, set()).add(cast("str", entry["asset_id"]))
            if not seen or seen[-1] != seq:
                seen.append(seq)
    assert len(epochs) == 1
    assert seen == list(range(seen[0], seen[0] + len(seen)))  # +1 every time, no gap, no repeat
    assert all(toks == NEX_TOKENS for toks in tokens_by_seq.values())


def test_nex_session_every_delta_mirrors_exactly_with_decimal_arithmetic() -> None:
    deltas = 0
    for frame in nex_objects("price_change"):
        by_seq: dict[int, list[Rec]] = {}
        for entry in cast("list[Rec]", frame["price_changes"]):
            by_seq.setdefault(cast("int", entry["seq"]), []).append(entry)
        for group in by_seq.values():
            assert len(group) == 2
            a, b = group
            assert a["asset_id"] != b["asset_id"]
            assert a["side"] != b["side"]
            assert Decimal(a["price"]) + Decimal(b["price"]) == Decimal(1)
            assert Decimal(a["size"]) == Decimal(b["size"])
            deltas += 1
    assert deltas >= 200


def test_nex_session_books_share_a_seq_with_a_change_and_come_in_token_pairs_after_a_trade() -> (
    None
):
    change_seqs = {
        cast("int", e["seq"])
        for f in nex_objects("price_change")
        for e in cast("list[Rec]", f["price_changes"])
    }
    by_seq: dict[int, set[str]] = {}
    for book in nex_objects("book"):
        assert cast("int", book["seq"]) in change_seqs
        by_seq.setdefault(cast("int", book["seq"]), set()).add(cast("str", book["asset_id"]))
    assert all(toks == NEX_TOKENS for toks in by_seq.values())
    # each book pair follows a trade of the market within 2 s (receive time)
    trade_ns = [
        cast("int", rec["recv_ns"])
        for _, rec, obj in recv_frames(NEX_FILE)
        if not isinstance(obj, list) and obj["event_type"] == "last_trade_price"
    ]
    for _, rec, obj in recv_frames(NEX_FILE):
        if not isinstance(obj, list) and obj["event_type"] == "book":
            ns = cast("int", rec["recv_ns"])
            assert any(0 <= ns - t <= 2_000_000_000 for t in trade_ns)


def test_nex_session_levels_are_strings_that_parse_as_decimals() -> None:
    for book in nex_objects("book"):
        for level in cast("list[Rec]", book["bids"]) + cast("list[Rec]", book["asks"]):
            assert isinstance(level["price"], str) and isinstance(level["size"], str)
            assert Decimal(level["price"]) > 0
            assert Decimal(level["size"]) > 0


def test_nex_session_readme_row_matches_the_file_and_is_labelled_post_cutover() -> None:
    cells = file_entries()[NEX_FILE]
    assert cells[0] == RUN_NEX
    assert "trimmed from 47 to 2" in cells[-1]
    text = README.read_text(encoding="utf-8")
    assert '"old engine"' in text
    assert "post-cutover" in text


def test_readme_w_nex_block_states_each_reverified_fact_with_numbers_or_unsettled() -> None:
    block = section("W-NEX facts")
    rows = {r[0]: (r[1], r[2]) for r in table_rows(block.split("###")[0]) if len(r) == 3}
    for fid in (
        "W-PAIR (NEX)",
        "W-MIRROR (NEX), per delta by `negRisk`",
        "W-TRADEPAIR (NEX)",
        "W-BOOKRATE (NEX): books per token-hour",
        "W-BOOKTRADE (NEX): books after a trade",
        "W-SEQ (NEX): contiguity per market",
        "W-REPLYSEQ (NEX): subscribe replies",
        "W-RESYNC1 (NEX): single-token reply shape",
        "W-PRESEQ (NEX): frames without `seq`",
    ):
        status, fact = rows[fid]
        assert status in {"measured", "UNSETTLED"}, fid
        assert status == "UNSETTLED" or re.search(r"\d", fact), fid
    assert rows["W-RESYNC1 (NEX): single-token reply shape"][0] == "UNSETTLED"
    assert "**0 gaps" in rows["W-SEQ (NEX): contiguity per market"][1]


def test_readme_lists_negrisk_for_every_spike_market_and_every_store_market() -> None:
    block = section("W-NEX facts")
    spike_part = block.split("### `negRisk` per market (source 1")[1].split("### ")[0]
    store_part = block.split("### `negRisk` per market (source 2")[1]
    spike_rows = [r for r in table_rows(spike_part) if r[0].startswith("`0x")]
    store_rows = [r for r in table_rows(store_part) if r[0].startswith("`0x")]
    assert len(spike_rows) == 47
    assert len(store_rows) == 26
    for rows in (spike_rows, store_rows):
        ids = [r[0].strip("`") for r in rows]
        assert all(re.fullmatch(r"0x[0-9a-f]{64}", i) for i in ids), ids
        assert len(set(ids)) == len(ids)  # full ids, so markets are distinguishable
    for row in spike_rows + store_rows:
        assert row[2] in {"true", "false"}, row
    assert sum(1 for r in spike_rows if r[2] == "true") == 15
    assert all(r[2] == "false" for r in store_rows)
    mine = next(r for r in spike_rows if r[0] == f"`{NEX_MARKET}`")
    assert mine[2] == "false"  # the market of nex_session.jsonl


def test_nex_resync_is_recorded_as_deferred_while_the_file_is_absent() -> None:
    if (FIXTURES / "nex_resync.jsonl").exists():
        assert "nex_resync.jsonl" in file_entries()
        return
    text = README.read_text(encoding="utf-8")
    assert "`nex_resync.jsonl` (F1 criterion 3) is **deferred**" in text
