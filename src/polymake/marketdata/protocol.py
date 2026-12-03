"""Outgoing CLOB market-channel frames (pure).

Plan: docs/plans/phase1-marketdata.md step S9 (MD4, MD5, W-SUBOP, W-PING). Frames are compact
JSON text using the key ``assets_ids`` (plural). Custom features are always on (MD5). Every
builder keeps the input order and chunks at ``max_tokens_per_frame``; empty input gives no
frames.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Literal

from polymake.marketdata.config import MarketDataConfig

__all__ = ["PING", "opening_frames", "subscribe_frames", "unsubscribe_frames"]

PING = "PING"
"""App-level keepalive, sent as bare text (W-PING)."""


def _chunks(tokens: Sequence[str], size: int) -> list[list[str]]:
    items = list(tokens)
    return [items[i : i + size] for i in range(0, len(items), size)]


def _dumps(obj: dict[str, object]) -> str:
    return json.dumps(obj, separators=(",", ":"))


def _operation_frame(chunk: list[str], op: Literal["subscribe", "unsubscribe"]) -> str:
    return _dumps({"assets_ids": chunk, "operation": op})


def opening_frames(tokens: Sequence[str], cfg: MarketDataConfig) -> tuple[str, ...]:
    """The first frame on a new connection, then ``subscribe`` frames for the rest."""
    chunks = _chunks(tokens, cfg.max_tokens_per_frame)
    if not chunks:
        return ()
    first = _dumps({"assets_ids": chunks[0], "type": "market", "custom_feature_enabled": True})
    return (first, *(_operation_frame(c, "subscribe") for c in chunks[1:]))


def subscribe_frames(tokens: Sequence[str], cfg: MarketDataConfig) -> tuple[str, ...]:
    """Mid-stream subscribe frames (W-SUBOP)."""
    return tuple(
        _operation_frame(c, "subscribe") for c in _chunks(tokens, cfg.max_tokens_per_frame)
    )


def unsubscribe_frames(tokens: Sequence[str], cfg: MarketDataConfig) -> tuple[str, ...]:
    """Mid-stream unsubscribe frames."""
    return tuple(
        _operation_frame(c, "unsubscribe") for c in _chunks(tokens, cfg.max_tokens_per_frame)
    )
