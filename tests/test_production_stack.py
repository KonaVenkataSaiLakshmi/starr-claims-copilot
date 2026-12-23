"""End to end on the production stack: PostgreSQL + S3-compatible object storage (moto) + the real pipeline.
Covers originals/pages/analysis in the bucket, on-demand page re-render, legal hold and the retention purge."""
import json
import os
import shutil
import time
from pathlib import Path

import pytest

PG_URL = os.getenv("TEST_PG_URL", "")

PACK = Path(os.getenv("CLAIMS_PACK", "/home/claude/work/pack"))
pytestmark = [pytest.mark.skipif(not (PACK / "claims").exists(), reason="claims pack not available"),
              pytest.mark.skipif(not PG_URL, reason="set TEST_PG_URL")]


@pytest.fixture()
def stack(tmp_path, monkeypatch):
    moto = pytest.importorskip("moto")
    import boto3
    import psycopg
    from fastapi.testclient import TestClient
    schema = "e2e_" + str(time.time_ns())
    with psycopg.connect(PG_URL, autocommit=True) as admin, moto.mock_aws():
        admin.execute(f"CREATE SCHEMA {schema}")
        boto3.client("s3", region_name="ap-south-1").create_bucket(
            Bucket="starr", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
        for k, v in dict(DATA_DIR=str(tmp_path), ENABLE_EVAL_API="true", CORE_FALLBACK="assume_eligible", OFFICER_TOKEN="",
                         DATABASE_URL=f"{PG_URL}&options=-csearch_path%3D{schema}", BLOB_BACKEND="s3", S3_BUCKET="starr",
                         S3_REGION="ap-south-1", S3_ACCESS_KEY="x", S3_SECRET_KEY="y", S3_SSE="AES256").items():
            monkeypatch.setenv(k, v)
        from app.config import Settings
        from app.main import create_app
        with TestClient(create_app(Settings())) as c:
            c.data, c.s3 = tmp_path, boto3.client("s3", region_name="ap-south-1")
            yield c
        admin.execute(f"DROP SCHEMA {schema} CASCADE")


def keys(c, prefix):
    return [o["Key"] for o in c.s3.list_objects_v2(Bucket="starr", Prefix=prefix).get("Contents", [])]


def submit(c, cid):
    idx = {x["claim_id"]: x for x in json.load(open(PACK / "claims_index.json"))}[cid]
    dest = c.data / "uploads" / cid
    dest.mkdir(parents=True, exist_ok=True)
    paths = []
    for f in idx["files"]:
        shutil.copy(PACK / "claims" / cid / f, dest / f)
        paths.append(str(dest / f))
    url = c.post("/api/eval/claims", json={"claim_id": cid, "policy_number": idx["policy_number"], "files": paths, "network": False}).json()["status_url"]
    for _ in range(240):
        s = c.get(url[url.index("/api"):]).json()
        if s["status"] in ("ready", "failed"):
            return s
        time.sleep(0.5)


def test_full_lifecycle_on_postgres_and_s3(stack):
    c = stack
    import hashlib
    idx = {x["claim_id"]: x for x in json.load(open(PACK / "claims_index.json"))}["CLM004"]
    uniq = len({hashlib.sha256((PACK / "claims" / "CLM004" / f).read_bytes()).hexdigest() for f in idx["files"]})
    s = submit(c, "CLM004")
    assert s["status"] == "ready", s
    assert c.get("/health").json()["database"] == "postgresql"

    # what landed where: originals (content-addressed), JPEG pages, the analysis record. Nothing large is in the database.
    assert len(keys(c, "originals/")) == uniq and len(keys(c, "pages/")) >= uniq and keys(c, "analysis/") == ["analysis/CLM004.json.gz"]
    assert not (c.data / "uploads" / "CLM004").exists()                          # staging copy removed after ingest
    until = time.time() + 5                                                      # the worker tidies up just after the claim turns ready
    while list((c.data / "scratch").iterdir()) and time.time() < until:
        time.sleep(0.05)
    assert not list((c.data / "scratch").iterdir())                              # per-claim scratch removed

    # a page JPEG that expired (or was never written) is re-rendered from the original on demand
    for k in keys(c, "pages/"):
        c.s3.delete_object(Bucket="starr", Key=k)
    r = c.get("/api/claims/CLM004/pages/0/image")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content[:2] == b"\xff\xd8"
    assert len(keys(c, "pages/")) == 1                                            # ... and cached again

    # resubmitting the same files stores nothing new (content addressing)
    submit(c, "CLM004")
    assert len(keys(c, "originals/")) == uniq

    # officer decision, then retention 8 years later
    h = {"X-Officer": "Priya"}
    assert c.post("/api/claims/CLM004/decision", json={"action": "approve"}, headers=h).status_code == 200
    from app.retention import run_retention
    from app.config import Settings
    from app.pipeline import build_context
    ctx = build_context(Settings())
    future = time.time() + 8 * 365 * 86400

    assert c.post("/api/claims/CLM004/hold?on=true", headers=h).json()["legal_hold"] is True
    out = run_retention(ctx, now=future, dry_run=True)
    assert out["claims_purged"] == 0 and len(keys(c, "originals/")) == uniq          # a legal hold protects the originals
    c.post("/api/claims/CLM004/hold?on=false", headers=h)

    dry = run_retention(ctx, now=future, dry_run=True)
    assert dry["claims_purged"] == 1 and dry["originals_deleted"] == uniq and len(keys(c, "originals/")) == uniq   # dry run deletes nothing
    real = run_retention(ctx, now=future)
    assert real["claims_purged"] == 1 and keys(c, "originals/") == []
    assert real["derived_deleted"]["pages/"] >= 1 and keys(c, "pages/") == []          # derived cache expired by TTL too

    # the evidence record survives; the pages cannot be shown any more
    d = c.get("/api/claims/CLM004").json()
    assert d["purged"] and d["result"]["decision"] and d["analysis"]["pages"] and keys(c, "analysis/")
    for k in keys(c, "pages/"):
        c.s3.delete_object(Bucket="starr", Key=k)
    assert c.get("/api/claims/CLM004/pages/0/image").status_code == 410
    assert c.get("/api/audit/verify?full=true").json()["intact"]
    assert any(a["action"] == "retention.purged" for a in d["audit"])
