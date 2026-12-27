import os
import re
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
    assert (r["claim_type"], r["rules_version"], r["decision"], r["payable_amount"]) == ("inpatient", "v2026.1", "approve", 35700)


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
    assert client.post("/api/claims/CLM032/decision", json={"action": "approve"}, headers=h).status_code == 400   # a query needs a note
    assert client.post("/api/claims/CLM032/decision", json={"action": "override", "decision": "reject", "payable_amount": 0, "reason": "dup"}, headers=h).status_code == 400
    ok = client.post("/api/claims/CLM032/decision", headers=h, json={"action": "override", "decision": "reject", "payable_amount": 0, "reason": "Duplicate of CLM004, confirmed"})
    assert ok.status_code == 200 and ok.json()["overridden"]
    again = client.post("/api/claims/CLM032/decision", headers=h, json={"action": "override", "decision": "reject", "payable_amount": 0, "reason": "Duplicate of CLM004, confirmed"})
    assert again.status_code == 200 and again.json()["repeated"]                                             # pressed twice: recorded once
    assert sum(a["action"] == "officer.overridden" for a in client.get("/api/claims/CLM032").json()["audit"]) == 1
    assert client.get("/api/audit/verify").json()["intact"]
    assert client.get("/api/metrics").json()["officer_decided"] >= 1


def test_a_query_is_confirmed_with_a_note_and_a_second_officer_can_change_it(client):
    submit(client, "CLM008")
    url, one, three = "/api/claims/CLM008/decision", {"X-Officer": "Pilot officer 1"}, {"X-Officer": "Pilot officer 3"}
    rec = client.get("/api/claims/CLM008").json()
    ok = client.post(url, headers=one, json={"action": "approve", "reason": "Hospital must send a corrected bill"})
    assert ok.status_code == 200 and not ok.json()["overridden"]
    assert (ok.json()["final_decision"], ok.json()["final_payable"]) == ("query", rec["payable"])
    assert client.post(url, headers=three, json={"action": "override", "decision": "reject", "payable_amount": 0, "reason": "no"}).status_code == 400
    assert client.post(url, headers=three, json={"action": "override", "decision": "reject", "payable_amount": 0, "reason": "Bill was altered, confirmed by hospital"}).status_code == 200
    c = client.get("/api/claims/CLM008").json()
    assert (c["final_decision"], c["officer"]) == ("reject", "Pilot officer 3")
    last = [a for a in c["audit"] if a["action"].startswith("officer.")][-2:]
    assert [a["actor"] for a in last] == ["Pilot officer 1", "Pilot officer 3"]
    assert (last[1]["detail"]["previous_final"], last[1]["detail"]["previous_officer"]) == ("query", "Pilot officer 1")


def test_queue_page_and_static_caching(client):
    submit(client, "CLM004")
    d = client.get("/api/queue?view=all&q=clm004").json()
    assert d["total"] == 1 and d["rows"][0]["claim_id"] == "CLM004" and d["counts"]["all"] >= 1
    assert client.get("/api/queue?view=nope").status_code == 400
    link = re.search(r'/static/app\.js\?v=\w+', client.get("/").text).group()
    assert "immutable" in client.get(link).headers["cache-control"]
    assert "immutable" not in client.get("/static/app.js?v=old").headers.get("cache-control", "")


def test_copilot_is_grounded_and_what_if_uses_rules(client):
    submit(client, "CLM008")
    h = {"X-Officer": "Priya"}
    a = client.post("/api/claims/CLM008/chat", headers=h, json={"question": "what if the room was 4000 per day"}).json()
    assert a["intent"] == "what_if" and "rules engine" in a["answer"]
    b = client.post("/api/claims/CLM008/chat", headers=h, json={"question": "Why is this flagged?"}).json()
    assert b["intent"] == "fraud_why" and "total_mismatch" in b["answer"]


@pytest.mark.parametrize("question", ["why  this is rejected", "why was it denied", "reason for the decision?", "who approved this", "what is the decision", "can this be paid", "is it covered"])
def test_both_chats_answer_a_question_about_the_decision_from_the_record(client, question):
    submit(client, "CLM008")
    h = {"X-Officer": "Priya"}
    a = client.post("/api/claims/CLM008/chat", headers=h, json={"question": question}).json()
    sid = client.post("/api/assistant", headers=h, json={"text": "CLM008"}).json()["session_id"]
    b = client.post("/api/assistant", headers=h, json={"text": question, "session_id": sid}).json()
    assert a["intent"] == b["skill"] == "decision" and a["answer"] == b["answer"]
    assert a["answer"].startswith("CLM008") and "Why: " in a["answer"] and "total mismatch" in a["answer"] and "I don't know" not in a["answer"]


def test_analytics_and_evals_endpoints(client):
    submit(client, "CLM004")
    a = client.get("/api/analytics").json()
    assert a["claims"] >= 1 and a["billed"] >= a["payable"] > 0 and a["decisions"]
    assert sum(h["n"] for h in a["time_hist"]) >= 1
    e = client.get("/api/evals").json()
    assert set(e) == {"gold", "stress", "reject", "change_request"} and all(e.values())            # every report is in the repository


def test_retry_rules(client):
    submit(client, "CLM004")
    h = {"X-Officer": "Priya"}
    assert client.post("/api/claims/NOPE/retry", headers=h).status_code == 404
    assert client.post("/api/claims/CLM004/retry", headers=h).status_code == 200
    for _ in range(60):
        if client.get("/api/claims/CLM004").json()["status"] == "ready":
            break
        time.sleep(0.5)
