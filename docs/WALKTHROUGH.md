# Setup walkthrough, step by step

Three ways to run it. Pick one; each ends with the same check: `GET /health` and one claim processed.

## 0. What you need

| For | You need |
|---|---|
| any run | Python 3.12+, `git`, the claims pack (for demo data and evals) |
| local OCR (A, B) | `tesseract` (with `eng`, optionally `hin`) and `poppler` (`pdftoppm`, `pdfinfo`, `pdftotext`) |
| Vercel (C) | an Azure Document Intelligence resource and a Postgres database, see [VERCEL.md](VERCEL.md) |
| the real policy core | `SOAP_URL`, `SOAP_USER`, `SOAP_PASSWORD` from the brief |

macOS: `brew install tesseract tesseract-lang poppler`. Debian/Ubuntu: `apt install tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin poppler-utils`.

## A. Local run (fastest)

1. **Get the code and install**
   ```bash
   unzip starr-claims-copilot.zip && cd starr-claims-copilot
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements-dev.txt
   ```
2. **Create your secrets file.** `.env` is git-ignored; nothing secret is ever in the repo.
   ```bash
   cp .env.example .env
   ```
   Fill in `SOAP_URL`, `SOAP_USER`, `SOAP_PASSWORD` (from the brief). Optional: `LLM_PROVIDER=anthropic` and `LLM_API_KEY`.
   No SOAP details yet? Set `CORE_FALLBACK=assume_eligible` for a demo. **Never use that in production**: it skips the waiting-period check.
3. **Start**
   ```bash
   python -m app            # http://localhost:8000
   ```
4. **Check** `curl localhost:8000/health`
   - `core` should say `configured` (else every claim lands in `query`, by design)
   - `secrets_set` shows which secrets exist (true/false only)
   - `setup_warnings` should be empty
   **Check the real core** (needs your `SOAP_*` secrets; read-only):
   ```bash
   python scripts/probe_core.py --raw                      # login, GetPolicy for a few policies, unknown-policy fault
   python scripts/probe_core.py --submit PROBE-1           # also sends one QUERY twice with one RequestId (creates a submission)
   ```
   Every line must say OK; paste any FAIL or EMPTY line back if something differs from the documented contract.
5. **Load the demo claims** (one per lane, including the planted frauds)
   ```bash
   python scripts/seed_demo.py --pack <claims pack> --url http://localhost:8000
   ```
6. **Open the workbench** at `http://localhost:8000`, type your name in the *Officer* box (needed to approve or override), open **Queue**, click a claim.
7. **Try the claimant chat** at `/chat`: type a patient name and policy number, attach documents, send.

## B. Docker Compose (Postgres + MinIO + worker + Kafka-ready)

1. `cp .env.example .env` and set **all** of: `POSTGRES_USER`, `POSTGRES_PASSWORD`, `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD` (compose refuses to start otherwise), plus the `SOAP_*` values.
2. `docker compose up --build`
3. `curl localhost:8000/health` (`database` must say `postgresql`, `blobs` must say `s3`).
4. Single-container pilot instead: `docker compose -f docker-compose.lite.yml up`.

## C. Vercel

Follow [VERCEL.md](VERCEL.md): Azure OCR + Postgres, set the environment variables as secrets, deploy, open `/health`.

## Using it

| Task | How |
|---|---|
| File a claim as an officer | **New claim**, policy number (required), claim id (optional, generated if blank), attach files |
| Read the reasoning | open the claim: **Policy calculation** shows each deduction with its clause; **Fields** links each value to the page it came from |
| See why it was held | **Signals** lists fraud flags with the page they were found on |
| Decide | **Approve** (the recommended outcome) or **Override** with a reason; both are written to the audit log, then pushed to the core once (idempotent `RequestId`) |
| Ask about a claim | **Assistant** (bottom right): a patient name, claim id or policy number; "prescriptions", "audit", "which claims have pantoprazole" |
| Machine-readable record | claim tab **Metadata**: collapsible JSON of everything that was extracted and decided |

### The automated test hook

Turn it on with `ENABLE_EVAL_API=true`.
```bash
curl -X POST $HOST/api/eval/claims -H 'Content-Type: application/json' \
  -d '{"claim_id":"C1","policy_number":"STH2400222","files":["https://.../bill.pdf"],"network":true}'
# {"status_url":"https://HOST/api/eval/claims/C1/status"}
curl $HOST/api/eval/claims/C1/status
# {"status":"ready","result":{"decision":"partial","payable_amount":35700,"fields":{...},"fraud_flags":[]}}
```

## When something looks wrong

| You see | Cause | Fix |
|---|---|---|
| Every claim is `query` | the policy core is not configured, so the first-policy-start date cannot be verified | set `SOAP_*`; for a local demo only, `CORE_FALLBACK=assume_eligible` |
| `/health` says `setup_warnings` | it names the missing variable | set it, redeploy or restart |
| Assistant answers "guest" lookups | no officer name entered | fine for reading; enter your name to approve/override |
| Port 8000 busy | an old server is still running | `pkill -f "uvicorn app.main"` and start again |
| `tesseract: not found` | local OCR needs the binary | install it (section 0), or use Azure (`OCR_ENGINE=azure`) |
| Compose: `set POSTGRES_PASSWORD in .env` | secrets are required, no defaults | fill them in `.env` |
