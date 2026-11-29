1. Chose: tenant isolation (firm_id from API key on every query), idempotent bulk ingest with per-row rejects, append-only ledger (DB triggers) with reversals, audit log, as-of balances, monthly summaries, roles.
2. Money is integer minor units + Decimal parsing; no floats ever touch storage. JPY has 0 decimals.
3. Writes use BEGIN IMMEDIATE so balance/duplicate checks and inserts are atomic; tested with 25 racing withdrawals.
4. Duplicates: exact replay via (firm, external_id) is a no-op; same id with different payload is rejected; lookalikes are flagged, not blocked.
5. Reversals post today (not the original date), so already-reported past balances stay true. Trade-off: as-of reports still show the mistake until the reversal date.
6. Risks: reversals bypass the overdraft check on purpose (corrections must always be possible), so a balance can go negative after one. A backdated debit can also change past as-of balances.
7. Skipped: transfers (need two linked atomic entries), export, per-firm rate limits, key rotation/admin API, pagination on audit.
8. Support role sees balances only, no memo/history. Audit rejects are not logged (only successful writes).
9. 100x load: SQLite single-writer lock is the ceiling. Move to Postgres, use SELECT FOR UPDATE on a per-client balance row, add materialized monthly rollups.
10. Date math uses server local date; should be UTC and per-firm timezone. Developed on Python 3.14.