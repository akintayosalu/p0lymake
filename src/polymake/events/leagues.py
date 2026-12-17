"""The default league list shared by discovery and the wallets job (operator, 2026-12-17)."""

from __future__ import annotations

__all__ = ["DEFAULT_LEAGUE_CODES"]

DEFAULT_LEAGUE_CODES: tuple[str, ...] = ("nba", "nfl", "epl", "lal", "bun", "sea", "fl1", "ucl")
"""Our 8 trading leagues (OP4): Gamma ``/sports`` codes, which are also the ``event_slug``
prefixes. The defaults for discovery's ``leagues`` and wallets' ``store_leagues``; scorers
pin their own sets per version (OP6)."""
