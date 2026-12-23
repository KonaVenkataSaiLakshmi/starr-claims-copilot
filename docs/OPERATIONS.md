# Operations

## Topology
`postgres` (state) · `minio` or any S3-compatible store in India (files) · `api` (stateless, `RUN_WORKER=false`) · `worker` x N (`python -m app.worker`) · optional SOAP mock. `docker compose up --build --scale worker=3`. Single host pilot: `docker compose -f docker-compose.lite.yml up`.

## Configuration that matters
`DATABASE_URL` (empty = SQLite), `BLOB_BACKEND=s3` + `S3_*`, `S3_SSE`, `SCRATCH_DIR` (fast local disk, wiped per claim), `WORKER_THREADS` (about one per core), `DB_POOL_SIZE`, retention days, `TZ` (the `day` buckets use the server's local day; set it, compose uses Asia/Kolkata).

## Schema and upgrades
Versioned migrations in `app/db.py` (`schema_version`); every process applies pending ones under an advisory lock at start, so rolling deploys are safe. Add a migration by appending to `MIGRATIONS` and handling it in `_migrate`. A database from before migrations is refused with a clear error.

## Scaling workers
Watch `queue_depth` and `machine_turnaround_s.p95`. Add replicas while depth stays above what one cycle clears. Workers lease jobs with `FOR UPDATE SKIP LOCKED`; a crashed worker's lease expires (10 minutes, renewed on progress) and the claim is retried by another. `SIGTERM` finishes the claims in flight (compose gives 2 minutes) then exits.

## Backups and recovery
- **Postgres:** continuous WAL archiving with point-in-time recovery, daily base backup, tested restores. The audit chain is in Postgres; `GET /api/audit/verify?full=true` after a restore proves it is intact.
- **Object store:** versioning on (compose enables it on MinIO), replication to a second site in India. Originals are immutable and content-addressed, so replication is append-only. Page JPEGs and OCR records need no backup (regenerated).
- **RPO/RTO** are set by your Postgres setup; the application has no other durable state.

## Retention
`python -m app.retention [--dry-run]` (cron, or `RETENTION_INTERVAL_H` on workers). Derived data expires by TTL; originals are purged after `RETAIN_ORIGINALS_DAYS` from the decision unless the claim has a legal hold (`POST /api/claims/{id}/hold`); the analysis record, result and audit trail are never deleted. Each purge is an audit event. On S3 you can enforce the derived TTLs as lifecycle rules instead:
```json
{"Rules": [{"ID": "pages", "Filter": {"Prefix": "pages/"}, "Status": "Enabled", "Expiration": {"Days": 90}},
           {"ID": "ocr", "Filter": {"Prefix": "ocr/"}, "Status": "Enabled", "Expiration": {"Days": 14}}]}
```
Do not put a lifecycle rule on `originals/` or `analysis/`; purge originals only through the job, which respects holds and shared files.

## Monitoring
`/health` (database, blob backend, queue depth), `/api/metrics`, `/api/analytics`. Alert on: queue depth growing for 15 minutes, `failed` claims, p95 machine turnaround, `GET /api/audit/verify` not intact, Postgres replication lag, bucket errors. Keep an eye on `stats_daily` freshness (`built_at`).

## Security
Private subnet for Postgres and the store; encryption at rest (`S3_SSE`, disk encryption for Postgres); TLS to both; least-privilege credentials per service; the model call goes to `LLM_BASE_URL`, which must be in-region for real claims.

## Event relay, assistant and chat
- **Relay lag**: Control tower > System health > Event relay. `lag` is audit rows not yet published; it grows during a Kafka outage and drains on recovery (cursor only advances on acknowledged batches). Several processes may run the relay; a database lease keeps one active.
- **Assistant audit**: every claim the assistant opens writes `assistant.view` with the officer's name; document downloads write `officer.document_downloaded`.
- **Chat limits**: 40 files / 25 MB each / 60 pages per file, 20 new conversations and 60 messages per minute per client address (in-memory; put a gateway limiter in front for multiple API replicas).
- **Word/Excel uploads** need LibreOffice in the image (`--build-arg WITH_OFFICE=0` removes it; `.docx`, `.xlsx` and `.txt` are then converted by `app/office.py`, other formats refused politely).
