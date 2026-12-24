"""Readable market and side names from slugs, for markets outside the recording."""

from __future__ import annotations

import pytest

from polymake.explorer.names import market_title, side_name

GAME = "nba-lal-bos-2026-12-20"
HEAD = "NBA · LAL vs BOS · 20 Dec"
DOTA = "dota2-legion1-yes-2026-12-24"


@pytest.mark.parametrize(
    ("slug", "event_slug", "title", "sides"),
    [
        (GAME, GAME, HEAD, ("LAL", "BOS")),
        (
            "epl-ars-che-2026-12-20-che",
            "epl-ars-che-2026-12-20",
            "EPL · ARS vs CHE · 20 Dec · CHE to win",
            ("Yes", "No"),
        ),
        (
            "epl-ars-che-2026-12-20-draw",
            "epl-ars-che-2026-12-20",
            "EPL · ARS vs CHE · 20 Dec · Draw",
            ("Yes", "No"),
        ),
        (f"{GAME}-spread-home-3pt5", GAME, f"{HEAD} · Spread home 3.5", ("Home", "Away")),
        (f"{GAME}-spread-away-1pt5", GAME, f"{HEAD} · Spread away 1.5", ("Away", "Home")),
        (f"{GAME}-total-226pt5", GAME, f"{HEAD} · Total 226.5", ("Over", "Under")),
        (
            f"{GAME}-first-half-total-0pt5",
            GAME,
            f"{HEAD} · First half total 0.5",
            ("Over", "Under"),
        ),
        # shapes whose side order is not verified keep "outcome N"
        (
            f"{GAME}-team-total-home-110pt5",
            GAME,
            f"{HEAD} · Team total home 110.5",
            ("outcome 0", "outcome 1"),
        ),
        (
            f"{GAME}-points-luka-doncic-34pt5",
            GAME,
            f"{HEAD} · Points luka doncic 34.5",
            ("outcome 0", "outcome 1"),
        ),
        (
            f"{GAME}-1q-spread-home-2pt5",
            GAME,
            f"{HEAD} · 1q spread home 2.5",
            ("outcome 0", "outcome 1"),
        ),
        # only the game is known (trades carry no market slug)
        (None, GAME, HEAD, ("outcome 0", "outcome 1")),
        # a prefix outside our leagues (esports here) is not read as a game
        (DOTA, DOTA, "Dota2 legion1 yes · 24 Dec", ("outcome 0", "outcome 1")),
        (f"{DOTA}-game1", DOTA, "Dota2 legion1 yes · 24 Dec · Game1", ("outcome 0", "outcome 1")),
        (None, DOTA, "Dota2 legion1 yes · 24 Dec", ("outcome 0", "outcome 1")),
        (
            "will-x-win-the-cup",
            "will-x-win-the-cup",
            "Will x win the cup",
            ("outcome 0", "outcome 1"),
        ),
    ],
)
def test_names_from_slugs(
    slug: str | None, event_slug: str, title: str, sides: tuple[str, str]
) -> None:
    assert market_title(slug, event_slug) == title
    assert (side_name(slug, 0), side_name(slug, 1)) == sides
    assert side_name(slug, 2) == "outcome 2"


def test_stored_names_win_over_the_slug() -> None:
    assert market_title(GAME, GAME, "Lakers vs. Celtics") == "Lakers vs. Celtics"
    assert side_name(GAME, 1, "Celtics") == "Celtics"
