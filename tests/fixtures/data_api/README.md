# Data API fixtures

Recorded from https://data-api.polymarket.com (Data API v2; public, unauthenticated GETs, generic client name).
Responses are as returned apart from blanked display fields (`name`, `pseudonym`, `bio`, `icon`,
`profile_image`, `profile_image_optimized`, `user_name`, `x_username`) and compact JSON formatting.
Wallet addresses are public proxy wallets. User-trade files also blank `name`/`pseudonym`/`bio`/`icon`/images. `next_cursor` values are real. Facts: `docs/polymarket/data-api-wallets.md`.

`W` = `0x6ac5bb06a9eb05641fd5e82640268b92f3ab4b6e` (a directional sports wallet).

| File | Request (`/v2/...`) | Captured (UTC) |
|---|---|---|
| `v2_trades_sample.json` | `trades?condition=<cid>&limit=5&taker_only=false` (2 of 5 rows; cursor blanked) | 2026-12-16 (PR #69) |
| `v2_positions_closed_sample.json` | `positions?user=<wallet>&status=CLOSED&limit=2` (1 row) | 2026-12-16 (PR #69) |
| `v2_leaderboard_sports_p1.json` | `leaderboard?category=sports&time_period=month&sort_by=PNL&limit=3` | 2026-12-16T14:42:11Z |
| `v2_leaderboard_sports_p2.json` | the same with `cursor=<p1 next_cursor>` | 2026-12-16T14:42:12Z |
| `v2_positions_closed_p1.json` | `positions?user=W&status=CLOSED&sort_by=TIMESTAMP&sort_direction=DESC&limit=5` | 2026-12-16T14:42:12Z |
| `v2_positions_closed_p2.json` | the same with `cursor=<p1 next_cursor>` | 2026-12-16T14:42:12Z |
| `v2_positions_redeemable.json` | `positions?user=W&status=REDEEMABLE&limit=5` | 2026-12-16T14:42:12Z |
| `v2_positions_redeemable_lost.json` | `positions?user=W&status=REDEEMABLE_LOST&limit=5` | 2026-12-16T14:42:13Z |
| `v2_positions_closed_since.json` | `positions?user=W&status=CLOSED&sort_by=TIMESTAMP&sort_direction=DESC&start=1797345753&limit=5` | 2026-12-16T14:42:33Z |
| `v2_positions_closed_nongame.json` | `positions?user=W&status=CLOSED&sort_by=TIMESTAMP&sort_direction=DESC&end=1795468850&limit=5` (first row is the non-game `next-ceo-of-nvidia`, the rest NBA game rows) | 2026-12-16T14:42:33Z |
| `v2_trades_user_p1.json` | `trades?user=W&taker_only=false&limit=5` (includes W's maker fills) | 2026-12-16T15:02:49Z |
| `v2_trades_user_p2.json` | the same with `cursor=<p1 next_cursor>` | 2026-12-16T15:02:49Z |

Notes:
- Both paged pairs are pages 1 and 2 of longer lists, so p2 still has `has_more: true` and a cursor. A
  last page (no cursor) is built in test code and marked synthetic.
- `REDEEMABLE` and `REDEEMABLE_LOST` returned the same five rows for `W` (resolved, unredeemed losers,
  `current_price` 0, row `status` "REDEEMABLE"). `REDEEMABLE` (default sort `CURRENT_VALUE` desc) appears
  to include lost rows; dedupe by `token_id` and take "lost" from `current_price == 0`.
