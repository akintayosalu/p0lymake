# Cloud (AWS) access to Polymarket International public data

Checked 2026-12-24. Tags: [V] verified in official docs/ToS (fetch tool summaries, not raw pages); [TP] third-party, unverified; [I] inferred; [U] unknown; [P] measured by the operator's live probe. The operator ran a live probe from AWS us-east-1 the same day (section 0); the docs research below predates it.

## 0. Live probe from AWS us-east-1 (operator, 2026-12-24) [P]
One-off smoke test from an AWS host in us-east-1 (Virginia), public endpoints only, no credentials. Times are single requests, so read them as rough latencies.

| Check | Result |
|---|---|
| `GET https://polymarket.com/api/geoblock` | 200, `blocked: true`, country US, region VA. Expected: the US is close-only for orders. Data reads below are unaffected. |
| Gamma `GET /markets?limit=1` | 200, 0.05 s |
| Data API v2 `GET /v2/trades` | 200, 0.05 s. The v1 `/trades` returns **410** (retired); our client uses v2. |
| CLOB `GET /book` | 200, 0.12 s |
| Market WebSocket `/ws/market` subscribe | ok, first message after 0.55 s |
| Edge | Cloudflare, `IAD` (Ashburn) |

No AWS or datacenter blocking was seen on any public read. Result: us-east-1 is fine for the read-only recorder, paper run, wallets job and explorer (picked for the server, `docs/runbook-server.md`). The geoblock flag matters only for placing real orders, and nothing on the server places any.

## Answer

### 1. Geo-restriction: data vs orders
- [V] Official geoblock check: `GET https://polymarket.com/api/geoblock` (on polymarket.com, not the API hosts). Returns `blocked`, `ip`, `country` (ISO alpha-2), `region`. Docs say orders from blocked regions are rejected.
- [V] The docs describe restrictions only in terms of order placement and closing positions. Tiers: blocked entirely (IR, SY, CU, KP, Crimea/Donetsk/Luhansk); close-only on frontend and API (about 40 incl. US, GB, DE, FR, IT, RU, AU, BR, SG, TH, TW, BE, PL...); close-only on frontend only (IE, JP, MT sports, NL, KR).
- [V] The geoblock docs do NOT say public market data (Gamma, Data API, CLOB reads/WS) is geo-restricted. No document found states it is geo-blocked either.
- [V] For a US operator, the US is "close-only", so the geoblock endpoint returns `blocked: true` for a US IP. For a read-only platform that flag is about order placement, not data.
- [U] No official statement that US IPs are allowed to read data. A 2022 Polymarket blog said information and data visualisation stay globally accessible [TP-ish, old, https://blog.polymarket.com/compliance-update-january-2022/, snippet only]. A help article says polymarket.com is not accessible to US residents for deposits/trading [snippet only].
- Practical: an AWS us-east-1 host is a US IP. Geoblock says `blocked: true`, but data reads work. The 2026-12-24 probe confirmed both (section 0).

### 2. Cloudflare / datacenter / AWS
- [V] Rate limits are IP-based via Cloudflare throttling with sliding windows; excess requests are queued/delayed, not rejected.
- [V] Polymarket docs list "Primary Servers: eu-west-2" (London) and "Closest Non-Georestricted Region: eu-west-1" (Dublin) on the geoblock page.
- [V] Official PrivateLink doc (https://docs.polymarket.com/trading/dublin-privatelink.md): beta; VPC endpoint in Dublin (eu-west-1) to a London (eu-west-2) service; covers NEX trading API, market WS and user WS. Estimated RTT Dublin to London: public internet via Cloudflare p50 ~20-30 ms, p99 ~50-240 ms; PrivateLink p50 ~11-12 ms, p99 ~12-14 ms. Docs say any eligible Polymarket user with a Dublin VPC can request it, no min volume or KYC (as summarised; check page). Not needed for research.
- [TP] Vendor posts (proxy/VPS sellers) claim Cloudflare blocks datacenter IPs, mostly on CLOB POST (orders). Anecdotal, sales-oriented, nothing AWS-specific for public reads. A Fly.io forum thread reports Cloudflare 403 from Polymarket calls (https://community.fly.io/t/cloudflare-403-blocks-when-accessing-third-party-apis/26631) [TP, not opened in full].
- [V-absent] No official doc mentions blocking AWS or cloud ranges for public reads.
- [TP] DNS for API hosts resolves to Cloudflare/CloudFront anycast, so the edge is nearby wherever you are; the origin is London [I]. Latency from us-east-1 not documented; London is ~5,570 km from New York (vendor blog, https://newyorkcityservers.com/blog/polymarket-server-location-latency-guide). Rough expectation: ~70-90 ms RTT [I, my estimate, not sourced]. eu-west-1/eu-west-2 would be lower latency; eu-west-1 is non-georestricted (the doc's own phrase), which matters only if trading.
- Implication for D3: if non-US hosting is wanted, eu-west-1 is the doc-endorsed non-restricted region, but a US operator physically in the US should not treat a foreign server as changing eligibility (see 3).

### 3. Terms of Use (https://polymarket.com/tos, via fetch summary)
- [V] Trading is not permitted for persons residing in Restricted Jurisdictions (US listed). Section 4.1: restricted users "are only permitted to use the Content Features on the Site" (informational content). So reading is expressly contemplated for restricted users.
- [V] Using a VPN to circumvent restrictions is "STRICTLY PROHIBITED". Do not route a US operator's trading via non-US hosting; hosting a read-only collector abroad is not addressed [U] and we recommend not doing it purely to evade.
- [V] Prohibited: "data mining tools, robots, crawlers, or similar data gathering and extraction tools" and harvesting information from the Site "for unauthorized purposes"; manual monitor/copy.
- [V] "Data" is defined as accessible "directly or through an API, or any other means, including on-chain", raw/derived/aggregated. Prohibited: non-retail professional capital-markets entities using the data, and reselling/redistributing Data to Capital Market Clients, unless agreed in writing. The ToS "reserves the right to grant access to public on-chain infrastructure and the Company's builder program".
- [U] The ToS summary does not explicitly bless the public Gamma/Data/CLOB APIs for personal research. They are documented publicly with published rate limits, which is strong implied permission, but the crawler/scraper clause is ambiguous for an always-on collector. Risk: low-moderate for non-commercial research; higher if data is resold or the operator is a professional trading firm. Needs reading the actual ToS text and possibly asking Polymarket (builders / support).
- [TP] Related: https://institute.polymarket.com/data ("Making Polymarket Exchange Data Accessible for Research") exists; not opened. Potential official research-data route.

### 4. Rate limits (https://docs.polymarket.com/api-reference/rate-limits, [V], per 10 s sliding window per IP, throttled)
- General 15,000/10s; `/ok` 100/10s.
- Gamma: general 4,000; `/events` 500; `/markets` 300; `/markets`+`/events` listing 900; `/comments` 200; `/tags` 200; `/public-search` 350.
- Data API v1: general 1,000; `/trades` 200; `/positions` 150 (`/closed-positions` 150); `/ok` 100. Data API v2: general 800 (all `/v2`); `/v2/trades` 300; `/v2/positions` and `/v2/positions/combos` 200; `/v2/activity` and combos 200; `/prices-history` 200; `/status` 100. (See data-api-wallets.md for snapshot export 429 / Retry-After.)
- CLOB market data: `/book`, `/price`, `/midpoint` 1,500 each; `/books`, `/prices`, `/midpoints` 500 each; tick size 200; CLOB general 9,000. CLOB `prices-history` has no CLOB-specific row on the page; the Data API list has `/prices-history` 200 [U which host it refers to].
- WebSocket `wss://ws-subscriptions-clob.polymarket.com`: `/ws/market` and `/ws/user` "No application-level limit"; `/beta/ws/market` 50 connections per IP; `/beta/ws/user` 20 per IP and 10 per API key. Clients behind one NAT share per-IP allowance. Per-connection token/subscription caps are not on the rate-limits page (see clob-market-websocket.md Unknowns).
- Always-on server: use one `/ws/market` connection (or few), cache Gamma metadata, back off on 429/slow responses. Note the earlier note in clob-market-websocket.md said the page lists no WS limits; the page now lists the table above (re-fetched 2026-12-24).

### 5. Polymarket US (docs.polymarket.us), brief
- [V] Public market data API at `https://gateway.polymarket.us`, "No API key needed"; no geographic restriction stated on the intro page or rate-limits page.
- [V] Rate limit 25 req/s general, enforced per source IP and Cloudflare location (keys from the same IP share counters); 429 with advice to wait >=1 s and back off; prefer WebSocket over polling; cache metadata. Higher limits: email support@polymarket.us.
- [U] No statement about cloud/AWS IP blocking; KYC/geo rules apply to trading, not documented for public data.

## Example payloads
Geoblock response (doc-sourced):
```json
{"blocked": true, "ip": "203.0.113.42", "country": "US", "region": "NY"}
```

## Unknowns / recommended next step
- Done 2026-12-24 (section 0): the live probe from us-east-1 found geoblock, Gamma, Data API v2, CLOB `/book` and the market WS all reachable. v1 `/trades` answers 410. Rerun the same checks if the server moves region.
- Whether US IPs get 403 on public reads: none seen from us-east-1 (section 0). There is still no official statement.
- Cloudflare bot-score behaviour for AWS ranges: no blocking seen in one probe. Sustained load is untested (watch `poll_failed` in the paper run's hourly line).
- Full ToS text on APIs/crawlers not read verbatim (fetch summary only).
- Latency from us-east-1: undocumented by Polymarket. Single requests in the probe took 0.05–0.12 s for REST, and 0.55 s to a WS subscribe ack (section 0).

## Sources (all checked 2026-12-24)
- https://docs.polymarket.com/api-reference/geoblock (and .md)
- https://docs.polymarket.com/api-reference/rate-limits
- https://docs.polymarket.com/trading/dublin-privatelink.md
- https://polymarket.com/tos
- https://help.polymarket.com/en/articles/13364163-geographic-restrictions (search snippet only)
- https://docs.polymarket.us/api-reference/rate-limits.md
- https://docs.polymarket.us/api-reference/introduction.md
- [TP] https://newyorkcityservers.com/blog/polymarket-server-location-latency-guide
- [TP] https://community.fly.io/t/cloudflare-403-blocks-when-accessing-third-party-apis/26631
- [TP] https://blog.polymarket.com/compliance-update-january-2022/ (snippet)
- [TP] https://institute.polymarket.com/data (not opened)
