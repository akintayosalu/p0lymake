# Polymarket API notes

Maintained by the `polymarket-researcher` agent. There is one file per topic, each with an answer, example payloads, unknowns, and sources with the date each was checked.

Start from https://docs.polymarket.com (International: public data, close-only for US users) and https://docs.polymarket.us (Polymarket US: execution venue, needs KYC).

## Index
- `gamma-sports-markets.md`: Gamma market/event discovery for sports.
- `clob-market-websocket.md`: CLOB market WS channel.
- `clob-ws-book-storage-rq.md`: book storage research.
- `lifecycle-and-ws-sequencing.md`: market lifecycle and WS ordering.
- `sports-kickoff-resting-orders.md`: kickoff behaviour for resting orders.
- `polymarket-us-api.md`: Polymarket US execution API.
- `phase3-signals-backtest.md`: Phase 3 live wallet polling, backtest price sources (prices-history), fees (Intl and US), on-chain attribution options.
- `phase4-paper.md`: Phase 4 paper trading: kickoff book clear (`clearBookOnStart`, `secondsDelay`), sports score WS, sports resolution timing, taker fee, tick/min size.
- `data-api-wallets.md`: Data API v2 (trades, positions, activity, leaderboard, resolutions), rate limits, and the NEX wallet-join problem.
