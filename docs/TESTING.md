# Tests, evaluations and stress metrics

Everything below was produced by this repository's own scripts. The commands are given so you can reproduce each number.

## Run it

```bash
pip install -r requirements-dev.txt
pytest -q                                               # unit + integration (SQLite)
TEST_PG_URL=postgresql://user@localhost/starr pytest -q # the same, plus the PostgreSQL variants
python evals/run_evals.py --pack <claims pack>          # gold set (20 labelled claims) -> evals/reports/latest.json
python evals/stress.py --pack <claims pack>             # degraded / tampered variants  -> evals/reports/stress.json
python evals/reject.py --pack <claims pack>             # rejections and the limits around them -> evals/reports/reject.json
python evals/change_request.py                         # policy year 2027, before and after, and bills that must add up -> evals/reports/change_request.json
python scripts/bench_db.py --claims 200000 --audit 400000   # DB scale (needs DATABASE_URL, PostgreSQL)
```

## Automated tests (365)

| File | What it proves |
|---|---|
| `test_rules.py`, `test_model_controls.py` | room-rent deduction, co-pay, sub-limits, waiting periods, rounding; what the model may do and when a person is needed |
| `test_api.py` | the exact test-hook contract; planted duplicate, date and total frauds end to end |
| `test_gold.py` | the pipeline stays 20/20 on the labelled claims |
| `test_llm.py`, `test_agents_and_grounding.py` | invented numbers, names, quotes and pages are dropped; "I don't know" instead of a guess; provider errors |
| `test_injection.py` | instructions in documents and chat are found, removed and never acted on; ordinary wording is left alone; both chats find claims by name, policy number and claim id |
| `test_assistant_and_report.py`, `test_intake.py` | officer chatbot, claimant chatbot, prescriptions, reports |
| `test_tickets.py` | the claimant sees only the status; tickets carry the claim id and the request; no ticket for someone else's claim |
| `test_scale.py` | each job leased once under concurrency, retries, audit chain, duplicate lookups, retention |
| `test_soap.py` | sessions, retries, sent once only, reconcile |
| `test_serverless.py`, `test_uploads_and_office.py` | Azure reading, database file store, claims that start by themselves, large and Office files |
| `test_events.py`, `test_change_request.py`, `test_requirements.py`, `test_schemas.py`, `test_hindi_and_live.py`, `test_production_stack.py` | event relay, rehearsal of a new claim type and co-pay, every line of the brief, printed Hindi, S3 and Kafka |
| `test_no_secrets.py` | fails if a credential is committed |

The pipeline runs all of them twice on the six public samples, once on Linux and once inside the Docker image. Every page is really read by Tesseract, and a skipped test fails the pipeline (`NO_SKIPS=1`). The 20 labelled claims cannot be published, so `test_gold.py` on the full set is run locally.

## Gold set (20 labelled claims, local Tesseract, warm OCR cache)

| Metric | Result |
|---|---|
| Fully correct claims | **20 / 20** |
| Decision accuracy | 1.00 (6 approve, 12 partial, 2 query) |
| Field accuracy (name, dates, diagnosis, total) | 1.00 each |
| Payable amount | exact on 20 / 20 (max error ₹0) |
| Fraud flags | precision 1.00, recall 1.00 (2 true positives, 0 false) |
| Time per claim | mean 8.2 s, p95 10.2 s (laptop, two evaluations at once; an earlier run on a quiet machine: 4.0 s) |
| Compute cost per claim | ₹0.025 mean, ₹0.039 max |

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

## Rejection set (14 cases)

**14 / 14 passed.** The 20 labelled claims contain no rejection, so the reject row of their confusion matrix is empty. `evals/reject.py` runs real scanned claims with a chosen policy start date, or a rewritten diagnosis, and takes the expected answer from the policy wording.

| Case | Clause | Expected | Passed |
|---|---|---|---|
| illness on day 10 and day 29 of cover | 3.1 | reject | 4/4 |
| illness on day 40 | - | as labelled | 2/2 |
| accident on day 10 | exempt from 3.1 | as labelled | 2/2 |
| cataract after 12 and 23 months | 3.2 | reject | 2/2 |
| cataract after 25 months | - | as labelled | 2/2 |
| cosmetic treatment | 5.2 | reject | 2/2 |

The cases were written by the same author as the rules, so they show that the wording is applied as read, not that Starr reads it the same way.

## Injection scan on the claims pack

All 286 pages of the 60 claims were read with Tesseract and scanned: no page was flagged. The pack has no planted instructions, so this measures false alarms only; detection is measured by the 16 wordings in `test_injection.py`, a page read end to end by Tesseract, and the same page read by Azure on the live site (claim `NOTE-TEST`): found, and left for a person.

## What is not measured

- **Azure OCR on the full gold set** (above). A run with Tesseract standing in for Azure scored 19/20 decisions.
- **The insurer's real core.** The sandbox core is used for lookups, decisions and read-back.
- **Load with the language model on**, and load on Vercel. The free Groq limit is lower than this rate; a review that cannot run at once waits and is finished later.
- **Handwritten Hindi** is not supported; printed Hindi was checked on synthetic pages only.
