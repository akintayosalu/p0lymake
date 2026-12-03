"""S9: outgoing frames (plan: docs/plans/phase1-marketdata.md, S9 criteria 8-10, MD4, MD5).

Frame shapes follow docs/polymarket/clob-market-websocket.md (key ``assets_ids``, plural).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from polymake.marketdata import protocol
from polymake.marketdata.config import MarketDataConfig
from polymake.marketdata.protocol import (
    PING,
    opening_frames,
    subscribe_frames,
    unsubscribe_frames,
)

CFG = MarketDataConfig()  # 250 / 20 / 100
FIXTURE = Path(__file__).parents[1] / "fixtures" / "clob_ws" / "session_nba_ml.jsonl"


def toks(n: int) -> list[str]:
    return [f"tok{i:03d}" for i in range(n)]


def parse(frames: Any) -> list[dict[str, Any]]:
    return [json.loads(f) for f in frames]


def test_ping_is_the_bare_text_ping() -> None:
    assert PING == "PING"
    assert protocol.PING == "PING"


def test_opening_frames_with_no_tokens_gives_no_frames() -> None:
    assert list(opening_frames([], CFG)) == []


def test_opening_frame_exact_compact_text() -> None:
    (frame,) = opening_frames(["a", "b"], CFG)
    assert frame == '{"assets_ids":["a","b"],"type":"market","custom_feature_enabled":true}'


def test_criterion_8_opening_frames_chunk_250_tokens_into_100_100_50() -> None:
    tokens = toks(250)
    frames = list(opening_frames(tokens, CFG))
    assert len(frames) == 3
    first, second, third = parse(frames)
    assert set(first) == {"assets_ids", "type", "custom_feature_enabled"}
    assert len(first["assets_ids"]) == 100
    assert first["type"] == "market"
    assert first["custom_feature_enabled"] is True
    assert set(second) == {"assets_ids", "operation"}
    assert second["operation"] == "subscribe"
    assert len(second["assets_ids"]) == 100
    assert set(third) == {"assets_ids", "operation"}
    assert third["operation"] == "subscribe"
    assert len(third["assets_ids"]) == 50
    seen = first["assets_ids"] + second["assets_ids"] + third["assets_ids"]
    assert sorted(seen) == sorted(tokens)
    assert len(seen) == len(set(seen))


def test_opening_frames_keep_input_order() -> None:
    tokens = ["z", "a", "m"]
    (frame,) = opening_frames(tokens, CFG)
    assert json.loads(frame)["assets_ids"] == tokens


def test_opening_frames_only_the_first_frame_has_type_market() -> None:
    frames = parse(opening_frames(toks(201), CFG))
    assert [("type" in f) for f in frames] == [True, False, False]
    assert [len(f["assets_ids"]) for f in frames] == [100, 100, 1]


@pytest.mark.parametrize(("n", "expected"), [(1, [1]), (100, [100]), (101, [100, 1])])
def test_chunk_boundaries(n: int, expected: list[int]) -> None:
    assert [len(f["assets_ids"]) for f in parse(opening_frames(toks(n), CFG))] == expected
    assert [len(f["assets_ids"]) for f in parse(subscribe_frames(toks(n), CFG))] == expected
    assert [len(f["assets_ids"]) for f in parse(unsubscribe_frames(toks(n), CFG))] == expected


def test_chunk_size_follows_config() -> None:
    small = MarketDataConfig(max_tokens_per_frame=3)
    frames = parse(opening_frames(toks(7), small))
    assert [len(f["assets_ids"]) for f in frames] == [3, 3, 1]


def test_subscribe_frame_exact_compact_text() -> None:
    assert list(subscribe_frames(["a", "b"], CFG)) == [
        '{"assets_ids":["a","b"],"operation":"subscribe"}'
    ]


def test_criterion_9_unsubscribe_frame_shape() -> None:
    (frame,) = unsubscribe_frames(["a"], CFG)
    assert json.loads(frame) == {"assets_ids": ["a"], "operation": "unsubscribe"}
    assert set(json.loads(frame)) == {"assets_ids", "operation"}
    assert frame == '{"assets_ids":["a"],"operation":"unsubscribe"}'


def test_subscribe_frames_chunk_with_operation_on_every_frame() -> None:
    frames = parse(subscribe_frames(toks(250), CFG))
    assert [len(f["assets_ids"]) for f in frames] == [100, 100, 50]
    assert all(
        f["operation"] == "subscribe" and set(f) == {"assets_ids", "operation"} for f in frames
    )
    assert [t for f in frames for t in f["assets_ids"]] == toks(250)


def test_unsubscribe_frames_chunk_with_operation_on_every_frame() -> None:
    frames = parse(unsubscribe_frames(toks(150), CFG))
    assert [len(f["assets_ids"]) for f in frames] == [100, 50]
    assert all(f["operation"] == "unsubscribe" for f in frames)


def test_no_tokens_means_no_operation_frames() -> None:
    assert list(subscribe_frames([], CFG)) == []
    assert list(unsubscribe_frames([], CFG)) == []


def test_frames_are_text_without_whitespace_padding() -> None:
    for f in [*opening_frames(toks(3), CFG), *subscribe_frames(toks(3), CFG)]:
        assert isinstance(f, str)
        assert ", " not in f and ": " not in f


def test_criterion_10_opening_key_set_matches_the_spike_sent_frame() -> None:
    sent: Any = None
    for line in FIXTURE.read_text().splitlines():
        row = json.loads(line)
        if row.get("dir") == "sent":
            sent = row["data"]
            break
    assert sent is not None
    if isinstance(sent, str):
        sent = json.loads(sent)
    (frame,) = opening_frames(["a"], CFG)
    assert set(json.loads(frame)) == set(sent)
