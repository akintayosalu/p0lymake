# Recorded API responses and event streams for offline tests. Note the source of each fixture.

## events/golden/ (phase 1 foundation, S6)
Synthetic, one canonical event per file (no recorded API data). Shapes follow
`docs/polymarket/lifecycle-and-ws-sequencing.md` (epoch-ms timestamps, bids ascending and asks
descending) and `docs/polymarket/clob-market-websocket.md`. Each file is the exact output of
`dump_event` (sorted keys, compact separators, nulls kept, fixed-width ISO UTC datetimes) plus a trailing
newline. Datetimes always carry six-digit microseconds and a `+00:00` suffix, e.g.
`2026-11-27T12:00:00.000000+00:00`, never `12:00:00+00:00`. Fixed `event_id = UUID(int=n)` and
`ts = 2026-11-27T12:00:00.000000+00:00`. (Verbatim `raw` strings are API payloads and are left as recorded.)
