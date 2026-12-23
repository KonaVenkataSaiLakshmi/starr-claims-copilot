# Design decisions

Each entry: what we chose, why, and what it costs.

1. **Code calculates, the LLM explains.** Amounts, eligibility, flags and the decision come from a `Decimal` rules engine. The LLM can explain a line, cross-check the policy text and answer grounded questions, and its quotes are verified verbatim against the clause. *Cost:* a new kind of rule is a rules-file or code change, not a prompt change.
2. **Rules are versioned data.** `rules/<date>.vN.yaml`; a change request is a new file. Default: every new claim uses the newest version. `RULES_SELECTION=admission_date` makes a claim use the version in force on its admission date. *Cost:* each file repeats unchanged rules, but any version reads on its own.
3. **Uncertain means query.** Missing member data, any fraud flag, an unreadable amount or an unknown plan goes to an officer. An officer confirms a `query` with a written note, or overrides it with a reason. *Cost:* more officer work on poor documents.
4. **An OCR repair needs proof.** A misread amount is corrected only if exactly one single-digit hypothesis explains the printed-total difference *and* a targeted re-read of that line independently yields the repaired value. A sum insured below ₹50,000 or an age that differs from the ID by one dropped or extra digit is treated as OCR noise, not tampering. The stress test (blur, skew, JPEG, noise) guards this. *Cost:* some genuine one-digit tampering that coincides with an OCR confusion is read as noise; it still shows in the audit trail.
5. **Deterministic routing on the money path.** LangGraph conditional edges, no LLM supervisor: same input, same path, no extra model call. The officer chat sorts questions by rules and skills; a question none of them covers goes to the model once, with the pages, the claim record and the policy. An earlier model-based router sent "why is this rejected" to the policy search and was removed.
6. **PostgreSQL queue, not a broker; bytes in object storage, not the database.** `SKIP LOCKED` leasing gives retries, crash recovery and horizontal workers (about 1,800 leases a second at 1M rows) with no extra service; files go to S3-compatible storage keyed by content hash so the database stays small and identical uploads cost nothing. SQLite and a local directory remain for a one-box pilot behind the same interfaces. *Cost:* two stateful services to run and back up (see docs/OPERATIONS.md); if you need event fan-out, publish from an outbox to Kafka.
7. **Idempotent core pushes.** A deterministic `RequestId` per decision, an outbox, and reconcile-before-resend via `GetClaimStatus`, so a lost response never pays twice. An override is a new revision, so a reversal is a new instruction.
8. **Local OCR by default, Azure where there is no host.** Tesseract on the deployment host keeps documents in India and costs nothing per page; Vercel has no system binaries, so `OCR_ENGINE=azure` (Document Intelligence, Central India) is the serverless path. The Azure path is untested for accuracy here. *Cost:* lower accuracy than a cloud OCR service, which is why the checksum and re-read logic exists.
9. **A model may point to a field, never supply it.** If the parser misses a name, date or diagnosis, the model may name the line it is printed on. Code checks that the quote is on the page with its label, and reads a date again itself. Such a claim always goes to a person. *Cost:* one more call on unusual layouts.
10. **Derived data is a cache, originals are the record.** Page JPEGs and OCR records expire by TTL and are regenerated on demand; originals are immutable, shared by hash, kept about 7 years after the decision and exempt while a legal hold is set; results, analysis and the audit chain are never deleted. *Cost:* opening a page of an old claim re-renders it (under a second).
11. **Dashboards read rollups, not the claims table.** Closed days come from `stats_daily` (rebuilt idempotently), today is live. *Cost:* decisions recorded more than 7 days after receipt are not reflected in the override-rate rollup.

## 12. Kafka: a sink, not the system of record
The officer queue needs "open work by lane, oldest first", duplicate-bill lookups and transactional state changes: indexed queries a log cannot answer. So the database (leased queue with SKIP LOCKED) stays the source of truth. Kafka earns its place for fan-out (analytics, notifications, a lake) and for buffering bursts far beyond the database's write rate, so it is an optional sink fed from the audit log by a leased relay. Revisit if sustained intake exceeds what one Postgres primary absorbs (order of thousands of claims per second, ~100x the brief's load).

## 13. The claimant chatbot does not generate text
A claims intake bot that sounds fluent but invents a date or a status is worse than a form. It is a state machine with templates; every value shown is either read from a document (with page and confidence) or typed by the claimant and labelled as such. About a filed claim it shares the status only; `ClaimStatusOut` refuses any other field, so nothing can leak by accident. Anything more goes to a person through a support ticket.

## 14. Assistant memory is scoped, not summarised
Retrieval is by entity (index lookup), and only the named claim's evidence pack is loaded. Memory is the focus plus a few turns; skills are deterministic so nothing is replayed to a model. This keeps cost flat, avoids leaking other patients' data into an answer, and lets new capabilities ship as one file.

## 15. Prompt injection is contained, not just detected
Detection by patterns can be evaded, so it is not the defence. The model has no tools and no say over amounts or decisions, its replies are checked against the source, and lines aimed at the software are removed before a prompt is built. A match also keeps the claim from being decided automatically. *Cost:* a genuine letter with such wording needs a person.

## 16. No vector database
Questions are about one claim of a few dozen pages, and names, dates and amounts must match exactly. Ranking lines by rare words is exact, explainable and needs no extra service. *Cost:* a question in quite different words from the document may get "I don't know".

## Alternatives considered

| Area | Chosen | Alternatives considered | Limit of the choice |
|---|---|---|---|
| Who decides | rules engine decides, LLM explains | LLM supervisor choosing the path and amount | a new kind of rule is a rules-file change, not a prompt |
| OCR | Tesseract self-hosted; Azure on Vercel | a vision model (not built); Azure everywhere | Tesseract is less accurate, hence checksum and re-read; Azure needs an account and has quotas; measured on only two labelled claims |
| Storage | typed columns plus JSON evidence | all-JSON per claim; fully normalised tables | more columns to maintain; JSON cannot be queried, ranked or counted |
| Queue | database lease with `SKIP LOCKED` | Kafka or RabbitMQ as the queue | one primary bounds write throughput (thousands of updates a second); polling adds up to 0.4 s |
| Orchestration | deterministic graph edges | LLM-routed supervisor | cannot reroute on novel inputs; those go to an officer |
| Page images | JPEG q80, regenerated on demand | keep PNG | 3.4x smaller; an old claim's page costs under a second to re-render |
| Dashboards | daily rollups plus live today | aggregate the claims table live | override rate misses decisions recorded more than 7 days after receipt |
| Officer queue index | partial index on undecided claims | full index on status | cannot answer ad-hoc history queries (those use other indexes) |
| Duplicate detection | three indexed lookups, ordered by arrival | scan all bills; compare by indexing time | same-policy claims run in order, so a burst on one policy is serial |
| Intake chatbot | state machine with templates | generative chat | rigid wording; unusual messages get a list of what is still needed |
| Assistant memory | scoped to named entities, bounded turns | summarise the whole history | follow-ups about an unnamed claim need a prior focus |
| Serverless work | submitting a claim starts a work request, which hands over to the next | background threads | a cut-off run waits for the next visit or the daily check |
| Files on Vercel | database blobs | S3 bucket | database grows with scans; large files are sent in pieces because of the 4.5 MB request cap |
