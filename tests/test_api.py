import os
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PACK = Path(os.getenv("CLAIMS_PACK", "/home/claude/work/pack"))
pytestmark = pytest.mark.skipif(not (PACK / "claims").exists(), reason="claims pack not available")


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    data = tmp_path_factory.mktemp("data")
    cache = Path(__file__).resolve().parents[1] / "data" / "ocr_cache"
    if cache.exists():
        shutil.copytree(cache, data / "ocr_cache")
    os.environ.update(DATA_DIR=str(data), ENABLE_EVAL_API="true", CORE_FALLBACK="assume_eligible", OFFICER_TOKEN="")
    from app.main import create_app
    from app.config import Settings
    with TestClient(create_app(Settings())) as c:
        c.data = data
        yield c


def submit(client, cid):
    import json
    idx = {x["claim_id"]: x for x in json.load(open(PACK / "claims_index.json"))}[cid]
    dest = client.data / "uploads" / cid
    dest.mkdir(parents=True, exist_ok=True)
    paths = []
    for f in idx["files"]:
        shutil.copy(PACK / "claims" / cid / f, dest / f)
        paths.append(str(dest / f))
    r = client.post("/api/eval/claims", json={"claim_id": cid, "policy_number": idx["policy_number"], "files": paths, "network": False})
    assert r.status_code == 200
    url = r.json()["status_url"]
    path = url[url.index("/api"):]
    for _ in range(120):
        s = client.get(path).json()
        if s["status"] in ("ready", "failed"):
            return s
        time.sleep(0.5)
    raise AssertionError("timeout")


def test_contract_shape(client):
    s = submit(client, "CLM004")
    assert s["status"] == "ready"
    r = s["result"]
    assert r["decision"] in ("approve", "partial", "reject", "query")
    assert set(r["fields"]) == {"patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"}
    assert isinstance(r["fraud_flags"], list) and isinstance(r["payable_amount"], (int, float))


def test_planted_duplicate_is_flagged(client):
    submit(client, "CLM004")
    s = submit(client, "CLM032")
    assert "duplicate_bill" in s["result"]["fraud_flags"] and s["result"]["decision"] == "query"


def test_tampered_total_is_flagged(client):
    assert "total_mismatch" in submit(client, "CLM008")["result"]["fraud_flags"]


def test_unknown_status_is_404_and_bad_ids_rejected(client):
    assert client.get("/api/eval/claims/NOPE/status").status_code == 404
    r = client.post("/api/eval/claims", json={"claim_id": "../x", "policy_number": "P", "files": ["http://a/b"], "network": True})
    assert r.status_code == 422


def test_ssrf_guard_blocks_private_hosts(client):
    r = client.post("/api/eval/claims", json={"claim_id": "SSRF1", "policy_number": "P", "files": ["http://127.0.0.1:1/x.pdf"], "network": True})
    assert r.status_code == 400


def test_officer_rules(client):
    submit(client, "CLM004")
    h = {"X-Officer": "Priya"}
    assert client.post("/api/claims/CLM004/decision", json={"action": "approve"}).status_code == 400          # no officer
    assert client.post("/api/claims/CLM032/decision", json={"action": "approve"}, headers=h).status_code == 400   # query can't be approved as-is
    assert client.post("/api/claims/CLM032/decision", json={"action": "override", "decision": "reject", "payable_amount": 0, "reason": "dup"}, headers=h).status_code == 400
    ok = client.post("/api/claims/CLM032/decision", headers=h, json={"action": "override", "decision": "reject", "payable_amount": 0, "reason": "Duplicate of CLM004, confirmed"})
    assert ok.status_code == 200 and ok.json()["overridden"]
    assert client.get("/api/audit/verify").json()["intact"]
    assert client.get("/api/metrics").json()["officer_decided"] >= 1


def test_copilot_is_grounded_and_what_if_uses_rules(client):
    submit(client, "CLM008")
    h = {"X-Officer": "Priya"}
    a = client.post("/api/claims/CLM008/chat", headers=h, json={"question": "what if the room was 4000 per day"}).json()
    assert a["intent"] == "what_if" and "rules engine" in a["answer"]
    b = client.post("/api/claims/CLM008/chat", headers=h, json={"question": "Why is this flagged?"}).json()
    assert b["intent"] == "fraud_why" and "total_mismatch" in b["answer"]


def test_analytics_and_evals_endpoints(client):
    submit(client, "CLM004")
    a = client.get("/api/analytics").json()
    assert a["claims"] >= 1 and a["billed"] >= a["payable"] > 0 and a["decisions"]
    assert sum(h["n"] for h in a["time_hist"]) >= 1
    e = client.get("/api/evals").json()
    assert set(e) == {"gold", "stress"}


def test_retry_rules(client):
    submit(client, "CLM004")
    h = {"X-Officer": "Priya"}
    assert client.post("/api/claims/NOPE/retry", headers=h).status_code == 404
    assert client.post("/api/claims/CLM004/retry", headers=h).status_code == 200
    for _ in range(60):
        if client.get("/api/claims/CLM004").json()["status"] == "ready":
            break
        time.sleep(0.5)
