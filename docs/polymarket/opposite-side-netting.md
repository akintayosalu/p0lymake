# Buying the opposite side of a held binary market (US vs International)

Checked 2026-12-24 (all pages fetched that day). Tags: [V-doc] official doc text, [I] inference, [U] unverified.

## Answer

### Polymarket US (docs.polymarket.us)
- [V-doc] One instrument per binary market (the YES/long side). "No" (or "the other team" in a two-team market) is NOT a separate token; the exchange records it as a short position on the same instrument (synthetic NO). `buying-yes-vs-selling-no.md`, `concepts/orders.md`.
- [V-doc] Positions are netted per instrument. "You can hold only one side of a market at a time. Buying the other side cashes out your current position." (`learn/trading/basics/opposing-sides.md`). An API client cannot hold both sides of one market either. The YES-book model: "An ASK first reduces any long YES position, then opens a short one. A BID first reduces a short position, then opens a long one. Buying NO while holding YES sells the YES first." A NO holding shows as a negative `netPositionDecimal`. (`api-reference/orders/overview.md`)
- [V-doc] Outcome by contract count, not dollars: buy fewer than held = reduces; equal = closes; more = switches (excess opens the other side). Remaining = held - bought.
- [V-doc] Worked example (opposing-sides page): hold 10 Yes bought at 0.60, No trades 0.25.
  - Buy 4 No: reduces to 6 Yes; cash out 4 x (1.00 - 0.25) = 3.00.
  - Buy 10 No: closes; cash out 7.50.
  - Buy 15 No: 10 Yes cashed out for 7.50, the other 5 open as No costing 5 x 0.25 = 1.25 (pays 5.00 if No wins).
- Conversion price [V-doc, by the example]: the closing leg books at the other side's fill price, i.e. a sale of YES at (1 - p_other). It is not a $1 pair-merge at a fixed price. Realised P&L on the closed part = (1 - p_other) - entry price per share (0.75 - 0.60 = +0.15 in the example) [I].
- App vs API: the doc describes one model (YES-book netting); the API page states the same ("Buying NO while holding YES sells the YES first"). No doc says the app differs. The operator's "converted" message is consistent with this [I]. Exact app wording not found.
- Order mapping [V-doc]: `ORDER_INTENT_BUY_LONG` = buy YES; `SELL_LONG` = sell YES; `BUY_SHORT` = buy NO; `SELL_SHORT` = sell NO (close a long NO). `price.value` is always the long (YES) price; buying NO at 0.83 means `price.value` 0.17. Buying NO at 0.40 is economically identical to buying YES at 0.60 and lands on the same book level. Alternatively `outcomeSide` + `action` (takes precedence if both sent). Resting orders: bidding YES at 0.60 and NO at 0.40 together gives a "self-match error"; use different price levels.
- `api-reference/orders/close-position-order.md` exists ("closes all contracts held in a market"); not fetched.
- Fees [V-doc fees.md]: `Fee = Theta x C x p x (1-p)`; charged when an order removes liquidity (taker); none on cancel/expire/reject; rounded to $0.01, banker's rounding; total over a multi-fill order never exceeds the banker's rounding of the cumulative exact fee. API taker trades get a 70% rebate on taker fees 2026-11-21 to 2026-12-31. The fee page and the opposing-sides page say NOTHING about fees on closing/opposing trades. [I] a buy-NO that nets against a long is just a taker order, so the normal formula applies to the whole order, with p = the price of that order (p(1-p) is symmetric between YES price and NO price, so side of quote does not matter). No separate "conversion" fee is documented. [U] confirm with a tiny live order or support.
- Margin/buying power [V-doc collateral-and-margin.md]: longs pay price, no extra margin; shorts (NO) post $1.00 per contract margin and receive the sale price, so a NO position is fully collateralised at cost (1 - YES price). Open orders are assessed "with offsets for any existing position the orders would close". Closing a long by buying NO releases the held position's value as cash at the cash-out price. Portfolio margining considers the whole set of positions. "Mutually exclusive collateral return" (short A and short B in a one-winner event reduces margin) applies to mutually exclusive events (examples: elections) [V-doc]; it does not mention soccer or same-market sides.

### Soccer on US
- [V-doc] `faqs/sports-faqs.md`: contract type "Winner (w/ ties)" = "Three Contracts per game (Team A Win, Team B Win, Draw). Exactly one settles at $1.00, the others at $0.00." Each is settled separately. Result is 90 min plus stoppage unless stated. `trader-guide/sports-schema.md`: `soccer_team_full_time_winner` = "Moneyline (3-way)", outcome type `drawable_outcome`.
- [I] So Team A, Team B and Draw are three distinct instruments, each with its own YES/NO. Holding YES on A and YES on B is two long positions, not netted against each other (positions net only within one instrument). Buying "No" on A is a short on A, not a long on B or Draw. [U] whether the US exchange applies cross-instrument collateral return to the three legs (docs only describe it for mutually exclusive events generally).
- NBA/NFL moneyline (two-team): one instrument with a `long_participant_id` naming the side that pays out. Buying the other team is documented as a short on that instrument (`buying-yes-vs-selling-no.md`: "Buying 'No' (or the other team in a two-team market) is recorded ... as a short position"). [U] Whether the app shows two team-labelled "markets" that map to the same instrument; the docs imply yes.

### Polymarket International (docs.polymarket.com)
- [V-doc] Every binary market has YES and NO ERC-1155 outcome tokens; split turns pUSD into a YES+NO pair, merge turns a pair back into pUSD, tokens can be "traded, merged, or redeemed" (`trading/positions/how-positions-work.md`, `manage.md`). Holding both at once is implied (they are independent tokens in the wallet); not stated in one sentence.
- [V-doc] Merge is an explicit user action ("Merging converts a complete set of outcome tokens back into pUSD") submitted via Relayer / deposit wallet, gasless guide linked. No doc describes any automatic conversion by CLOB or UI. [V by absence] The only "convert" in the docs is the negative-risk NO to other-outcomes' YES conversion, an explicit action.
- [V-doc] Fees page covers only taker trading fee (`C x feeRate x p x (1-p)`, sports 0.05, takers only, deposits/withdrawals none). It says nothing about merge/split fees. [U] merge fee: none documented; gas is covered by the relayer [I].
- Consequence: on Intl, buying the other token never closes the first; the trader pays two taker fees and holds a hedged pair worth $1 at resolution. Closing via merge returns $1 per pair without paying a fee (undocumented fee, assumed zero [I]).

## Modelling guidance for the paper simulator (all [I] from the above)
- For Phase 5 (US): keep one net position per instrument, signed (long YES positive, short negative). A buy of the opposite side is a taker fill that first closes min(N, M) shares at price (1 - p_other) for the sold side, then opens the remainder. Cash released = min(N, M) x (1 - p_other); cost of the opened remainder = remaining x p_other. Equivalent to a SELL of YES at (1 - p_other).
- Fee: charge one taker fee Theta x M x p x (1-p) on the whole opposite-side order (M = shares bought), p = the price paid for that side; the fee is the same whether p is the YES or the NO price. Per-fill banker's rounding to cents with the cumulative cap. Conservative alternative: charge on the total, no discount for the closed part. [U] If the exchange only charges on the closing leg or waives it, the sim is conservative.
- Exposure: two followed wallets on opposite sides means net exposure = |N - M|, and only that is at risk. A copy sim that records both as separate positions overstates margin, double counts fees paid at entry and overstates PnL variance. Real-world P&L is locked in the moment they overlap: min(N, M) x ((1 - p_other) - entry_price) per share.
- Soccer (3 instruments): do not net A against B or Draw; model each instrument independently. Consider cross-leg hedge value as an analytics-only item.
- For Intl paper (if retained): two tokens held separately, both fees paid, no netting; position stays until resolution or explicit merge.
- Same-instrument resting orders on opposite sides at complementary prices self-match on US; the sim should reject them.

## Example payload (doc-sourced, shape only)
```json
{"intent": "ORDER_INTENT_BUY_SHORT", "price": {"value": "0.17"}}
```
Buys NO at 0.83 (price.value = 1 - 0.83). Positions: `netPositionDecimal` negative for a NO holding.

## Unknowns
- [U] Whether a fee is charged on the closing/cash-out portion of an opposite-side buy (not stated anywhere; formula assumed to apply to the whole order).
- [U] Exact app wording of the "converted" message and whether it matches the opposing-sides page; rulebook/CFTC filings not searched.
- [U] Exact `api-reference` response when a BUY_SHORT order crosses a long (fill/position fields); `close-position-order` not read.
- [U] Cross-instrument collateral return for soccer three-way legs.
- [U] Intl merge fee (none documented); whether CLOB ever auto-merges (no doc says so).
- Fetch tool summarised pages (could not quote verbatim); the figures above came through that summarisation. Re-check the opposing-sides example before relying on exact numbers.

## Sources (checked 2026-12-24)
- https://docs.polymarket.us/learn/trading/basics/opposing-sides.md
- https://docs.polymarket.us/learn/trading/basics/buying-yes-vs-selling-no.md
- https://docs.polymarket.us/concepts/orders.md
- https://docs.polymarket.us/api-reference/orders/overview.md
- https://docs.polymarket.us/market-structure/collateral-and-margin.md
- https://docs.polymarket.us/market-structure/mutually-exclusive-collateral-return.md
- https://docs.polymarket.us/fees.md
- https://docs.polymarket.us/faqs/sports-faqs.md
- https://docs.polymarket.us/trader-guide/sports-schema.md
- https://docs.polymarket.us/trader-guide/positions-risk.md
- https://docs.polymarket.us/llms.txt (index)
- https://docs.polymarket.com/trading/positions/how-positions-work.md
- https://docs.polymarket.com/trading/positions/manage.md
- https://docs.polymarket.com/trading/fees.md

## Verbatim check (2026-12-24)

Re-fetched https://docs.polymarket.us/learn/trading/basics/opposing-sides.md to confirm partial reduction, because the first pass summarised pages:
- "In each market, you can hold only one side at a time."
- "Depending on how much you buy, your position is reduced, closed, or switched to the other side."
- Reduces: "You buy fewer contracts on the other side than you hold. Part of your position is cashed out, and the rest stays open."
- "Your new position = contracts held − contracts bought on the other side"; "This is based on the number of contracts, not the dollar amount."
- Example: holding 10 Yes at $0.60, No at $0.25, "You buy 4 No contracts" → "4 of your Yes contracts are cashed out. You now hold 6 Yes contracts." (4 × ($1.00 − $0.25) = $3.00 cash out)
- "Before the order goes out, a confirmation message in the app explains that this buy cashes out the position you hold."
