# Data API fixtures

Recorded 2026-12-16 from https://data-api.polymarket.com (public, unauthenticated GETs). Trimmed by hand: display names, bios, icons and cursors blanked; wallet addresses are public proxy wallets. See `docs/polymarket/data-api-wallets.md`.

- `v2_trades_sample.json`: `GET /v2/trades?condition=<cid>&limit=5&taker_only=false` (2 of 5 rows; both sides of one settlement share `transaction_hash`).
- `v2_positions_closed_sample.json`: `GET /v2/positions?user=<wallet>&status=CLOSED&limit=2` (1 row).
