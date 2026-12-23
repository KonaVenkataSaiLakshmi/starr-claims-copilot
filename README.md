# Starr Health Claims Copilot

Claim intake, adjudication, fraud signals and an officer workbench for a health insurer. A FastAPI service with a **deterministic rules engine**: code calculates every amount and decision. On every claim an **LLM reads the policy clauses**, says which ones apply with a word-for-word quote, and flags any disagreement to the officer. Built for the brief's load of 40,000 claims a month, 10 to 40 scanned pages each, a legacy SOAP core, and data that must stay in India.

| | |
|---|---|
| **Accuracy** (20 labelled claims) | 20/20 fully correct: field F1 1.00, payable exact, decisions 20/20, fraud precision and recall 1.00 |
| **Robustness** (23 degraded or tampered variants) | 23/23: blur, rotation, JPEG, noise, planted duplicates, tampered totals, name, age and date faults |
| **Speed / cost** | mean 4.0 s, p95 5.7 s per claim on a 2-core machine; about ₹0.012 compute per claim |
| **Scale** | 200,000-claim benchmark: queue page 1 ms, duplicate lookup under 1 ms, 1,394 job leases a second ([details](#tests-and-results)) |
| **Tests** | about 180 automated tests, run on SQLite and PostgreSQL in the pipeline |
| **Runs on** | Docker Compose, a single container, or Vercel |

**Contents:** [Tech stack](#tech-stack) · [Install, build, run](#install-build-run) · [Configuration and secrets](#configuration-and-secrets) · [API and test hook](#api-and-test-hook) · [How it works](#how-it-works) · [Tests and results](#tests-and-results) · [Screenshots](#screenshots) · [Approaches tried](#approaches-tried-and-their-limits) · [Latency and scale](#how-latency-and-scale-were-optimised) · [Known limits](#known-limits) · [Docs](#documentation)

## Tech stack

```mermaid
flowchart LR
    subgraph CLIENT["Clients"]
        WB["Officer workbench<br/>plain JS, SVG charts"]
        CH["Claimant chat"]
        HK["Test hook"]
    end
    subgraph SVC["Service: Python 3.12, FastAPI, Pydantic"]
        API["REST API"]
        WF["LangGraph workflow<br/>deterministic edges"]
        RU["Decimal rules engine<br/>versioned YAML"]
        AS["Assistant<br/>skills + retrieval"]
    end
    subgraph READ["Reading documents"]
        TE["Tesseract eng+hin<br/>self-hosted"]
        AZ["Azure Document Intelligence<br/>Vercel"]
        PDF["poppler or pypdfium2"]
    end
    subgraph DATA["Data"]
        PG[("PostgreSQL 16<br/>SQLite for a pilot")]
        OBJ[("S3 / MinIO /<br/>database blobs")]
        KF["Kafka, optional"]
    end
    SOAP["SOAP adapter"] --> CORE[("Legacy core")]
    CLIENT --> API
    API --> WF
    WF --> READ
    WF --> RU
    WF --> SOAP
    API --> AS
    SVC --> DATA
```

| Layer | Choice | Why |
|---|---|---|
| Language, API | Python 3.12+, FastAPI, Pydantic | typed contracts, async upload, small surface |
| Workflow | LangGraph with deterministic edges | same input, same path; no model hop on the money path |
| Money | `decimal`, rules from the policy PDFs plus `rules/*.yaml` | exact, auditable, versioned for mid-week changes |
| OCR | Tesseract (self-hosted) or Azure Document Intelligence (Vercel) | local data residency, or no system binaries |
| Matching | RapidFuzz | label, name and drug-name tolerance to OCR noise |
| Database | PostgreSQL (SQLite for a pilot) | leased queue, indexes, hash-chained audit, rollups |
| Files | S3-compatible store, local disk, or the database | content-addressed, TTL for derived data |
| UI | plain JS, SVG | no build step, nothing to break |
| Packaging | Docker Compose, Vercel function | self-host or serverless |

## Install, build, run

**Prerequisites:** Python 3.12+, `git`. For local OCR also `tesseract` and `poppler` (macOS: `brew install tesseract tesseract-lang poppler`; Debian: `apt install tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin poppler-utils`). Docker is only needed for the Compose stack.

### 1. Install
```bash
unzip starr-claims-copilot.zip && cd starr-claims-copilot
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt        # runtime + test tools (requirements.txt alone is the lean runtime set)
```

### 2. Configure secrets
```bash
cp .env.example .env                       # .env is git-ignored; the repo holds no credentials
# edit .env: SOAP_URL, SOAP_USER, SOAP_PASSWORD (from the brief); LLM_PROVIDER / LLM_MODEL / LLM_API_KEY (clause review)
```
No policy core yet? For a local demo only, set `CORE_FALLBACK=assume_eligible`. Never in production: it skips the waiting-period check.

### 3. Run
| Mode | Command | Open |
|---|---|---|
| Local, one process | `python -m app` | http://localhost:8000 |
| Local, API and worker apart | `RUN_WORKER=false python -m app` and `python -m app.worker` | |
| Docker Compose (Postgres, MinIO, API, 3 workers, SOAP mock) | `docker compose up --build --scale worker=3` | http://localhost:8000 |
| Single container (SQLite, local disk) | `docker compose -f docker-compose.lite.yml up` | |
| Vercel | see [docs/VERCEL.md](docs/VERCEL.md) | |

Compose needs `POSTGRES_USER`, `POSTGRES_PASSWORD`, `MINIO_ROOT_USER` and `MINIO_ROOT_PASSWORD` in `.env`; it refuses to start without them.

### 4. Verify
```bash
curl localhost:8000/health                                   # core "configured"? secrets_set, setup_warnings empty?
python scripts/probe_core.py --raw                           # checks the real policy core with your SOAP_* secrets
python scripts/seed_demo.py --pack <claims pack>             # one claim per lane, incl. planted frauds
pytest -q                                                    # 116 tests (PostgreSQL variants with TEST_PG_URL=...)
python evals/run_evals.py --pack <claims pack>               # gold set
```
Then open the workbench, pick who you are in the **Officer** list (decisions are recorded against it), open **Queue** and click a claim. Full walkthrough with troubleshooting: [docs/WALKTHROUGH.md](docs/WALKTHROUGH.md).

## Configuration and secrets

Everything secret comes from the environment: `.env` locally (git-ignored) or the host's secret store. `tests/test_no_secrets.py` fails the build if a known credential or key-shaped string is committed. `/health` reports `secrets_set` as true or false per secret, never a value. Full list and where each goes: [docs/SECRETS.md](docs/SECRETS.md).

| Variable | Purpose |
|---|---|
| `SOAP_URL`, `SOAP_USER`, `SOAP_PASSWORD` | policy core. Without them every claim is held as `query` |
| `DATABASE_URL` (or `POSTGRES_URL`) | PostgreSQL; empty means SQLite in `DATA_DIR` |
| `BLOB_BACKEND` | `local`, `s3` (+ `S3_*`) or `db` (default on Vercel) |
| `OCR_ENGINE`, `AZURE_DI_ENDPOINT`, `AZURE_DI_KEY` | `tesseract` or `azure` (required on Vercel) |
| `LLM_PROVIDER`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL` | **required** for clause review, reasons and chat: `groq`, `anthropic` or `openai` (any OpenAI-compatible URL); use an in-region endpoint for real claims. `none` is for tests: `/health` then warns and each claim says its clauses were not reviewed |
| `ENABLE_EVAL_API` | turns on the automated test hook |
| `PUBLIC_BASE_URL` | the address others use, e.g. `https://claims.example.in`; on Vercel it defaults to the production domain |
| `RUN_WORKER`, `WORKER_THREADS`, `DRIVE_ON_POLL` | where queued work runs |
| `CHAT_HISTORY_DAYS` | how long old chats can be reopened (default 30; 0 = no limit) |
| `OFFICER_TOKEN` | bearer token for officer and decision endpoints |
| `CORE_FALLBACK` | `query` (safe default) or `assume_eligible` (demo only) |

## API and test hook

Live: **https://starr-claims-copilot-gray.vercel.app** (sample claims only). `/` officer workbench · `/chat` claimant chat · `/health` status · `/docs` every API operation. To use your own domain see [docs/VERCEL.md](docs/VERCEL.md#public-address).

`POST /api/eval/claims` (needs `ENABLE_EVAL_API=true`):
```bash
curl -X POST $HOST/api/eval/claims -H 'Content-Type: application/json' \
  -d '{"claim_id":"C1","policy_number":"STH2400222","files":["https://.../bill.pdf"],"network":true}'
# {"status_url":"https://HOST/api/eval/claims/C1/status"}
curl $HOST/api/eval/claims/C1/status
# {"status":"queued|processing|ready|failed",
#  "result":{"decision":"approve|partial|reject|query","payable_amount":35700,
#            "fields":{"patient_name","admission_date","discharge_date","diagnosis","total_billed"},
#            "fraud_flags":["duplicate_bill|impossible_dates|total_mismatch|name_age_mismatch"]}}
```
Downloads are http(s) only, size-limited, retried, and blocked from private addresses.

<details><summary><b>Other endpoints</b></summary>

| Endpoint | Purpose |
|---|---|
| `POST /api/claims` | multipart upload; policy number required, claim id optional |
| `GET /api/claims?view=work\|decided\|all&limit&offset` | paged queue (index-backed, total in `X-Total-Count`) |
| `GET /api/claims/{id}` | claim with evidence, ledger, audit |
| `GET /api/claims/{id}/pages/{n}/image` | source page for highlights |
| `POST /api/claims/{id}/decision` | approve or override (officer name and written reason, logged, pushed to core) |
| `POST /api/claims/{id}/hold` | legal hold: exempts the originals from the retention purge |
| `POST /api/claims/{id}/retry`, `/push`, `POST /api/core/reconcile` | retry a failed claim; push to core; settle uncertain pushes |
| `POST /api/assistant` | officer assistant (patient name, claim id or policy number) |
| `POST /api/intake/...` | claimant chat |
| `GET /api/metrics`, `/api/analytics`, `/api/live`, `/api/evals`, `/api/audit/verify`, `/health` | turnaround, statistics, control tower, eval reports, audit integrity, status |

</details>

## How it works

```mermaid
flowchart LR
    A["Upload or hook"] --> B["Queue<br/>leased in the database"] --> C["Render + OCR<br/>cached by content hash"] --> D["Classify + extract<br/>fields with page and box"] --> E["Member lookup<br/>SOAP or ID card"] --> F["Fraud checks<br/>each re-read first"] --> G["Rules engine<br/>Decimal, clause citations"] --> H{"Triage"}
    H --> I["Officer workbench<br/>approve or override + reason"] --> J["SOAP push<br/>idempotent, outbox"]
```

- **Ingest:** 200 dpi render, OCR lines with bounding boxes, page classifier, regex and fuzzy parsers, cross-document name voting. The printed bill total is a checksum: a repair needs a one-digit hypothesis *and* an independent re-read.
- **Adjudicate:** non-payables, room-rent cap, proportionate deduction, per-line rounding, sub-limits, co-pay, sum-insured ceiling, waiting periods, exclusions. Every line carries its clause.
- **Fraud:** duplicate bills across claims, impossible dates, total mismatch, name or age mismatch. A claim waits for earlier claims on the same policy, so a resubmitted bill is always seen.
- **Decide:** any flag or missing fact gives `query`; a `query` is confirmed only with a written note. The **officer agent** decides clean `approve` and `reject` claims itself when the rules engine, the clause review and the core all agree (`rules.why_a_person`); partial and query go to a person, who can override anything. Lanes: `fast_track`, `standard`, `investigate`, `reject_review`.
- **Trust:** hash-chained audit log, overrides need a reason, every field links to its source region, the policy-calculation tab shows where each rupee was deducted and under which clause.
- **Assistants:** a patient name, claim id or policy number (typos tolerated) opens that claim's evidence; the claimant chat shows status only after a matching name and policy number.

Design in depth, with the sequence, data-model and decision diagrams: [ARCHITECTURE.md](ARCHITECTURE.md).

## Tests and results

```bash
pytest -q                                                    # all tests; add TEST_PG_URL=postgresql://... for the PostgreSQL variants
python evals/run_evals.py --pack <pack>                      # gold set
python evals/stress.py --pack <pack>                         # degraded and tampered variants
DATABASE_URL=postgresql://... python scripts/bench_db.py --claims 200000 --audit 400000
```

<details><summary><b>Gold set: 20 of 20 claims fully correct</b></summary>

Local Tesseract, 2-core machine.

| Metric | Result |
|---|---|
| Fully correct claims | **20 / 20** |
| Decision accuracy | 1.00 (6 approve, 12 partial, 2 query) |
| Field accuracy (name, dates, diagnosis, total) | 1.00 each |
| Payable amount | exact on all 20 (max error ₹0) |
| Fraud flags | precision 1.00, recall 1.00 (2 true positives, 0 false) |
| Time per claim | mean 4.0 s, p95 5.7 s (OCR 2.6 s mean) |
| Compute cost per claim | ₹0.012 mean, ₹0.021 max |

The bill reader was tuned on these same claims, so this is a regression guard, not a forecast for unseen hospitals.

</details>

<details><summary><b>Stress set: 23 of 23 passed</b></summary>

Variants of pack claims, each scored against the original answer.

| Variation | Passed |
|---|---|
| blur, rotation, heavy JPEG compression, noise | 3/3 each |
| duplicate bill | 2/2 |
| tampered total (total ≠ lines) | 3/3 |
| patient-name mismatch, age mismatch | 2/2 each |
| impossible dates | 2/2 |

By flag: duplicate_bill 2 caught, total_mismatch 3, name_age_mismatch 4, impossible_dates 2; missed 0, false alarms 0. The variants were written alongside the code, so they probe known failure modes rather than prove accuracy on unseen scans.

</details>

<details><summary><b>Automated tests: 116 (99 on SQLite, 17 PostgreSQL-only)</b></summary>

| File | Tests | What it proves |
|---|---|---|
| `test_rules.py` | 10 | room-rent deduction, co-pay, sub-limits, waiting periods, non-payables, rounding |
| `test_api.py` | 9 | the exact test-hook contract; planted duplicate, date and total frauds end to end |
| `test_gold.py` | 1 | the real pipeline stays 20/20 |
| `test_scale.py` | 24 | each job leased once under concurrency, backoff, audit chain, duplicate lookups, arrival-order registry, retention |
| `test_intake.py` | 12 | claimant chat, optional claim id, attachments, repeated name |
| `test_assistant_and_report.py` | 19 | assistant, name, policy and typo retrieval, prescriptions knowledge base, page search, citations |
| `test_soap.py` | 11 | sessions, retries, idempotent submit, reconcile, documented contract |
| `test_serverless.py` | 8 | database object store, Azure parsing and retries, polling-driven processing, PDF render without poppler |
| `test_events.py`, `test_change_request.py`, `test_requirements.py`, `test_schemas.py`, `test_hindi_and_live.py`, `test_production_stack.py` | 22 | event relay, new claim type and co-pay, brief traceability, schemas, printed Hindi, S3 and Kafka contracts |
| `test_no_secrets.py` | 1 | fails if a credential or key-shaped string is committed |

</details>

<details><summary><b>Database at scale: PostgreSQL 16, 200,000 claims, 400,000 audit events</b></summary>

Measured on a 2-vCPU sandbox with local Postgres (no network latency, no replication).

| Operation | p50 | p95 |
|---|---|---|
| Queue page (100 rows) | 1.0 ms | 5.6 ms |
| Claim detail by id | 0.3 ms | 0.7 ms |
| Duplicate lookups: bill number / page hash / dates and total | 0.3 / 0.7 / 0.3 ms | 3.5 / 1.8 / 0.7 ms |
| Analytics, 30-day window | 32.5 ms | 290.7 ms |
| Audit append (hash chain) | 0.9 ms | 1.9 ms |
| Leasing, 8 concurrent workers | 1,394 leases a second, no duplicates | |

An earlier run at 1,000,000 claims (25 times the brief's monthly volume) is in [docs/SCALE.md](docs/SCALE.md).

</details>

<details><summary><b>Concurrency bug found and fixed</b></summary>

Two copies of one bill uploaded together were processed in parallel and neither was flagged: the original was indexed under the time it finished, not the time it arrived. Fixed two ways, each with a test: the registry stores arrival time, and a claim waits while an earlier claim on the same policy is still in flight. Verified live: the planted duplicate is flagged when both are uploaded together.

</details>

<details><summary><b>Vercel simulation: 19 of 20 decisions</b></summary>

A simulated Vercel run (pages rendered by `pypdfium2`, no OpenCV, OCR through the Azure code path with local Tesseract standing in for Azure) scored 19 of 20 decisions: one claim came out `query` instead of `partial`, and four had total-billed readings off by under ₹1. That proxy is pessimistic because Tesseract reads `pypdfium2` pages worse than `pdftoppm` pages. Real Azure accuracy is **not measured**; run `OCR_ENGINE=azure python evals/run_evals.py --pack <pack>` with your Azure resource.

</details>

More detail and what is not measured: [docs/TESTING.md](docs/TESTING.md).

## Screenshots

Recorded from the running app in a headless browser with claims from the pack (CLM004, CLM010, CLM018 and a burst of seven more). The GIFs show the real upload dialog, the queue status moving from `ocr` to `ready`, and the control tower counters while claims flow through.

<details open><summary><b>Animation: upload a claim in the browser and watch it process</b></summary>

![Upload a claim: dialog, OCR progress, ready in the queue](docs/images/anim-01-upload-claim.gif)

New claim → policy number and files → Upload → the queue row shows the stage and progress bar → `ready` with lane, outcome, payable and machine time (about 5 s each here).

</details>

<details open><summary><b>Animation: live dashboard while a burst of 7 claims is processed</b></summary>

![Control tower counters moving: received, read, rules, fraud, officer](docs/images/anim-02-live-dashboard.gif)

In the machine, waiting for an officer, claim flow by stage, claims per minute, officer SLA ring, attention by lane and the fraud-signal panel update from `/api/live` every second or two with no reload.

</details>

<details open><summary><b>Agents at work</b>: one claim's journey as messages with receipts</summary>

![Agents at work: robots, messages, receipts and the verdict](docs/images/24-agents-at-work.png)

Each robot is a real pipeline step and each message comes from the claim's stored record. Click a robot for its messages, a receipt for the page or clause behind it, or Replay to watch it again.

| Mark | Decision |
|---|---|
| green tick | Approve |
| red cross | Reject |
| yellow question mark | Partial, or Investigate: the view lists what it needs to know |

</details>

<details open><summary><b>Animation: one claim in detail (policy calculation, entity extraction, confidence, receipts, audit, metadata, report)</b></summary>

![Claim detail tour: calculation, fields, confidence, receipts, audit, metadata, report](docs/images/anim-05-claim-detail-tour.gif)

CLM010 (Anita Das). Policy calculation by clause, then a click on a line highlights its source on the bill. Fields lists each extracted entity (patient, dates, diagnosis, procedure, total billed, policy number) with its source page. Confidence shows how clearly each value was read, Receipts the stored originals, Audit the hash-chained trail, Metadata every record as a JSON tree, Report the printable evidence pack.

| Entity extraction | Reading confidence | Receipts |
|---|---|---|
| ![Fields](docs/images/20-claim-entity-extraction.png) | ![Confidence](docs/images/21-claim-reading-confidence.png) | ![Receipts](docs/images/22-claim-receipts.png) |

</details>

<details open><summary><b>Animation: claimant chatbot, from first message to submitted claim</b></summary>

![Claimant chat: policy and name, attach four files, what was found, submit, status](docs/images/anim-03-claimant-chat.gif)

The claimant types a policy number and name (noted as "declared, not yet checked"), attaches four files (each is classified: discharge summary, bill, prescription, ID card), says `submit`, and gets back what was read from the documents. The checklist on the right fills as items arrive. A later status question is answered from the filed claim; claimants never see fraud flags or the recommendation.

![Claimant chat after submission](docs/images/23-claimant-chat-status.png)

</details>

<details open><summary><b>Animation: officer assistant, grounded on one claim at a time</b></summary>

![Officer assistant: name lookup, follow-ups, calculation, receipts, typo tolerance](docs/images/anim-04-officer-assistant.gif)

"show anita das reports" resolves to CLM010 and the focus chip shows it. Follow-ups ("and her fraud flags?", "explain the policy calculation", "show receipts") stay on that claim. A typo ("lalita bhat") returns the closest match. An unknown name is reported as unknown, and an ambiguous first name asks which one.

</details>

<details><summary><b>Approve vs partial: what the officer sees for each outcome</b></summary>

**Approve (fast track): CLM004, ₹35,700 of ₹35,950.** Only a small non-payable deduction, so the payable ratio is at least 95%.
![Approve claim: policy calculation](docs/images/17-claim-approve-calculation.png)

**Partial (standard): CLM010, ₹44,145 of ₹68,100.** Room rent capped at ₹6,000 a day (clause 4.1) and nursing and doctor charges reduced in proportion (clause 4.2), plus non-payables (clause 5.1).
![Partial claim: room-rent cap and proportionate deduction](docs/images/18-claim-partial-room-rent.png)

**Partial (standard): CLM018, cataract sub-limit (clause 4.3).**
![Partial claim: sub-limit](docs/images/19-claim-partial-sublimit.png)

These pictures predate the decision labels: the screens now show Approve, Partial, Reject or Investigate with an icon.

</details>

<details><summary><b>Live dashboard, single frame</b></summary>

![Live dashboard while claims are processing](docs/images/16-live-dashboard-processing.png)

</details>

<details><summary><b>Officer workbench</b>: control tower, queue, analytics, evaluation, turnaround</summary>

| | |
|---|---|
| ![Control tower](docs/images/01-control-tower.png) | ![Queue](docs/images/02-queue.png) |
| ![Analytics](docs/images/03-analytics.png) | ![Evaluation](docs/images/04-evaluation.png) |
| ![Turnaround](docs/images/05-turnaround.png) | ![New claim](docs/images/06-new-claim-dialog.png) |

</details>

<details><summary><b>One claim</b>: outcome, policy calculation, fields, audit, metadata, copilot</summary>

![Outcome and policy calculation](docs/images/07-claim-outcome-and-calculation.png)
![Fields linked to source pages](docs/images/08-claim-fields.png)
![Audit trail](docs/images/09-claim-audit.png)
![Metadata (JSON tree)](docs/images/10-claim-metadata.png)
![Claim copilot](docs/images/11-claim-copilot.png)

</details>

<details><summary><b>Fraud signals</b>: duplicate bill, total mismatch</summary>

![Duplicate bill](docs/images/12-duplicate-bill-signal.png)
![Total mismatch](docs/images/13-total-mismatch-signal.png)

</details>

<details><summary><b>Assistants</b>: officer assistant and claimant chat</summary>

![Officer assistant](docs/images/14-officer-assistant.png)
![Claimant chat](docs/images/15-claimant-chat.png)

</details>

## Approaches tried and their limits

| Area | Chosen | Alternatives considered | Limit of the choice |
|---|---|---|---|
| Who decides | rules engine decides, LLM explains | LLM supervisor choosing the path and amount | a new kind of rule is a rules-file change, not a prompt |
| OCR | Tesseract self-hosted; Azure on Vercel | Claude vision (not built); Azure everywhere | Tesseract is less accurate, hence checksum and re-read; Azure needs an account and has quotas; Azure accuracy unmeasured |
| Storage | typed columns plus JSON evidence | all-JSON per claim; fully normalised tables | more columns to maintain; JSON cannot be queried, ranked or counted |
| Queue | database lease with `SKIP LOCKED` | Kafka or RabbitMQ as the queue | one primary bounds write throughput (thousands of updates a second); polling adds up to 0.4 s |
| Orchestration | deterministic graph edges | LLM-routed supervisor | cannot reroute on novel inputs; those go to an officer |
| Page images | JPEG q80, regenerated on demand | keep PNG | 3.4x smaller; an old claim's page costs under a second to re-render |
| Dashboards | daily rollups plus live today | aggregate the claims table live | override rate misses decisions recorded more than 7 days after receipt |
| Officer queue index | partial index on undecided claims | full index on status | cannot answer ad-hoc history queries (those use other indexes) |
| Duplicate detection | three indexed lookups, ordered by arrival | scan all bills; compare by indexing time | same-policy claims run in order, so a burst on one policy is serial |
| Intake chatbot | state machine with templates | generative chat | rigid wording; unusual messages get a list of what is still needed |
| Assistant memory | scoped to named entities, bounded turns | summarise the whole history | follow-ups about an unnamed claim need a prior focus |
| Serverless work | status polls run the queue | background threads | nothing runs if nobody polls; add a cron for unattended processing |
| Files on Vercel | database blobs | S3 bucket | database grows with scans; large files are sent in pieces because of the 4.5 MB request cap |

<details><summary><b>Why each choice, and what it costs</b></summary>

- **OCR repair.** A repair with no independent check could hide a tampered total as an OCR slip. The rule: one single-digit hypothesis must explain the difference *and* an independent re-read must give the repaired value. Cost: some honest misreads stay as `query`.
- **Storage.** The officer queue, duplicate lookups and dashboards need indexed, typed columns; JSON cannot be queried, ranked or counted. JSON stays for evidence and trace, and a decision or audit event is never kept only in JSON.
- **Queue.** The officer needs "open work by lane, oldest first", duplicate-bill lookups and transactional state changes. A log cannot answer those, so the database is the source of truth and Kafka is only an optional downstream sink.
- **Orchestration.** An LLM supervisor adds latency, cost and non-determinism to a path whose next step is always known from state.
- **Dashboards (measured at 1M claims).** Live 30-day aggregate 1.4 s; with rollups 0.11 s.
- **Queue index (measured at 1M claims).** 540 ms with a full index; 0.6 ms with a partial index over undecided claims.
- **Duplicates under concurrency (found in testing).** Two copies submitted together could pass unseen. The registry now orders by arrival, and later same-policy claims wait.
- **Serverless.** A function may stop once it has answered, so background threads are not safe there. The poll that asks for status runs the work, with a 330 s lease so a killed request is retried.

Full list with costs: [docs/DECISIONS.md](docs/DECISIONS.md).

</details>

## How latency and scale were optimised

<details open><summary><b>Per-claim latency</b></summary>

| Technique | Effect |
|---|---|
| OCR cache keyed by content hash and engine | a repeated page costs nothing; evals and retries are cheap |
| Remote OCR pages read in parallel, order kept | a 40-page claim is I/O bound, not serial |
| Re-reads only on disagreement (two sizes at most with Azure) | the common claim pays one read per page |
| No model call on the money path | no network hop, deterministic |
| Core session reuse, single-flight login, one `GetPolicy` per claim, decision push through an async outbox | the core's 2 to 6 s per call is paid once per claim |
| JPEG pages, cached thumbnails | faster page loads, less storage |

</details>

<details open><summary><b>Throughput and scalability</b></summary>

| Technique | Effect |
|---|---|
| Stateless workers leasing with `SKIP LOCKED` | scale by queue depth; no coordination |
| Partial index for the officer queue | 540 ms → 0.6 ms at 1M claims |
| Light list columns, no JSON on list views | constant row size |
| Three indexed duplicate lookups | under 1 ms, no scan |
| Daily rollups plus a live "today" | 30-day dashboard 1.4 s → 0.11 s |
| 1-second cache of the control tower | many open screens, one query set |
| TTL on derived data, regenerated on demand | storage follows live claims |
| Pooled connections, prepared statements off for poolers | works behind Neon or Supabase |

**What limits you, in order:** OCR CPU or Azure quota; PostgreSQL writes (audit hash chain about 2,000 events a second); object-store bandwidth; beyond about 100M audit rows, partition by sequence. Capacity model: [docs/SCALE.md](docs/SCALE.md).

</details>

## Chat history

Both chats list earlier conversations by date, with search, reopen and delete. A chat is kept `CHAT_HISTORY_DAYS` after its last message; one that became a claim stays on the server as part of the claim's record. There are no accounts, so the list is stored only in the browser that had the chats and does not follow you to another device.

## Known limits

- **SOAP core.** Lookups and decisions both work against the sandbox core: decisions are sent, confirmed with a reference and read back on the live site. The sandbox reports status, reference and amount but not the decision word, so that word cannot be checked there. The insurer's real core is still to be tried (rollout, week 0).
- **Waiting periods** need the policy start date from the core. The sandbox core supplies it. If a core does not, the claim is queried, never approved, and `/health` and the workbench say so. The practice core in Docker Compose has no start dates, so its claims are queried.
- **Azure OCR accuracy on the full gold set is not measured.** Gold numbers are with Tesseract. The two labelled claims that may be public (CLM004, CLM008) are exactly right on the live site with Azure. To measure all 20, see [docs/TESTING.md](docs/TESTING.md#azure-on-the-gold-set).
- **Handwritten Hindi** is not supported, and Azure's reader does not offer it either (its handwriting list has no Hindi). Such pages always go to an officer. Printed Hindi works with both readers: Tesseract makes a second pass, Azure reads it in the first.
- **Vercel:** large files go up in pieces (25 MB each at most). Word, Excel and text files are converted without LibreOffice, as plain text, tables and pictures; `.doc`, `.xls`, `.odt`, `.rtf` and files in Hindi need the Docker install, or a PDF. A new claim starts by itself; if a run is cut off, the next visit or the daily check picks it up.
- **The 95% approval limit** is our reading of the labelled claims, not a written rule: the lowest approved claim pays 98.5% of the bill, the highest partial 90.9%. Starr should confirm it; it is one line in the rules file.

## Documentation

| | |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | components, lifecycle, decision logic, data model, queue, SOAP, scale, failure handling |
| [docs/WALKTHROUGH.md](docs/WALKTHROUGH.md) | step-by-step setup, usage, troubleshooting |
| [docs/TESTING.md](docs/TESTING.md) | test inventory, evaluation and stress metrics, what is not measured |
| [docs/VERCEL.md](docs/VERCEL.md) | serverless deployment with Azure OCR and Postgres |
| [docs/SECRETS.md](docs/SECRETS.md) | every secret and where it goes |
| [docs/SCALE.md](docs/SCALE.md), [docs/OPERATIONS.md](docs/OPERATIONS.md) | capacity model, running it in production |
| [docs/DECISIONS.md](docs/DECISIONS.md), [docs/CHANGE_REQUESTS.md](docs/CHANGE_REQUESTS.md), [docs/ROLLOUT.md](docs/ROLLOUT.md) | design choices, mid-week rule changes, five-day pilot plan |
| [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) | the brief, line by line, with evidence and caveats |
| [CHANGELOG.md](CHANGELOG.md) | what changed and when |
