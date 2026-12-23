# Deploying on Vercel

Vercel runs the API as a Python serverless function (`api/index.py`, region `sin1` = Singapore, next to the Neon database; keep the two in the same region, every query is a round trip). A function has no
disk, no system binaries and no background threads, so four things differ from the self-hosted build:

| Self-hosted | On Vercel |
|---|---|
| Tesseract + poppler | **Azure AI Document Intelligence** (`prebuilt-read`) for OCR; PDFs are rendered by `pypdfium2` |
| Worker threads | **Polls run the work**: a status poll, or `/api/work`, which every open screen (queue, claim, control tower, claimant chat) calls while claims are waiting, processes them inside that request (`DRIVE_ON_POLL`). The queue list itself answers at once and shows progress |
| Files on disk / S3 | Files live in the **same Postgres database** (`BLOB_BACKEND=db`) |
| Local SQLite | **Postgres is required** (`DATABASE_URL` or `POSTGRES_URL`) |

`requirements.txt` is the lean Vercel set (about 150 MB installed). `requirements-local.txt` adds OpenCV, Tesseract bindings and boto3 for Docker.

## Steps

1. **OCR** - in Azure create a *Document Intelligence* resource in **Central India**. Copy its endpoint and key. The free tier (F0) is enough for the demonstration: it takes one page a second, files up to 4 MB and [500 pages a month](https://azure.microsoft.com/pricing/details/ai-document-intelligence/), and the app keeps to that pace. On another tier set `AZURE_DI_TPS` to its calls per second. For real volume without a bill, run the Docker install: Tesseract has no limit.
2. **Database** - add a Postgres database to the Vercel project (Marketplace: Neon, Supabase...), in the same region as `regions` in `vercel.json` (Neon: Singapore). Use the *pooled* connection string. The integration sets `POSTGRES_URL`; either name works.
3. **Import the repository** in Vercel (framework preset: Other). Keep the detected settings.
4. **Environment variables** (Production), all as secrets, none in the repo:

   | Variable | Value |
   |---|---|
   | `AZURE_DI_ENDPOINT`, `AZURE_DI_KEY` | from step 1 (selects `OCR_ENGINE=azure` automatically) |
   | `DATABASE_URL` or `POSTGRES_URL` | from step 2 |
   | `ENABLE_EVAL_API` | `true` (turns on `POST /api/eval/claims`) |
   | `SOAP_URL`, `SOAP_USER`, `SOAP_PASSWORD` | from the brief |
   | `LLM_PROVIDER`, `LLM_MODEL`, `LLM_API_KEY` | needed for the clause review on every claim; without them the deploy check fails. `groq` + `openai/gpt-oss-120b` (free tier, sample claims only: data goes to the US) or `anthropic` + `claude-sonnet-5-6` |
   | `OFFICER_TOKEN` | optional |

5. **Deploy**, then open `/health`. `setup_warnings` names anything missing (for example "no OCR engine on serverless"). `"database"` must say `postgresql`, `"blobs"` must say `db`, `"ocr_engine"` must say `azure`.
6. Send one claim through the hook with the production URL and poll its `status_url` until it says `ready`.

A variable changed later takes effect after a redeploy.

## Deploying from GitHub (secrets kept in GitHub)

`.github/workflows/deploy.yml` replaces steps 3 to 5. On every push to `main` (or **Actions > CI/CD > Run workflow**) it runs
the tests (with PostgreSQL 18) and builds and starts the Docker image, then copies the GitHub secrets to Vercel's Production variables, deploys, and checks `/health`. Vercel's own
deploy-on-push is turned off in `vercel.json` so each push deploys once.

Set these under **Settings > Secrets and variables > Actions**:

| Kind | Names |
|---|---|
| Secrets, required | `VERCEL_TOKEN`, `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID`, `SOAP_URL`, `SOAP_USER`, `SOAP_PASSWORD`, `AZURE_DI_ENDPOINT`, `AZURE_DI_KEY` |
| Secrets, optional | `DATABASE_URL` (unless a Vercel Marketplace database already sets `POSTGRES_URL`), `OFFICER_TOKEN` (the workbench does not send this token yet, so setting it blocks the workbench) |
| Clause review (secret `LLM_API_KEY`, variables) | `LLM_API_KEY`, `LLM_PROVIDER`, `LLM_MODEL` |
| Variables, optional | `ENABLE_EVAL_API`, `SOAP_PUSH_DECISIONS`, `LLM_BASE_URL` |

Pull requests run the tests and the build but never deploy. The build step also runs the claim tests on the six claims
in `samples/`; for the full accuracy check, run the evals locally on the whole claims pack.

### Versions and going back

Each successful deployment gets the next number (`v1.0.1`, `v1.0.2`, ...), a Git tag and a GitHub release that links to its Vercel
deployment. `/health` and the page header show the version that is live. A failed deployment gets no release. For a bigger step, publish a release such as
`v1.1.0` by hand; the next deployment continues from it.

Vercel keeps earlier deployments; only the one marked *Current* serves the public address. To go back, open the release and run the
`vercel rollback <url>` command in it (or use **Instant Rollback** in Vercel). A rollback restores the app, not the database. After a rollback,
Vercel may stop pointing the public address at new deployments until you promote one: `vercel promote <url>`.

GitHub is the source of truth: a run overwrites the same variable in Vercel. Deleting a secret in GitHub does not delete it in Vercel.

## How a claim runs

`POST /api/eval/claims` downloads the files, stores them in the database and queues the claim, then returns the `status_url`.
Each `GET` of the status URL leases the oldest runnable claims and processes them before answering (it starts no new claim after
`DRIVE_BUDGET_S`, default 20 s; a claim already started always finishes, up to the 300 s function limit). Leases last 330 s, so a request that is killed hands its claim to the next poll. Several polls at once are safe: each job is leased exactly once.

If nobody polls, nothing runs. For unattended processing add a Vercel Cron job (Pro plan allows every minute) that GETs `/api/work`.

## Limits to know

- **Request size**: Vercel caps a request at 4.5 MB. The pages send larger files in pieces (`PUT /api/uploads/{id}/{n}`, then the ids in the `big` form field); large downloads are streamed. The hook is unaffected (it passes URLs).
- **Starting work**: a new claim calls `/api/work` on the production address, so it runs even if nobody is watching; that request takes the next claims and hands over to a new one after about 20 s. A daily cron is the safety net (the free plan allows one run a day).
- **Word / Excel files**: `.docx`, `.xlsx` and `.txt` are converted by `app/office.py` (text, tables, pasted pictures; the layout is not kept). Older formats and files in Hindi are politely refused: send a PDF or a photo.
- **Re-reads**: when a bill's lines disagree with its printed total, the same independent re-read runs with Azure on a cropped line (two extra calls) instead of the local OpenCV path.
- **Accuracy**: the 20/20 gold result was measured with local Tesseract. With Azure it must be re-measured: set the three Azure/OCR variables and run `python evals/run_evals.py --pack <claims pack>`.
- **Data residency**: the live demo reads documents in Azure Central India but runs and stores claims in **Singapore** (Vercel `sin1`, Neon `ap-southeast-1`). To keep claim data in India, use a Postgres in Mumbai and set `regions` to `bom1`. The LLM is separate: Groq processes text in the US, so use it for sample claims only and point `LLM_BASE_URL` at an in-region endpoint before real ones.

## Public address

| What | Address |
|---|---|
| Officer workbench | `https://starr-claims-copilot-gray.vercel.app/` |
| Claimant chat | `https://starr-claims-copilot-gray.vercel.app/chat` |
| Health and version | `https://starr-claims-copilot-gray.vercel.app/health` |
| Test hook (when `ENABLE_EVAL_API=true`) | `https://starr-claims-copilot-gray.vercel.app/api/eval/claims` |

Vercel added `-gray` because `starr-claims-copilot.vercel.app` belongs to someone else. To use another name: Vercel > project > Settings > Domains > Add,
with a free `*.vercel.app` name or a domain you own (then add the DNS record Vercel shows). Set the GitHub variable
`PUBLIC_BASE_URL` to the new `https://` address and deploy. Without it the app uses the project's production domain. The
hook's `status_url` and `/health` `public_url` show the address in use.

## Clearing test data

GitHub > Actions > *Clear claims data* > Run workflow, and type every claim ID now on the site. It empties the claims, documents, chats and audit log in the live database. It changes nothing if the list is not exact, or if a claim has a decision or a legal hold.
