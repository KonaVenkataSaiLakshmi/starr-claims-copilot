# Scale: capacity model, measurements, and the path beyond

## Workload from the brief
40,000 claims a month, 10 to 40 pages each (taken as 25): about 1,330 claims and 33,000 pages a day, roughly 55 claims an hour on average. Plan for a 10x peak (month-end, backlog replay): about 550 claims an hour, 0.15 a second.

## Compute (measured on a 2-core sandbox)
| Step | Measured | Note |
|---|---|---|
| Render (pdftoppm, 200 dpi) | 0.22 s per page | one core |
| OCR (Tesseract, cold cache) | 0.55 s per page | one core |
| Parse, fraud, rules, persist | about 0.05 s per claim | warm path in evals |
A 25-page claim costs about 20 core-seconds, so one core clears about 180 claims an hour. The average load is 0.3 core, the 10x peak about 3 cores. Real phone photos can be 2 to 3 times slower than these sample scans, so size for 8 to 10 cores at peak and scale workers by queue depth (`/api/metrics` `queue_depth`). Workers are stateless; add replicas with `docker compose up --scale worker=N`.

## Storage: where the bytes are
Measured on 12 sample claims: original 190 KB per page, rendered PNG 865 KB, stored JPEG (q80) 253 KB, OCR record 1.5 KB. One million pages a month:

| Data | Policy | Per month | Steady state |
|---|---|---|---|
| Originals (immutable, content-addressed) | kept about 7 years after the decision | about 190 GB | about 16 TB at 7 years |
| Page JPEGs (cache, regenerable) | 90-day TTL | about 250 GB | about 750 GB |
| Same pages as PNG (what a naive design keeps) | | about 865 GB | about 2.6 TB at 90 days |
| OCR records (cache) | 14-day TTL | small | small |
| Analysis record per claim (gzip JSON, the evidence) | kept | about 1 GB | grows slowly |
| Postgres rows (claims, flags, registry, audit) | kept | about 1 GB | about 12 GB a year |
JPEG instead of PNG is a 3.4x saving; the TTL means pages of old claims cost nothing until someone opens them, when they are re-rendered from the original in under a second. Sample density may differ from your real scans: scale the originals line by your real average file size.

## Database measurements (PostgreSQL 16, one machine, 1,000,000 claims loaded)
1 million claims is 25 times the brief's monthly volume, inside a 30-day window, plus 2 million audit events and 2 million registry pages. `python scripts/bench_db.py --claims 1000000`.

| Operation | p50 | p95 |
|---|---|---|
| Officer queue page (100 rows, lane priority) | 0.6 ms | 2.8 ms |
| One lane, deep page | 8 ms | 12 ms |
| Claim detail / flags of 100 rows / queue depth | 0.3 / 1.1 / 1.5 ms | 1 to 3 ms |
| Audit trail of one claim | 0.3 ms | 1.1 ms |
| Duplicate check (bill number, page hash, dates+total) | 0.2 to 0.5 ms | under 1 ms |
| Audit append (global hash chain) | 0.4 ms | 0.7 ms |
| Analytics, 30-day window | 110 ms | built once, then cached rollups |
| Metrics, 30-day window | 77 ms | 88 ms |
| Lease jobs, 8 concurrent workers, no duplicates | 1,830 leases per second | |
At the brief's real volume every dashboard query is a small fraction of these numbers.

What the benchmark changed (each was a real finding at 1M rows):
- Officer queue 540 ms to 0.6 ms: the queue is now a partial index holding only undecided claims, so decided history never slows it.
- Audit lookup by claim 95 ms to 0.3 ms: missing index.
- Dashboard 1.4 s to 0.11 s: closed days come from a small `stats_daily` rollup; only today is aggregated live.
- Duplicate detection is three indexed lookups (bill number, page hash, dates+total), not a scan of every bill.

## What limits you, in order
1. **OCR CPU.** Add worker replicas. Nothing else changes.
2. **Postgres writes.** One primary handles thousands of claim updates a second; the only global serialisation point is the audit hash chain (0.4 ms per event, about 2,000 events a second, about 25 times the peak need).
3. **Object storage bandwidth.** Page and original reads are by key; put the store close to the workers.
4. **Beyond about 100 million audit rows:** partition `audit` by `seq` range and keep verifying incrementally from checkpoints (the full walk is streamed in constant memory).

## What is not done here
- The benchmark is one machine with local Postgres; it does not include network latency, replication or failover. Production needs a managed or replicated Postgres with PITR backups (docs/OPERATIONS.md).
- Throughput of real OCR on your real scans is an estimate from sample pages.
- `stats_daily` refreshes the last 7 days every 10 minutes; a decision recorded more than 7 days after receipt is not reflected in the override-rate rollup.

## Would a Redis cache help?
No, not at this size. On the live site a page that asks the database nothing takes as long as one that does (about 0.3 s from India, nearly all of it the network), and the database answers the screens in milliseconds. Redis would be asked over the same kind of network, would show officers slightly old data, and would be one more place holding claim data. The queue and locks already live in PostgreSQL. Look at it again if many app servers show the same busy dashboard and PostgreSQL's CPU is the limit; a read replica would come first.
