# Secrets and credentials

Nothing secret lives in the repository. The repo holds only variable names (`.env.example`, blank).

| Where | How |
|---|---|
| Local run | copy `.env.example` to `.env` (git-ignored) and fill in the values |
| Docker Compose | the same `.env`; compose refuses to start if `POSTGRES_PASSWORD`, `MINIO_ROOT_USER` or `MINIO_ROOT_PASSWORD` is empty |
| Hosted (Render, Vercel, Fly, AKS...) | set each variable in the host's secret/environment settings; changes need a redeploy |
| Kubernetes | a `Secret` mounted as environment variables |

Variables: `SOAP_URL`, `SOAP_USER`, `SOAP_PASSWORD`, `LLM_PROVIDER=anthropic`, `LLM_API_KEY`, `OFFICER_TOKEN`, `DATABASE_URL` (carries the DB host, user, password and name; for Compose, `POSTGRES_USER`/`POSTGRES_PASSWORD`/`POSTGRES_DB` build it), `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `KAFKA_API_KEY`, `KAFKA_API_SECRET`.

`GET /health` shows `secrets_set` (true/false per secret, never a value). `tests/test_no_secrets.py` fails the build if a known credential or key-shaped string is committed.
If a secret is ever committed, rotate it; deleting the file does not remove it from git history.
