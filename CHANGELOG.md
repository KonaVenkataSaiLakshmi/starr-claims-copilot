# Changelog

## Change request: policy year 2027, and bills that must add up (27 Dec, rules v2026.1 and v2027.1)
**Rules by admission date.** `v2026.1` judges admissions before 1 January 2027 and `v2027.1` those from that day, whenever the claim is run. `RULES_SELECTION=admission_date` is now the default; `RULES_VERSION=v2026.1` switches the 2027 rules off. Amounts for 2026 admissions are unchanged: v2026.1 is 2026-12-23.v3 plus the claim type label.

**New in v2027.1**
- **Day care claims** have no room rent limit (4.1) and no proportionate deduction (4.2). Everything else applies: waiting periods, non-payable items, the cataract sub-limit, co-pay. A claim is day care when the discharge summary says so or the patient left on the day of admission. A claim called day care with a stay of more than one night is confirmed by a person.
- **A hospital outside the network** adds 15% co-pay. Percentages are added to the co-pay in 6.1 and limited to 30% together: a senior member pays 30%, not 35%. When nobody said whether the hospital is in the network, the claim is a query.
- The two rules are cited as CR-1 and CR-2 with their own text, because they are not in the policy wordings.

**Claim type and network.** The test hook returns `claim_type` (`inpatient` or `daycare`). The queue and claim screen show it, and an officer can set the network there; the claim is then calculated again and the change is in the audit trail.

**Bills must add up.** Reading every figure right is not enough if nobody compares them:

| Gap | Now |
|---|---|
| The printed total was not read, so the lines were checked against nothing | query, missing fact `bill_total` |
| Room rent is not the daily rate x days | the line is read again; if it stays, query, `room_charge` |
| With two bills in a claim, only the first was in the amount billed | every bill counts, repeat copies once |
| Two copies of a bill with different totals | query, `bill_copies` |
| The calculation's own lines and totals | checked after every deduction, `calculation` |

With more than one bill, the claim screen groups the calculation by bill, with the page and a subtotal for each, so it can be compared with the page beside it. The report gives the page of every line.

Each check is listed on the claim screen under "Do the numbers agree?" and in the report.

**Chats.** Both officer chats now answer "what if the room was 10000 per day?" (the floating one said "I don't know"), what-if for day care and the network, "is this day care?" and "do the numbers add up?". "How many claims are waiting?" is no longer taken for a medicine search. "What does clause 4.2 say?" quotes clause 4.2, and says so when it was not applied to the claim. The claimant chat answers "is day care treatment covered?" without promising cover.

**Measured** with `evals/change_request.py`, made-up claims read by real OCR:

| | Before (2026 rules) | After |
|---|---|---|
| Change request cases right | 5 of 14 | 14 of 14 |
| Mean error in the payable amount | ₹5,576.92 | ₹0 |
| Bills that must add up | not measured | 6 of 6 |

The labelled claims stay at 20 of 20, rejections at 14 of 14 and stress at 23 of 23. No decision changed on them, and the new checks raise nothing on the 60 claims of the pack beyond the three altered totals already found.

## Policy number checked against the documents (24 Dec)
- **A claim filed under one policy with another policy's papers was calculated on the wrong cover.** The policy number on the bill and the ID card is now compared with the one the claim was filed under. A difference is read a second time, and if it stays the claim is a query for an officer: it is neither approved nor rejected. The reason names both numbers and the page.
- It is a missing fact, not a fifth fraud signal, so the test hook's reply keeps its exact form. A number that is not printed clearly raises nothing. No false alarm on the 60 claims of the pack.

## Test hook, claimant page, previews (24 Dec)
- **"What's 650?"** and other bare amounts are explained from the calculation: what the amount is, the bill lines behind it and the clause. The AI model now also sees the total not payable.
- The Copilot says correctly whether the AI model or a word search looked for an answer that was not found.
- **Fixed: claims sent with `"network": false` were refused with a 400.** The hook read the field as "the files are on this machine"; it means the hospital is not a network hospital (policy clause 1.2). Links are now always downloaded, and the value is stored with the claim (migration 10).
- **Rules**: a co-pay rule can now depend on the network hospital (`when: {network: false}`). No such rule is switched on, because the policy wordings have none. If a rule needs it and nobody said, a person is asked.
- **Claimant page**: the officer mode is gone. A browser used in the workbench before could switch it to the officer's answers.
- **Officer chatbot**: answers about a claim's documents show a picture of every page, with a larger preview, instead of raw addresses.
- **Fixed: overriding to "reject" was refused** because the amount stayed at the recommended value. The amount now follows the choice (reject pays 0), the button names the decision it will save, and a missing reason is said clearly.
- **An officer can override any decision to any other**, automatic ones included; all 16 combinations are tested. A claim whose bill total could not be read can now be paid too.
- **Pressing a decision button twice** records it once. The buttons wait while the policy core answers.

## Two chatbots, and support tickets (23 Dec)
- **Claimant chatbot** shares only the status of a claim. Amounts, dates, reasons and what was read from the documents are no longer shown there. The reply is a Pydantic model that refuses any extra field.
- **Support tickets**: "Raise a support ticket" asks what the claimant expects and sends it with the claim id to the new **Support** tab. The answer typed there appears when the claimant next checks the claim.
- **Officer chatbot** is the new name of the assistant that shows the full record.
- **Copilot tab**: example questions to click; "bill gap?" is understood; each answer says whether the AI model, the stored record or a word search gave it.
- Fixed: correct answers from the AI model were thrown away when it wrote its source as 【p.1】 or used special hyphens and spaces, or named no page. In the last case code now finds the page, or drops the answer.
- Fixed: "who is the treating doctor?" opened the prescriptions. It is now answered from the pages.
- A logo in the browser tab, both page headers and the README.
- The newest chat answer is no longer hidden behind the suggestion buttons.
- README: buttons, architecture at the top, walkthrough questions; every picture recorded on the live site with the language model connected.

## Decisions explained, no review skipped, rejections measured (23 Dec)
- **"Why is this rejected?"** and similar questions were not understood: the claim's Copilot tab searched the policy and said "I don't know", and the assistant once judged from the bill that a rejected claim could be paid. Both chats now answer from the recorded decision with its reason and clause, and the model may not give its own opinion on paying.
- **No clause review is skipped.** When the model's free limit is reached the review waits, is finished automatically later, and until then the claim is not decided automatically. A review counts only when every clause was answered.
- **Azure's free tier**: calls are paced to its limit instead of being refused and retried.
- **Rejection test** (`evals/reject.py`, Evaluation tab): 14 of 14. The labelled claims contain no rejection, so nothing measured it before.

## Chats find claims, and documents cannot give orders (23 Dec)
- **Officer assistant** finds a claim by any claim id (ids such as `CLM-20261223-2856C3` were not recognised), and a policy number opens its claims at once when they belong to one patient. An unknown id or policy number is said plainly.
- **Claimant chat** shows the status, stay, bill total and decision of filed claims when given the policy number with the patient's name or the claim id, in any order. `CLM031` was read as a bill line of ₹31. An officer who types a name or id there is switched to officer mode.
- A chat that was deleted or has expired no longer loses the message: it carries on in a new one.
- **Prompt injection**: text in a document that instructs the software is found, kept away from the AI model, shown to the officer with its page, and logged. The claim is not decided automatically. No false alarm on the 286 pages of the claims pack.
- **No skipped tests**: both pipeline jobs install the OCR programs and read real sample pages; a skipped test now fails the pipeline.
- README and ARCHITECTURE rewritten for the current system, with diagrams of ingestion, retrieval and grounding, decisions, prompt injection and evaluation, and new pictures.
- The claimant chat no longer says documents stay in India on the demonstration site, which runs outside India (`DATA_NOTICE`).

## Limits closed, and the rollout plan (23 Dec)
- **Rollout tab** and a fuller `docs/ROLLOUT.md`: stages with gates, stop rules, owners, risks and the data boundary; gates are measured live.
- **A claim starts by itself on Vercel.** Submitting it starts the work; no screen or poll is needed. A daily check catches anything left.
- **Large files** (up to 25 MB) are sent in pieces, past Vercel's 4.5 MB limit; large downloads are streamed.
- **Word, Excel and text files** are converted on Vercel without LibreOffice.
- **Faster reading on your own servers**: one Tesseract thread per page. One worker went from 215 to 395 claims an hour in the new HTTP load test (`scripts/load_http.py`).
- Fixed: two people opening the statistics at the same moment could get an error. Found by the load test.
- The Docker image now includes the Kafka client; before, `EVENT_SINK=kafka` could not work in it.

## Faster screens, and a query can be confirmed (23 Dec)
- The app now runs in Singapore (`sin1`), next to its database. It ran in Mumbai, so every query crossed the sea and back.
- A single query is one round trip instead of three; the queue screen makes one call instead of two; searching no longer runs one query per claim found.
- A screen seen before is drawn at once and then refreshed. Pointing at a claim in the queue starts loading it. Scripts and styles are kept by the browser until they change.
- **Confirm query**: an officer confirms a query with a written note of what is open. Any other officer can later change any confirmed decision with a reason; the claim shows who decided what, and the audit trail records the previous decision and officer.
- The Officer box is a list of the five pilot officers, or another name.

## Officer agent: clean claims are decided automatically (23 Dec, rules 2026-12-23.v3)
- A clean approve or reject is now decided by the officer agent and shows under **Decided**. Partial and query go to a person.
- It decides only when all hold: the policy came from the core, no fraud signal, no missing fact, no value the model had to find, English pages, and the clause review ran and agrees. A rejection also needs the review to confirm the rejecting clause.
- Otherwise the claim waits for a person and says why. A person can override any automatic decision with a reason.
- Control: `auto_decide` and `auto_decide_max_inr` in the rules file. `auto_decide: []` gives every decision to a person.
- The queue opens on all claims, with search by claim, patient or policy number.
- A decided claim has **Send to core** or, once sent, its core reference and **Check against core**, which reads it back and lists any difference (`POST /api/claims/{id}/reconcile`).
- Fixed: the sandbox core reports status, reference and amount but not the decision word, so a push whose answer was lost could never be settled by reconciliation. It is now matched on what the core sends.
- Audit action `officer.auto_decided`. Metrics count automatic and human decisions apart, so the override rate still measures people.

## Officer confirms by name (23 Dec)
- The claim page button names what is being confirmed ("Confirm reject · ₹0"); it used to say "Approve" on a claim recommended for rejection. A claim to investigate has nothing to confirm: the officer decides with a reason.
- Fixed: with a start date from the policy core, the new clause review stopped the claim with an error (v1.0.3 only). Covered by a test now.

## Rules 2026-12-23.v2: stricter matching and switches for the model (23 Dec)
- **Retrieval**: when the parser misses the name, a date or the diagnosis, the model may point to it. Used only if its quote is on the page word for word with the field's label; dates are read again from the quote by code. The claim is marked and never goes to the fast track. Day-first dates (12/10/2026) are understood here.
- **Decision**: a gallbladder stone is no longer treated as a kidney stone, an umbilical hernia as an inguinal one, a hip as a knee, or acute kidney injury and stroke as accidents. TKR, PCNL, "calculus of ureter" are now recognised.
- **Decision**: approve only if nothing but small non-payable items is cut. A small room-rent or co-pay cut is now partial. A claim whose diagnosis cannot be read is always a query, even if the procedure was read.
- **Control**: a new `model:` section in the rules file switches each thing the model may do. A misspelt setting or broken pattern in a rules file now stops the start with a clear message. `/api/rules` shows the switches in force.
- The 60 sample claims, decided again under v1 and v2: all 60 decisions and amounts identical.
- Ideas for field recovery and rules-file checks came from reviewing github.com/Ishan1812/Starr-Health-Claims-Copilot (MIT); the code here is our own.

## Clause review by the LLM on every claim (23 Dec)
- The model step is no longer optional. One call per claim reads the waiting-period, limit, exclusion and co-pay clauses against the claim's facts, says which ones cut the payment, quotes them, and words the reasons. Before, a claim with no deductions never reached the model.
- Checked by code: quotes word for word against the policy, numbers and names against the text sent. What fails is left out and counted.
- Shown on the claim page, in the Explainer robot and in the audit trail. If the model disagrees with the rules engine, or did not answer, the claim leaves the fast track. Amounts and decisions never change.
- Sent to the model for this step: diagnosis, dates, age, room and bill lines. Not sent: patient name and policy number.
- `/health` warns when no model is set up, which fails the deploy check. A per-minute limit is waited out once (up to 45 s).

## Agent view, clear decisions, "I don't know", queue filters (23 Dec)
- **Every screen now shows the decision itself**: Approve (green tick), Reject (red cross), Partial and Investigate (yellow question mark). Before, the queue and claim page showed the arithmetic ("PARTIAL" for a claim recommended as approve, "PARTIAL HELD" for one to investigate). The API is unchanged.
- **Agents at work** in the Control Tower: each pipeline step is a robot, and a claim's journey is a conversation with receipts (page, clause, core record). Built from the stored record by `app/agents.py`; no model writes it. New `GET /api/claims/{id}/agents`.
- **Unknown is no longer a decision.** A bill that cannot be read is `query`, not "reject ₹0". A missing admission date or diagnosis is also `query`; before, the waiting-period or sub-limit check was skipped silently. The claim screen asks the officer for exactly what is missing (`app/needs.py`).
- **Model answers are checked** (`app/grounding.py`): an answer is shown only if it cites a page and every number and full name in it is in the documents. Otherwise the built-in answer quotes the documents or says "I don't know" and asks for more. Line explanations with a number the rules engine did not produce are dropped.
- **Retrieval** ranks lines by how rare the matching words are and ignores filler words. The policy question no longer quotes an unrelated clause. The assistant answers a follow-up no skill covers from the claim's documents instead of repeating the summary.
- **False fraud flag fixed**: the age check against the policy core now reads the page again before it flags, as the ID-card check already did (one misread digit had sent gold claim CLM001 to an officer).
- **Queue filters** with counts: all open, needs attention, processing, ready to decide, decided, all.
- **Chat history** in the officer assistant and the claimant chat: earlier chats by date, search, reopen, delete, new chat. Kept `CHAT_HISTORY_DAYS` (default 30) after the last message, then deleted, except a chat that became a claim. The list is only in the browser that had the chats, because the site has no accounts.
- A claimant who sent 20 quick messages could not start a new chat for a minute: new chats now have their own limit.
- The Assistant button no longer covers **Override** on the claim page.
- **Public address**: `PUBLIC_BASE_URL` is used in the test hook's `status_url` and shown in `/health`; on Vercel it defaults to the project's production domain.

## Live site behaves like the README animations (23 Dec)
Found by uploading claims to the live site in a real browser:
- On Vercel the queue stayed on "Loading…" until a claim was finished, because the list request did the work. Screens now call `/api/work` on the side, so the queue answers at once and shows the progress.
- On Vercel a claim sent through the claimant chat was only read if someone had an officer page open. The chat now starts the work itself.
- The Evaluation tab was empty on Vercel: the saved reports are now deployed, and the tab says they are from a saved test run.
- The officer assistant showed `{inr(...)}` instead of the amounts in a claim's status.
- New manual workflow *Clear claims data* empties the live database before a fresh test.

## Claims read as ₹0 on Vercel (23 Dec)
- Azure returns a label and its value ("Room rent" and "12,600.00") as separate pieces, so dates, diagnosis and amounts were not found. Pieces on the same row are now joined, also on tilted pages. Pages cached before this are read again.
- With a stand-in that splits text the way Azure does, all 20 labelled claims get the right decision and amount. Accuracy with real Azure reads is still to be measured.
- The pipeline waits for the public address to switch to the new version before judging it.

## Tabs, a faster live feed, and versions (23 Dec)
- Fixed: Control Tower could draw over another tab when its reply arrived late (seen on Vercel, where the feed took 5 to 7 s). Each tab now has its own element and refreshes only after the previous reply.
- `/api/live` runs in one database transaction instead of about 20.
- Every healthy deployment is tagged `vX.Y.Z` with a GitHub release; `/health` and the page header show the version.

## Live site returned 404 for every page (23 Dec)
- Removed the catch-all rewrite from `vercel.json`: Vercel now passes the rewritten path to FastAPI, and already sends every request to the app without it. Test added.

## Sample claims for the pipeline (23 Dec)
- `samples/`: six fictional claims, so the tests that read claims now run on GitHub inside the Docker image. They are not uploaded to Vercel.

## CI/CD pipeline (23 Dec)
- `.github/workflows/deploy.yml`: tests with PostgreSQL 18 and a Docker build with a `/health` check on every pull request and push; a push to `main` then copies the GitHub secrets to Vercel, deploys and checks `/health`. Vercel's own deploy-on-push is off.

## Groq support (23 Dec)
- `LLM_PROVIDER=groq` (default model `openai/gpt-oss-120b`), or `openai` with `LLM_BASE_URL` for any OpenAI-compatible service.
- All line explanations of a claim are now one model call instead of one per line (up to 11), for every provider.
- Fitted to Groq's free limits: long claims send the pages that best match the question and tell the model which were left out; after a rate-limit reply no more calls are made until the stated wait is over; the start-up policy cross-check is skipped.
- A key that clearly belongs to another provider is not sent. `tests/test_no_secrets.py` also blocks Groq keys.

## Claude replies no longer cut off (23 Dec)
- Reply limits raised (300-500 tokens to 4,000; question classifier 8 to 1,024), because current Claude models count their thinking towards the limit. Calls use low effort.
- A reply that is cut off, declined or empty is replaced by the app's built-in answer; the officer chat now also does this when the call itself fails. The tokens spent still count in the claim's cost.
- Default model setting is now `claude-sonnet-5-6`. `LLM_MODEL` must be a model that supports the effort setting. Tests added (`tests/test_llm.py`, no API key needed).

## Secrets come only from Vercel in production (23 Dec)
- On Vercel the app no longer reads a `.env` file, so a stray one cannot fill in variables missing from the project settings. Local runs still read it.
- `/health` `setup_warnings` names any missing `SOAP_URL`, `SOAP_USER` or `SOAP_PASSWORD`. Tests added for both.
- Added `.gitignore` and `.vercelignore`; `.env.example` lists the Postgres and MinIO logins that Docker Compose requires.

## Docs, recordings and an assistant fix (23 Dec)
- README and ARCHITECTURE rewritten; README has recorded browser animations (upload, live dashboard, claim detail tour, claimant chat, officer assistant) and approve/partial screenshots.
- Fix found while recording: "show anita das reports" (lower-case full name) matched every Anita; the assistant now treats a run of name words as a full name, and a full name with typos ("lalita bhat") resolves to the closest full name instead of every patient with that surname. Test added.

## Vercel deployment (23 Dec)
- `api/index.py`, `vercel.json` (region bom1, 300 s), `.vercelignore`; context is built lazily (no reliance on the lifespan hook).
- Azure Document Intelligence OCR engine (`OCR_ENGINE=azure`) with 429/Retry-After handling, parallel page reads, and a cropped-line re-read replacing the OpenCV one.
- `BLOB_BACKEND=db`: objects in the database (migration 7); `POSTGRES_URL`/`postgres://` accepted; pooler-safe connections.
- Poll-driven processing (`pipeline.drive`): status polls, the queue and claim pages run queued claims when there is no worker.
- No system binaries needed: PDF render/page count by pypdfium2, thumbnails and image checks by Pillow, policy text from committed `policies/*.txt` (identical parse verified, also with the pypdfium2 fallback).
- Requirements split: lean `requirements.txt` for Vercel, `requirements-local.txt` for Docker/evals. `/health` adds `setup_warnings`.

## Secrets out of the repo (23 Dec)
- `.env.example` and `docker-compose.yml` no longer carry the SOAP host/user/password or default DB/MinIO passwords; compose requires them from `.env`.
- `/health` reports `secrets_set` booleans; `docs/SECRETS.md`; `tests/test_no_secrets.py` blocks committed credentials.

## SOAP adapter checked against the sandbox's own help page (22 Dec)
- Contract (operations, namespace, fields, fault codes, RequestId idempotency) matched what the sandbox documents at GET /.
- Default endpoint is now `/core`; a plain-text 200 (the help page) is no longer mistaken for the SOAP endpoint.
- Sessions renew after 24 calls (sandbox limit is 25) as well as at 270 s (limit 5 minutes).

## Retrieval and chat fixes (22 Dec)
- Assistant no longer refuses when the officer name is empty: lookups run as actor "guest" (token still enforced if `OFFICER_TOKEN` is set); approve/override still require a name and now focus the Officer box.
- New `app/retrieval.py`: claim id, policy number (indexed, migration 6), exact/prefix name, then typo-tolerant name match (rapidfuzz on cached distinct names). Ambiguity asks "which one?"; an unknown name says so instead of reusing the previous claim.
- Claimant chat: repeated name acknowledged once; one next-step message instead of two competing prompts; existing claim status shown only when name AND policy number both match (never fraud flags or the recommendation).

## Outcome, policy calculation view, metadata tree, page table
- Every claim now carries `outcome` (FULL / PARTIAL / REJECT) computed from the policy calculation, plus whether it is HELD and why (unverified fact, fraud signal). The workflow `decision` is unchanged, so the test hook contract is untouched. Queue rows, the claim banner, the decision bar default and the assistant all show it.
- Claim screen: "Policy calculation" tab with billed / deducted / payable tiles, deductions grouped by clause with the clause text expandable, the line-by-line ledger and the trace.
- Metadata tab and audit entries use an expandable, searchable JSON tree (copy, expand all, collapse all) instead of text.
- Migration 5: `kb_pages` (one row per page with its text). Assistant skill `page_search`: "which pages mention room rent". `app/citations.py` verifies "[file, page N]" citations against real pages for any future model-written answer.

## Real data instead of mock
- `data/policy_register.json` + `data/mock_members.json` rebuilt from the real pack (58 policies, 60 claims) by `scripts/build_register.py`; the earlier mock invented identical members.
- `.env.example` and compose carry the brief's sandbox core URL and credentials.
- Fraud: when the core returns `MemberName` / `Age`, the documents are compared with them (not for family floaters).

## Chat page: officer mode, less nagging
- `/chat` shows an "Officer mode" switch when an officer name is saved in the workbench: names and claim ids then go to the officer assistant (status, prescription, receipts, calculation, audit). Without it the page stays the claimant intake bot.
- The claimant bot asks for the policy number once, not after every message, and says documents can be sent first.

## Prescription knowledge base
- Prescriptions are read at ingestion (`app/prescription.py`) into table `kb_prescriptions` (migration 4): patient, doctor, hospital, date, and each medicine with strength, dosing pattern and duration. The scanned line is kept beside every parsed value; OCR confusions fixed (7→1 in a dosing pattern, "Sd"→5 days) are listed; unreadable values stay blank (strengths are never guessed).
- Assistant: "prescription" is answered from the knowledge base; "which claims have ibuprofen" searches it across claims; the case file shows what was prescribed. Earlier claims are indexed on first use.

## Fix pass: upload rules, chat slot-filling, attachments, setup
- Upload: policy number is mandatory (normalised, validated); claim id is optional and generated (`CLM-YYYYMMDD-XXXXXX`); a duplicate id returns 409. The test hook is unchanged.
- Chat: understands a bare patient name, "patient name" with no value, "sth 2400074", "my name is ..."; a policy number is never read as an amount; unknown input says what is still missing.
- Chat attachments: each upload shows a thumbnail card with Preview and Download (`/api/intake/{sid}/docs/{i}[/thumb]`, session-scoped). PDFs are no longer served under a CSP sandbox (Chrome refuses to render them).
- Setup: `.env` is now read automatically; `uvicorn app.main:app` works; the workbench shows a banner when the policy core is not connected (claims then correctly land in "query").

## 2026-12-22 · claimant chatbot, control tower, officer assistant, Hindi, event relay
- **Claimant chatbot** (`/chat`, `app/intake.py`, Pydantic models in `app/schemas.py`): text, photos, PDFs, Word/ODT/RTF/TXT/Excel; slot-filling state machine, templated replies only; typed values are "declared" and never used for money; claimants never see fraud flags or the recommendation.
- **Control tower** (Control tower tab, `/api/live`): live claim flow, throughput, SLA ring, lanes, money waterfall, fraud board, turnaround vs baseline, pilot scorecard, system health, audit feed.
- **Claim evidence**: Confidence, Receipts and Report tabs; `/api/claims/{id}/report` (JSON or printable HTML), audited original downloads; evidence now carries OCR confidence.
- **Officer assistant** (`/api/assistant`, `app/assistant.py`, `skills/`): scoped retrieval by patient/claim, bounded memory for follow-ups, pluggable skills, every claim it opens is audited.
- **Hindi**: printed Devanagari pages read via `eng+hin` (only when real Hindi lines are found), mapped to the same fields; never fast-tracked.
- **Event relay**: the audit log is the outbox; log or Kafka sink with a DB lease, per-claim ordering, no personal data in events.
- Eval contract is validated (`EvalStatus`) before the test hook answers. Stress eval now plants name, age and impossible-date faults too: 23/23. Migrations 2-3 (intake sessions, relay cursor, patient index).

## 2026-12-22 · production storage and scale
- PostgreSQL backend behind `Repo` (SQLite kept for pilots): versioned migrations, pooled connections, `SKIP LOCKED` leasing, advisory-locked audit chain with streamed and incremental verification, indexed duplicate lookups, denormalised columns, daily rollups.
- Object storage (local or S3-compatible): content-addressed originals, JPEG pages (3.4x smaller than PNG), OCR cache, analysis documents; pages re-rendered on demand.
- Retention job with legal hold; stand-alone worker process; paged, index-backed queue API.
- 1M-claim benchmark (`scripts/bench_db.py`) drove: queue 540 ms to 0.6 ms, audit lookup 95 ms to 0.3 ms, 30-day dashboard 1.4 s to 0.11 s.
- Docker Compose now runs Postgres, MinIO, API and scalable workers; CI runs the Postgres variants.

## 2026-12-22 · hardening
- Stress harness (`evals/stress.py`), 17/17. Fixed: age read with an extra digit, sum insured read as a fragment, co-pay shown as `2E+1%`.
- `RULES_SELECTION=admission_date`; change-request rules carry their own citation text; non-numeric clause ids no longer crash sorting.
- Live Analytics and Evaluation pages, `/api/analytics`, `/api/evals`, retry endpoint, `scripts/seed_demo.py`.

## 2026-12-22 · rules v1 (initial)
- Rules file `rules/2026-12-22.v1.yaml`: six claim types, non-payables, approve threshold 0.95.
- Gold set: 20/20 claims fully correct (field F1 1.0, payable exact, decisions 20/20, fraud precision/recall 1.0).

## 2026-12-23 · change request (to be completed when the CR unlocks)
Procedure: copy the latest rules file to `rules/<date>.v2.yaml`, add the claim type under `claim_types` and the co-pay under `extra_copay_rules` (with `text` for the citation), add gold cases, run `python evals/run_evals.py`, record before/after here. `tests/test_change_request.py` rehearses this.
