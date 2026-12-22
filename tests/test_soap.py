import json
import time

import pytest
import socket
import threading

import uvicorn

from app import mock_core
from app.db import Repo
from app.soap import CoreClient, CoreError, decision_request_id, push_decision, reconcile_pending


@pytest.fixture(scope="module")
def server():
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(mock_core.app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(5)


@pytest.fixture()
def core(tmp_path, server):
    mock_core.STATE.update({"sessions": {}, "requests": {}, "claims": {}, "calls": 0, "ttl": 600, "latency": "0", "busy_every": 0,
                            "drop_next_submit_response": False,
                            "members": {"P1": {"Plan": "Starr Smart Health", "SumInsured": 500000, "DateOfBirth": "1980-01-01", "FirstPolicyStartDate": "2020-01-01"}}})
    cl = CoreClient(server, "tester", "x", sleep=lambda s: None)
    return cl, Repo(tmp_path / "t.db")


def test_member_lookup(core):
    cl, _ = core
    m = cl.get_member("P1")
    assert m.plan == "Starr Smart Health" and str(m.sum_insured) == "500000" and m.first_policy_start.year == 2020


def test_unknown_policy_is_a_clean_error(core):
    cl, _ = core
    with pytest.raises(CoreError) as e:
        cl.get_member("NOPE")
    assert e.value.code == "POLICY_NOT_FOUND"


def test_expired_session_is_renewed_transparently(core):
    cl, _ = core
    cl.get_member("P1")
    mock_core.STATE["sessions"].clear()                   # server forgets us mid-flight
    assert cl.get_member("P1").plan
    assert cl.stats["logins"] == 2


def test_transient_busy_is_retried(core):
    cl, _ = core
    mock_core.STATE["busy_every"] = 2
    for _ in range(4):
        cl.get_member("P1")
    assert cl.stats["retries"] >= 1


def test_push_is_idempotent(core):
    cl, repo = core
    a = push_decision(repo, cl, "C1", "partial", 1000, "ok")
    b = push_decision(repo, cl, "C1", "partial", 1000, "reworded remark")
    assert a["state"] == b["state"] == "confirmed" and b.get("replayed")
    assert len(mock_core.STATE["requests"]) == 1


def test_lost_response_is_retried_with_same_request_id(core):
    cl, repo = core
    mock_core.STATE["drop_next_submit_response"] = True
    out = push_decision(repo, cl, "C9", "approve", 100, "x")       # in-call retry reuses the RequestId
    assert out["state"] == "confirmed" and len(mock_core.STATE["requests"]) == 1


def test_lost_response_reconciles_instead_of_double_paying(core):
    cl, repo = core
    cl.max_attempts = 1                                            # no in-call retry: the caller never learns the outcome
    mock_core.STATE["drop_next_submit_response"] = True
    with pytest.raises(CoreError):
        push_decision(repo, cl, "C2", "approve", 5000, "x")
    out = push_decision(repo, cl, "C2", "approve", 5000, "x")      # retry: asks the core first
    assert out["state"] == "confirmed" and out.get("reconciled")
    assert len(mock_core.STATE["requests"]) == 1


def test_override_is_a_new_instruction(core):
    cl, repo = core
    push_decision(repo, cl, "C3", "approve", 5000, "x", revision=0)
    push_decision(repo, cl, "C3", "reject", 0, "reversal", revision=1)
    assert len(mock_core.STATE["requests"]) == 2
    assert decision_request_id("C3", "approve", 5000, 0) != decision_request_id("C3", "approve", 5000, 1)


def test_reconcile_pending_settles_uncertain_rows(core):
    cl, repo = core
    cl.max_attempts = 1
    mock_core.STATE["drop_next_submit_response"] = True
    with pytest.raises(CoreError):
        push_decision(repo, cl, "C4", "approve", 700, "x")
    res = reconcile_pending(repo, cl)
    assert res and res[0]["state"] == "confirmed"


def test_audit_chain_detects_tampering(tmp_path):
    repo = Repo(tmp_path / "a.db")
    for i in range(5):
        repo.audit("C", "me", f"evt{i}", {"i": i})
    assert repo.verify_audit() == (True, None)
    repo._x("UPDATE audit SET detail=? WHERE seq=3", (json.dumps({"i": 99}),))
    ok, bad = repo.verify_audit()
    assert not ok and bad == 3


def test_contract_matches_documented_sandbox():
    from app.soap import Contract
    c = Contract()
    assert c.paths[0] == "/core" and c.ns == "http://starrhealth.example/core/v1"
    assert c.session_max_calls < 25 and c.session_ttl_s < 300      # sandbox: 5 minutes or 25 calls
