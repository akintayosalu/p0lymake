# ADR 0002: Compact band storage for order-book data; store format 2 only

Status: Accepted when the operator approves `docs/plans/phase1-book-storage.md` for implementation (decisions complete 2026-12-13). Supersedes ADR 0001's book schema and its format-1 compatibility.

**Context.** The first live run grew the store by 2.1 to 2.8 GB/hour; 98.7% of that was JSON book events at about 2,080 B each, and the recorder fell behind on USB flash. From 2026-12-14 (NEX), the exchange sequences book changes per market with `(epoch, seq)`.

**Decision.**
- Market data checks the exchange sequence live and resyncs exactly the assets with gaps (the inferred drift backstop is deleted).
- It publishes only band events (best bid/ask plus depth within W, with entered levels), for the first outcome of binary markets and for both outcomes of negRisk markets by default.
- Store format 2 writes them to `book_token`, `book_run`, `book_epoch`, `book_event` and `book_level`: integer micros, primary keys `(token_no, ts_us, run_no, local_seq[, side, price])`, WITHOUT ROWID, no secondary indexes.
- The exchange epoch and seq are stored for provenance. `local_seq` per (token, run) is the key and the loss check.
- `event_id` is derived.
- No raw book text is stored.
- Everything else stays in `events`.
- Book rows older than 30 days are deleted. `events` stays append-only.
- The legacy book types are deleted, and the store opens format 2 only (old files: plain SQL or tag `store-format-1`).

**Consequences.**
- About 75 B logical per band delta, about 100× less data per original delta.
- Reads and retention use the primary key only.
- Book data is read with `read_book`.
- Depth beyond W and raw text are not recorded.
- The file levels off.

**Revisit when** the band is too narrow for Phase 3 fills, values exceed 6 dp, the mirror check fails, NEX sequencing behaves unlike its docs, or the store moves to Parquet.
