# Architecture

**Context.** 40,000 claims a month, 10 to 40 scanned pages each, 4-day turnaround today, a legacy SOAP core, data must stay in India, scope changes mid-week.

**Contents:** [1 Principles](#1-principles) · [2 System](#2-system-overview) · [3 Deployment modes](#3-deployment-modes) · [4 Claim lifecycle](#4-claim-lifecycle) · [5 Ingestion](#5-ingestion) · [6 Adjudication](#6-adjudication) · [7 Fraud](#7-fraud-signals) · [8 Orchestration](#8-orchestration) · [9 Data model](#9-data-model-and-storage) · [10 Queue and concurrency](#10-queue-and-concurrency) · [11 SOAP adapter](#11-soap-adapter) · [12 Interfaces](#12-interfaces) · [13 Latency and scale](#13-latency-and-scalability) · [14 Security](#14-security-and-residency) · [15 Failure handling](#15-failure-handling) · [16 Module map](#16-module-map)

## 1. Principles

1. **Money and decisions are deterministic.** A `Decimal` rules engine produces every amount and the decision. No model computes or chooses.
2. **Every value is traceable.** Fields carry (page, bounding box, text, OCR confidence). Ledger lines carry a reason and the policy clause that caused it.
3. **Doubt goes to a human.** Any fraud flag or missing fact gives `query`. An officer confirms it with a written note (it goes back with questions) or overrides it with a reason.
4. **The LLM reads clauses, code calculates.** On every claim one model call judges the policy clauses against the claim's facts, quotes them and words the reasons (`review_claim`). Quotes are verified verbatim, numbers and names against the source. A disagreement with the rules engine becomes a note for the officer and takes the claim off the fast track; it never changes an amount. If the model is down, the claim still completes and says its clauses were not reviewed.
5. **Boring infrastructure, explicit scale seams.** One database, one object store, stateless workers. Each seam (queue, blob store, OCR engine, event sink) is an interface with a second implementation.

## 2. System overview

```mermaid
flowchart LR
    subgraph IN["Entry points"]
        UP["Workbench upload"]
        HOOK["Test hook<br/>POST /api/eval/claims"]
        CHAT["Claimant chat"]
    end

    subgraph API["API (FastAPI)"]
        ING["Ingest<br/>validate, store, enqueue"]
        WB["Officer workbench<br/>approve / override + reason"]
        AS["Officer assistant<br/>retrieval + skills"]
    end

    subgraph STORE["Storage"]
        PG[("PostgreSQL or SQLite<br/>claims, queue, registry,<br/>audit chain, outbox")]
        OS[("Object store<br/>local, S3, or the database")]
    end

    subgraph WORK["Workers (stateless, any number)"]
        direction LR
        E["Render + OCR"] --> M["Member lookup<br/>SOAP or ID card"] --> F["Fraud checks"] --> A["Rules engine"] --> X["Clause review<br/>LLM, quotes checked"] --> T{"Triage"}
    end

    IN --> ING
    ING --> OS
    ING --> PG
    PG -->|"SKIP LOCKED lease"| WORK
    OS <--> WORK
    WORK -->|"result + evidence"| PG
    T --> L1["fast_track"] & L2["standard"] & L3["investigate"] & L4["reject_review"]
    PG --> WB
    PG --> AS
    WB --> SOAP["SOAP adapter<br/>outbox, idempotent"]
    SOAP --> CORE[("Legacy core")]
    CORE -. "GetClaimStatus reconcile" .-> SOAP
    PG -. "audit log as outbox" .-> EV["Event relay<br/>log or Kafka"]
```

**Technology**

```mermaid
flowchart TB
    subgraph APP["Application"]
        PY["Python 3.12+"] --- FA["FastAPI + Pydantic"] --- LG["LangGraph workflow"] --- RF["RapidFuzz"] --- DEC["decimal rules engine"]
    end
    subgraph VIS["Reading documents"]
        TS["Tesseract eng+hin<br/>self-hosted"] --- AZ["Azure Document Intelligence<br/>Vercel"] --- PD["pypdfium2 / poppler"] --- PI["Pillow, OpenCV re-reads"]
    end
    subgraph DATA["Data"]
        PGS["PostgreSQL 16<br/>SQLite for a pilot"] --- S3["S3 / MinIO / database blobs"] --- KF["Kafka<br/>optional sink"]
    end
    subgraph UI["Interface"]
        JS["Plain JS workbench<br/>SVG charts"] --- CH["Claimant chat"]
    end
    subgraph RUN["Run"]
        DK["Docker Compose"] --- VC["Vercel<br/>region sin1"]
    end
```

## 3. Deployment modes

The same code runs in three shapes. Differences are configuration, not forks.

```mermaid
flowchart LR
    subgraph A["Self-hosted: Docker Compose"]
        A1["API replicas"] --- A2["Worker replicas<br/>python -m app.worker"]
        A2 --> A3[("PostgreSQL")]
        A2 --> A4[("MinIO / S3")]
        A2 --> A5["Tesseract + poppler"]
    end
    subgraph B["Pilot: one container"]
        B1["API + embedded worker threads"] --> B2[("SQLite + local disk")]
    end
    subgraph C["Vercel: serverless"]
        C1["api/index.py<br/>one function, 300 s"] --> C2[("Postgres, pooled<br/>files in the same database")]
        C1 --> C3["Azure Document Intelligence"]
        C1 -. "no worker: a status poll runs the queue" .-> C1
    end
```

| | Self-hosted | Pilot | Vercel |
|---|---|---|---|
| Database | PostgreSQL | SQLite | PostgreSQL (`DATABASE_URL` or `POSTGRES_URL`) |
| Files | S3 / MinIO | local disk | database table `blobs` (`BLOB_BACKEND=db`) |
| OCR | Tesseract | Tesseract | Azure (`OCR_ENGINE=azure`) |
| Work is done by | worker processes | embedded threads | the request that polls (`DRIVE_ON_POLL`) |
| PDF render | `pdftoppm` | `pdftoppm` | `pypdfium2` (no system binaries) |

Details and limits of the Vercel mode: [docs/VERCEL.md](docs/VERCEL.md).

## 4. Claim lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant S as Sender
    participant API as API
    participant DB as Database
    participant W as Worker
    participant C as SOAP core
    participant O as Officer

    S->>API: POST /api/eval/claims (claim_id, policy, file URLs)
    API->>API: download (http/https only, size limits, private IPs blocked)
    API->>DB: store originals by content hash, enqueue claim
    API-->>S: status_url
    W->>DB: lease oldest runnable job (SKIP LOCKED)
    Note over W,DB: a later claim on the same policy waits for earlier ones
    W->>W: render, OCR, classify, extract
    W->>C: Login (reused), GetPolicy
    C-->>W: plan, sum insured, first policy start
    W->>W: fraud checks, rules engine, triage
    W->>DB: result, evidence, audit event, lane
    S->>API: GET status_url
    API-->>S: ready, decision, payable, fields, fraud_flags
    O->>API: approve or override with reason
    API->>DB: audit event, outbox row
    API->>C: SubmitClaimDecision (RequestId)
    C-->>API: ReferenceNumber
    Note over API,C: a lost response is reconciled with GetClaimStatus before any resend
```

**Decision rule** (`rules.decide`, checked in this order): any fraud flag gives `query`; a missing required fact (and no reject reason) gives `query`; an exclusion or waiting-period reject reason gives `reject`; nothing payable gives `reject`; payable at least 95% of billed gives `approve`; anything else is `partial`. The 95% threshold lives in the rules file (`approve_if_payable_ratio_at_least`) and is inferred from the gold data. The officer-queue lane follows the decision: `approve` → `fast_track`, `partial` → `standard`, `query` → `investigate`, `reject` → `reject_review`. A fast-track claim with a Hindi page is moved to `standard` so a person always looks first.

**Who confirms** (`rules.why_a_person`): the officer agent confirms `approve` and `reject` without a person when the core supplied the policy, no signal is open, nothing is missing or found by the model, and the clause review ran and agrees (for a rejection it must also confirm the rejecting clause). Anything else, and every `partial` and `query`, waits for a person. The `auto_decide` setting in the rules file turns this off. Before real claims, the claims head and compliance must agree to automatic rejection.

```mermaid
flowchart TD
    S["Rules engine result"] --> F{"Fraud flag?"}
    F -->|yes| QU["query"]
    F -->|no| M{"Required fact missing,<br/>no reject reason?"}
    M -->|yes| QU
    M -->|no| X{"Exclusion or waiting period?"}
    X -->|yes| RJ["reject"]
    X -->|no| Z{"Anything payable?"}
    Z -->|no| RJ
    Z -->|yes| R{"payable / billed at least 0.95?"}
    R -->|yes| AP["approve"]
    R -->|no| PA["partial"]
    QU --> L3["lane investigate"]
    RJ --> L4["lane reject_review"]
    AP --> L1["lane fast_track"]
    PA --> L2["lane standard"]
```

The workflow answer (`decision`) is kept separate from the policy calculation (`outcome`: FULL, PARTIAL or REJECT with a HELD flag and reasons). The test hook contract only ever sees `decision`.

## 5. Ingestion

- **Render and OCR.** 200 dpi pages; OCR lines keep pixel bounding boxes for source highlights. Results are cached by content hash and engine, so a re-run costs nothing.
- **Classify and parse.** Page classifier (bill, discharge, prescription, ID, other), then regex and RapidFuzz label matching. Name voting across documents is weighted by type (bill, discharge, ID 1.0; lab 0.8; prescription 0.5) with an OCR-confusable map.
- **Printed total as checksum.** If lines do not sum to the printed total, the page is re-read. A repair is accepted only if one single-digit hypothesis explains the difference *and* an independent, targeted re-read of that amount gives the repaired value. With Tesseract the re-read is a cropped, upscaled, binarised line; with Azure it is the same crop sent as a tiny page (two sizes at most).
- **Sanity gates.** A sum insured outside ₹50,000 to ₹10 crore is treated as unread; an age that differs from the ID-card age by one dropped or extra digit is noise.
- **Prescriptions** are parsed into a knowledge base at ingestion (drug, strength, dose slots, duration) with the scanned line kept beside each value and unreadable values left blank. Per-page text is stored for search.
- **Hindi.** Printed Devanagari pages are detected, labels mapped to the English parsers, digits normalised, names transliterated and flagged for confirmation. Handwritten Hindi is not supported; it is routed to an officer with low confidence.

## 6. Adjudication

Order of operations: non-payables (5.1) → room cap (4.1) → proportionate deduction (4.2) → per-line whole-rupee rounding → sub-limit by largest remainder (4.3) → co-pay (6.1 plus `extra_copay_rules`) → sum-insured ceiling → waiting periods (3.1, 3.2) and exclusions (5.2) give reject.

**Rules are versioned files** (`rules/<date>.vN.yaml`). Results record `rules_version`. `RULES_SELECTION=latest` (default) judges every new claim by the newest file; `admission_date` uses the version in force on admission. A change-request rule carries its own `text`, which becomes its citation. See [docs/CHANGE_REQUESTS.md](docs/CHANGE_REQUESTS.md).

Clause text comes from the policy wording. The extracted text is committed next to each PDF (`policies/*.txt`, produced by `pdftotext -layout`) so hosts without poppler load identical text.

## 7. Fraud signals

| Signal | How it is detected |
|---|---|
| `duplicate_bill` | same bill number and hospital, identical page hash, or same patient, hospital, dates and amount, on another claim that **arrived earlier** |
| `impossible_dates` | printed discharge before admission; reported stay inconsistent with billed days |
| `total_mismatch` | printed total differs from the sum of lines after the re-read repair is exhausted |
| `name_age_mismatch` | document name or age disagrees across documents, or with the core's member of record (single-member plans) |

Every disagreement is re-read before it is flagged, and each flag points to the page where it was found.

**Ordering matters.** Duplicates compare a claim with earlier ones, so (a) the registry stores a claim's *arrival* time, not its indexing time, and (b) a claim waits while an earlier claim on the same policy is still queued or processing. Without both, two copies submitted together could pass each other unseen; this was found and fixed in testing.

## 8. Orchestration

| | Claim workflow | Officer assistant |
|---|---|---|
| Routing | deterministic LangGraph edges | rules-first skills registry; a model only if no rule matches and one is configured |
| Cost | no model hop on the money path | tokens only on fallback |
| Auditability | same input, same path | skill and entities logged; every opened claim audited |
| Scale | stateless nodes, any worker | stateless per request |

```mermaid
flowchart LR
    Q["Officer question"] --> RES["Resolve entity"]
    RES -->|"claim id"| ONE["that claim"]
    RES -->|"policy number"| POL["claims on the policy"]
    RES -->|"name, exact or prefix"| NAME["index range scan"]
    RES -->|"name with typos"| FZ["fuzzy match on cached names<br/>ambiguity asks which one"]
    ONE & POL & NAME & FZ --> SK["Pick skill by pattern<br/>(lower priority number first)"]
    SK --> PACK["Load only that claim's evidence pack"]
    PACK --> ANS["Grounded answer<br/>citations, audited"]
```

Skills are plain Python files dropped in `skills/` (see `skills/README.md`). Memory is bounded: at most 5 claims in focus and the last 8 turns. An unknown name is reported as unknown; it never silently reuses the previous claim.

The claimant chat is a state machine with templated replies, not a text generator. Values it shows are either read from a document (with page and confidence) or typed by the claimant and labelled "declared". Claimants never see fraud flags or the recommendation. A name alone never reveals whether a claim exists; a name plus the matching policy number shows a claimant-safe status.

## 9. Data model and storage

```mermaid
erDiagram
    claims ||--o{ pages : has
    claims ||--o{ claim_files : has
    claims ||--o{ claim_flags : raises
    claims ||--o{ claim_deductions : explains
    claims ||--o| bills : registers
    bills ||--o{ bill_pages : "page hashes"
    claims ||--o{ kb_pages : "page text"
    claims ||--o{ kb_prescriptions : "medicines"
    claims ||--o{ audit : logs
    claims ||--o{ outbox : "core pushes"
    claims {
        text claim_id PK
        text policy_number
        text status
        text decision
        text lane
        text patient
        double received_at
        double lease_until
    }
    audit {
        bigint seq PK
        text claim_id
        text action
        text prev_hash
        text hash
    }
    blobs {
        text key PK
        bytea data
    }
```

**Hybrid storage.** Typed columns for anything queried, ranked or counted (status, lane, patient, amounts, flags, deductions). JSON or gzip for the per-claim evidence and trace. A decision or audit event is never kept only inside JSON. Originals live in object storage.

| Object | Key | Retention |
|---|---|---|
| Original upload | `originals/<sha256>.<ext>`, immutable, identical files stored once | about 7 years after decision; legal hold exempts a claim |
| Page image | `pages/<sha256>.jpg` (JPEG q80, 3.4x smaller than PNG) | 90-day TTL; re-rendered from the original on demand |
| OCR record | `ocr/<key>.json` | 14-day TTL cache |
| Analysis record | `analysis/<claim>.json.gz` (fields, evidence, page text) | kept with the claim |
| Thumbnail | `thumbs/…` (360 px JPEG) | cache |

Schema changes are versioned migrations (currently 7), applied under an advisory lock so replicas can start together.

**Audit.** One global hash chain (`hash = H(prev_hash, event)`), appended under an advisory lock; `/api/audit/verify` walks it incrementally from checkpoints. Editing any past event breaks every later hash.

## 10. Queue and concurrency

A leased-job table in the database, not a broker:

```sql
UPDATE claims SET status='processing', lease_until=:t
 WHERE claim_id = (SELECT claim_id FROM claims
                    WHERE (status='queued' AND next_run <= :now)
                       OR (status='processing' AND lease_until < :now)
                    ORDER BY received_at LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING *;
```

- Any number of workers lease concurrently without blocking or double-processing (tested with 8 racing threads on SQLite and PostgreSQL).
- A worker that dies loses its lease; the job is retaken. Failures retry with backoff, then fail visibly with the error recorded.
- Oldest first, so an original always starts before its copy.
- **Serverless**: with no worker threads, `drive()` runs the same loop inside a polling request: it starts no new claim after `DRIVE_BUDGET_S`, a started claim always finishes, and leases last 330 s so a killed request hands its claim to the next poll.
- Kafka is a sink, not the system of record: the officer queue needs "open work by lane, oldest first", duplicate lookups and transactional state changes, which a log cannot answer. The audit log doubles as the outbox; a leased relay tails it by sequence and publishes at-least-once, keyed by claim id, with no personal data.

## 11. SOAP adapter

Matches the contract the sandbox documents (operations `Login`, `GetPolicy`, `SubmitClaimDecision`, `GetClaimStatus`; namespace `http://starrhealth.example/core/v1`; endpoint `/core`; faults `SESSION_EXPIRED`, `POLICY_NOT_FOUND`, `INVALID_REQUEST`, `SYSTEM_BUSY`).

- **Sessions.** Single-flight login shared by all threads; renewed before the 5-minute or 25-call limit and again on `SESSION_EXPIRED`.
- **Retries.** Bounded, jittered backoff on `SYSTEM_BUSY` and transport errors.
- **Idempotency.** A deterministic `RequestId` per (claim, decision, amount, revision). An override bumps the revision, so a reversal is a new instruction, not a replay. Remarks are excluded from the key so rewording a note cannot create a second payment.
- **Outbox and reconcile.** A decision is written to the outbox first. After an ambiguous failure (sent, no answer) the adapter reads `GetClaimStatus` before it sends again.
- **Verification.** Exercised against `mock_core.py` (expiry, busy faults, dropped responses). Not yet run against the live core; `scripts/probe_core.py` checks it from your machine.

## 12. Interfaces

- **Officer workbench** (`static/`): control tower, queue by lane, claim view with source highlighting, policy calculation (deductions grouped by clause), fields, signals, audit, metadata as a collapsible JSON tree, confidence, receipts, printable report, analytics, evaluation, turnaround.
- **Officer assistant** (`/api/assistant`): resolves a claim id, policy number or patient name, then answers from that claim's evidence pack. Lookups need no officer name (recorded as `guest`); decisions and overrides always do.
- **Claimant chat** (`/chat`): text, photos, PDFs, and Word or Excel files (LibreOffice, or `app/office.py` where it cannot be installed).
- **Evidence pack** (`app/report.py`): one function builds fields, pages, calculation with clause text, signals, audit and declared values. The UI tabs, the printable report and every assistant skill read it, so they cannot disagree.

## 13. Latency and scalability

Sizing for the brief: about 1,330 claims and 33,000 pages a day, roughly 55 claims an hour on average, planned for a 10x peak. Full capacity model: [docs/SCALE.md](docs/SCALE.md).

**Per-claim latency**

| Technique | Effect |
|---|---|
| OCR cache keyed by content hash and engine | a repeated page costs nothing; evals and retries are cheap |
| Remote OCR pages read in parallel (4 at a time, order kept) | a 40-page claim is I/O bound, not serial |
| Re-reads only on disagreement, at most two sizes with Azure | the common claim pays for one read per page |
| No model call on the money path | deterministic, no network hop |
| SOAP session reuse and single-flight login; one `GetPolicy` per claim; decision push is asynchronous through the outbox | the core's 2 to 6 s per call is paid once per claim and never blocks reading |
| JPEG pages (3.4x smaller than PNG), thumbnails cached in the object store | faster page loads, less storage |

**Throughput and scale**

| Technique | Effect |
|---|---|
| Stateless workers leasing with `SKIP LOCKED` | scale by queue depth; 1,394 leases a second across 8 workers at 200,000 claims |
| Partial index for the officer queue (undecided claims only) | queue page 540 ms → 0.6 ms at 1M claims, independent of history |
| List views select light columns and never read JSON | constant row size |
| Duplicate detection is three indexed lookups | under 1 ms, no table scan |
| Daily rollups (`stats_daily`) for closed days, live aggregate for today only | 30-day dashboard 1.4 s → 0.11 s at 1M claims |
| Control tower cached for 1 s | any number of open screens cost one query set |
| Derived data (page images, OCR) expires by TTL and is regenerated on demand | storage tracks live claims, not history |
| Serverless: pool of 3 connections, prepared statements off for transaction poolers | works behind Neon or Supabase poolers |

**What limits you, in order:** OCR CPU or Azure quota (add workers or raise the tier); PostgreSQL writes (one primary handles thousands of claim updates a second; the only global serialisation point is the audit chain at about 2,000 events a second); object-store bandwidth; beyond about 100M audit rows, partition `audit` by `seq`.

## 14. Security and residency

- Data stays in your database and object store, in India, encrypted at rest (`S3_SSE`). OCR is local with Tesseract. With Azure it is a processing region you choose (Central India).
- The outbound call to a model (`LLM_BASE_URL`, must be in-region for real claims) carries claim facts without name or policy number for clause review, and claim text for chat.
- **No credentials in the repository.** Everything secret comes from the environment (`.env`, git-ignored, or the host's secret store). `tests/test_no_secrets.py` fails the build if a known credential or key-shaped string is committed. See [docs/SECRETS.md](docs/SECRETS.md).
- Downloader: http(s) only, size and count limits, private-address block. Officer actions need a name (and a bearer token when `OFFICER_TOKEN` is set). Audit events are hash-chained.

## 15. Failure handling

| Failure | Behaviour |
|---|---|
| Worker dies mid-claim | lease expires; another worker retakes the job |
| OCR throttled (HTTP 429) | honour `Retry-After`, bounded retries, then the claim retries with backoff |
| Core session expires | renew and retry the same call |
| Push response lost | `GetClaimStatus` decides whether to resend; the same `RequestId` makes a resend harmless |
| Core unreachable | claim is held (`query`), banner in the workbench, nothing is approved on a guess |
| Unreadable page or amount | that fact is unknown; the claim goes to an officer with the page highlighted |
| Serverless request killed | the 330 s lease expires; the next poll continues |
| Database migration on many replicas | serialised by an advisory lock |

## 16. Module map

| Module | Role |
|---|---|
| `ocr.py` | PDF render (poppler or pypdfium2), Tesseract or Azure to lines with boxes, content-hash cache, re-reads |
| `extract.py`, `claimdoc.py`, `hindi.py`, `prescription.py` | classification, parsers, bill reconciliation, name voting, Hindi mapping, prescription knowledge base |
| `fraud.py` | four signals, each confirmed by re-read before flagging |
| `policy.py`, `rules.py`, `outcome.py`, `rules/*.yaml` | clause parsing, `Decimal` engine, versioned config, FULL/PARTIAL/REJECT outcome |
| `graph.py`, `pipeline.py` | LangGraph workflow, worker threads, serverless `drive()` |
| `soap.py`, `mock_core.py` | adapter and a fault-injecting mock core |
| `db.py` | `Repo` on SQLite or PostgreSQL: migrations, leased queue, registry, audit chain, outbox, aggregates |
| `storage.py`, `pages.py` | object stores (local, S3, database), content-addressed keys, OCR cache, page re-render |
| `assistant.py`, `retrieval.py`, `skills*.py`, `intake.py`, `report.py`, `citations.py` | assistant, entity retrieval, claimant chat, evidence pack, citation check |
| `events.py`, `retention.py`, `worker.py` | audit relay, TTL and purge with legal hold, stand-alone worker |
| `llm.py` | provider-agnostic; clause review on every claim; `NoLLM` for tests; verbatim-quote verification |
| `main.py`, `static/`, `api/index.py` | API, workbench, Vercel entry point |
