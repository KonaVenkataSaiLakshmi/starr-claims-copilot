# Tests, evaluations and stress metrics

Everything below was produced by this repository's own scripts. The commands are given so you can reproduce each number.

## Run it

```bash
pip install -r requirements-dev.txt
pytest -q                                               # unit + integration (SQLite)
TEST_PG_URL=postgresql://user@localhost/starr pytest -q # the same, plus the PostgreSQL variants
python evals/run_evals.py --pack <claims pack>          # gold set (20 labelled claims) -> evals/reports/latest.json
python evals/stress.py --pack <claims pack>             # degraded / tampered variants  -> evals/reports/stress.json
python scripts/bench_db.py --claims 200000 --audit 400000   # DB scale (needs DATABASE_URL, PostgreSQL)
```

## Automated tests (116)

| File | Tests | What it proves |
|---|---|---|
| `test_rules.py` | 10 | room-rent proportional deduction, co-pay, sub-limits, waiting periods, non-payables, rounding |
| `test_api.py` | 9 | the exact test-hook contract, duplicate/impossible-date/total-mismatch planted frauds end to end |
| `test_gold.py` | 1 | the real pipeline stays 20/20 on the labelled claims |
| `test_scale.py` | 24 | leasing (each job once under concurrency), backoff, audit hash chain, duplicate lookups, arrival-order registry, retention |
| `test_intake.py` | 12 | claimant chat, optional claim id, attachments, no policy nagging, repeated name |
| `test_assistant_and_report.py` | 19 | officer assistant, name/policy/typo retrieval, prescriptions KB, page search, citations, reports |
| `test_soap.py` | 11 | SOAP sessions, retries, idempotent submit, reconcile, documented-contract defaults |
| `test_serverless.py` | 8 | database object store, Azure OCR parsing and retries, polling-driven processing, PDF render without poppler |
| `test_events.py`, `test_change_request.py`, `test_requirements.py`, `test_schemas.py`, `test_hindi_and_live.py`, `test_production_stack.py` | 22 | event relay, new claim type + co-pay, brief traceability, schemas, printed Hindi, S3/Kafka contracts |
| `test_no_secrets.py` | 1 | fails if a credential or key-shaped string is committed |

## Gold set (20 labelled claims, local Tesseract, warm OCR cache)

| Metric | Result |
|---|---|
| Fully correct claims | **20 / 20** |
| Decision accuracy | 1.00 (6 approve, 12 partial, 2 query) |
| Field accuracy (name, dates, diagnosis, total) | 1.00 each |
| Payable amount | exact on 20 / 20 (max error ₹0) |
| Fraud flags | precision 1.00, recall 1.00 (2 true positives, 0 false) |
| Time per claim | mean 4.0 s, p95 5.7 s (OCR 2.6 s mean) |
| Compute cost per claim | ₹0.012 mean, ₹0.021 max |

**Read with care:** the bill reader was tuned on these same 20 claims, so this is a regression guard, not a forecast for unseen hospitals.

## Stress set (23 generated variants of pack claims)

**23 / 23 passed.**

| Variation | Passed |
|---|---|
| blur, rotation, heavy JPEG compression, noise | 3/3 each |
| duplicate bill | 2/2 |
| tampered total (total ≠ lines) | 3/3 |
| patient-name mismatch, age mismatch | 2/2 each |
| impossible dates | 2/2 |

By flag: duplicate_bill 2 caught, total_mismatch 3, name_age_mismatch 4, impossible_dates 2; missed 0, false alarms 0.
The variants were written alongside the code, so they probe known failure modes rather than prove unseen-data accuracy.

## Database at scale (PostgreSQL 16, 2 vCPU sandbox, 200,000 claims + 400,000 audit events)

| Operation | p50 | p95 |
|---|---|---|
| Queue page (100 rows) | 1.0 ms | 5.6 ms |
| Claim detail by id | 0.3 ms | 0.7 ms |
| Duplicate lookups (bill no / page hash / dates+total) | 0.3 / 0.7 / 0.3 ms | 3.5 / 1.8 / 0.7 ms |
| Analytics, 30-day window | 32.5 ms | 290.7 ms |
| Audit append (hash chain, advisory lock) | 0.9 ms | 1.9 ms |
| Job leasing, 8 concurrent workers | 1,394 leases/s, no duplicates | |

## Concurrency check found and fixed a real bug (23 Dec)

Two copies of the same bill submitted a second apart, processed in parallel, were not flagged: the original was indexed under the time it finished, not the time it arrived, so the copy could not see it. Fixed in two ways, with tests: the registry now stores arrival time, and a claim waits while an earlier claim on the same policy is still in flight. Verified live: the planted duplicate is flagged when both are uploaded together.

## Load through HTTP (Docker Compose, PostgreSQL, MinIO, a real Kafka broker)

`python scripts/load_http.py --url http://localhost:8000 --pack <claims pack> --claims 60`, with one worker container (2 threads) on a 6-core laptop that was also running another copy of the app. Nothing was cached, and five simulated officers kept refreshing three screens.

| | Result |
|---|---|
| Claims finished an hour, one worker | 395 (needed: about 230 an hour for 40,000 a month over 22 days of 8 hours) |
| Upload | p50 0.13 s, p95 0.31 s |
| Queue / control tower / turnaround screens | p50 0.04 / 0.05 / 0.02 s, p95 0.66 / 0.46 / 0.16 s |
| Errors in 1,365 screen requests | 0 |
| Events in Kafka against the audit log | 201 of 201, chain intact |

The run lasted 5 minutes and finished 33 of 60 claims; the rate is worked out from that. The language model was off, and the practice core answered at once.

It found two problems, both fixed: Tesseract's own threads slowed parallel reading (215 claims an hour before), and two people opening the statistics at the same moment could get an error.

## Azure on the gold set

Put `AZURE_DI_ENDPOINT` and `AZURE_DI_KEY` in `.env`, then:

```bash
docker compose run --rm --no-deps -e OCR_ENGINE=azure -e DATABASE_URL= -e BLOB_BACKEND=local -e SOAP_URL= -e LLM_PROVIDER=none -v <claims pack>:/pack:ro -v "$PWD/evals:/out" api \
  python evals/run_evals.py --pack /pack --fresh --out /out/azure
```

## What is not measured

- **Azure OCR on the full gold set** (above). A run with Tesseract standing in for Azure scored 19/20 decisions.
- **The insurer's real core.** The sandbox core is used for lookups, decisions and read-back.
- **Load with the language model on**, and load on Vercel. The free Groq limit is lower than this rate; a claim whose review is skipped goes to a person.
- **Handwritten Hindi** is not supported; printed Hindi was checked on synthetic pages only.
