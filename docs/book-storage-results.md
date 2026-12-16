# Book storage: how much disk the new format saves

Measured results of the Phase 1 book storage rework (`docs/plans/phase1-book-storage.md`).
All numbers come from the hourly `measure.jsonl` rows of real runs on the same external drive.

## Headline

- **About 50 times less disk per order-book update** for the same kind of market activity.
- **A busy hour went from 2.4 GB to 23 MB.**
- **A whole 11-hour night took 88 MB.** The old format wrote 7.3 GB in 3 hours.
- Nothing was lost to get there: every stored book is exact against the exchange's own book,
  checked live about a million times with no mismatch.

## The runs compared

| | Old format, 3 h run | Old format, NEX capture | **New format, recording run** |
|---|---|---|---|
| When (UTC) | 2026-12-13 18:15 to 21:20 | 2026-12-14 23:36 to 2026-12-15 01:54 | **2026-12-16 02:11 to 13:10** |
| Length | 3.1 h | 2.3 h | **11 h** |
| Scope | all line types, 282 to 378 tokens | moneylines, 42 to 52 tokens | **moneylines, 34 to 38 tokens** |
| Store at the end | 7.3 GB | 4.17 GB | **88 MB** |
| Busiest hour | 2.78 GB | 2.37 GB | **23 MB** |
| Quietest hour | not measured (no quiet hours) | not measured (no quiet hours) | **1.5 MB** |
| Daily rate over the run | about 55 to 60 GB | about 43 GB | **0.20 GB** |

The NEX capture is the fairest comparison: the same matching engine (NEX), the same moneyline
scope and a similar number of tokens. The 3 h run also recorded spreads and totals.

## Like for like: bytes per book update

Different nights carry different traffic, so compare the disk used per incoming book update.

| | Busiest hour | Book updates received | Store growth | **Per update** |
|---|---|---|---|---|
| Old format (NEX capture, 2026-12-15 00:36 to 01:36) | Sunday NFL and NBA | about 1.06 million | 2.37 GB | **about 2,230 bytes** |
| New format (recording run, 2026-12-16 03:11 to 04:11) | Tuesday NBA and NHL | about 550,000 | 23.4 MB | **about 42 bytes** |

That is about **53 times smaller per update**. Per token per hour it is about 74 times smaller
(45.5 MB against 0.62 MB).

"Book updates received" for the new format adds the band events stored (195,559) to the
updates the recorder deliberately did not store: the mirrored side of a two-team market
(`book_not_recorded`, 273,641), changes outside the band (`out_of_band`, 81,484) and
snapshots identical to the band already held (`snapshot_unchanged`, 2,772).

## Where the saving comes from

1. **No raw text.** The old format kept the exchange's JSON text beside every book event. The
   new one stores parsed numbers only.
2. **Only the band near the price.** Depth within 5 cents of the best bid and the best ask is
   kept; deeper levels are not. Smart-money tracking only needs prices near where trades happen.
3. **One book per two-team market.** In a two-team market one team's book is the exact mirror of
   the other's (a bid at 40 cents on one is an ask at 60 cents on the other). The recorder stores
   one and checks the mirror live. Three-way (negRisk) markets still store both books.
4. **Compact tables.** Prices and sizes are integers in a narrow `book_level` table without
   row ids, instead of JSON bodies. A band update costs about 66 bytes (measured on real data
   in the I1 integration test).
5. **30-day book retention.** Book data older than 30 days is deleted hourly. Trades,
   discovery and feed status are kept forever. At the measured rates (0.20 GB a day over the run, 0.32 GB a day in the busiest hour),
   30 days of book data is about 6 to 10 GB.

## Quality of the data

From the 11-hour run (`run e1b73b06`):

| Check | Result |
|---|---|
| Live mirror checks (two-team markets) | about 1.0 million, **0 violations** |
| `book_mismatch_at_seq` (our book against the exchange's at the same sequence number) | **0** |
| Resyncs of any kind, including sequence gaps | **0** |
| Overflow, recorder failures, bus stalls | **0** |
| Server disconnects | 4, all reconnected on their own |

Three-way markets did not trade during the run, so `both_books` stays `"neg_risk"` (OQ20, OQ22).

## Sources

- New run: `/Volumes/poly/polymake-run1/runs/20261216T021153Z_e1b73b06-…/measure.jsonl`
- NEX capture: `/Volumes/poly/polymake-nex/runs/20261214T233600Z_90bbb7e9-…/measure.jsonl`
- 3 h run: `/Volumes/poly/polymake-3h/runs/20261213T181556Z_4007b6a2-…/measure.jsonl`
- Bytes per band update on real data: `tests/integration/test_band_record.py` (I1).
