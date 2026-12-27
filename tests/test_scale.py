"""The production storage layer: the same contract on SQLite and PostgreSQL, concurrent leasing, indexed duplicate
lookups, SQL analytics, streaming audit verification, object-store backends and the retention policy."""
import json
import threading
import time
from pathlib import Path

import pytest

from app.db import Repo
from app.storage import BlobNotFound, LocalStore, S3Store, _check_key


@pytest.fixture()
def repo(db_target, tmp_path):
    r = Repo(db_target, LocalStore(tmp_path / "blobs"))
    yield r
    r.close()


def make_result(decision="partial", lane="standard", billed=10000, payable=8000, flags=(), clauses=("4.1",)):
    return {"decision": decision, "payable_amount": payable, "lane": lane, "fraud_flags": list(flags),
            "fields": {"patient_name": "A B", "total_billed": billed},
            "ledger": [{"label": "Room", "billed": billed, "payable": payable, "clauses": list(clauses)}]}


def finish(repo, cid, **kw):
    repo.enqueue(cid, "P1", [])
    repo.lease_next()
    repo.finish(cid, make_result(**kw), {"pages": []}, {"plan": "smart"}, [], "v1", {"cost": {"total_inr": 0.004}, "ocr_s": 0.5})


def test_claim_lifecycle_and_denormalised_columns(repo):
    finish(repo, "C1", flags=["total_mismatch"], lane="investigate", decision="query")
    r = repo.get_claim("C1")
    assert r["status"] == "ready" and r["lane"] == "investigate" and r["lane_rank"] == 0 and r["billed"] == 10000
    assert r["analysis_key"] == "analysis/C1.json.gz" and repo.get_analysis("C1") == {"pages": []}
    assert repo.flags_for(["C1"]) == {"C1": ["total_mismatch"]}
    assert "result" not in repo.list_claims()[0]                      # list queries never carry the JSON blobs


def test_work_view_orders_by_lane_and_decided_claims_leave_it(repo):
    finish(repo, "A", lane="fast_track", decision="approve")
    time.sleep(0.01)
    finish(repo, "B", lane="investigate", decision="query")
    repo.enqueue("Q", "P", [])                                          # in flight: shown first
    assert [r["claim_id"] for r in repo.list_claims(view="work")] == ["Q", "B", "A"]
    assert [r["claim_id"] for r in repo.list_claims(view="work", lane="fast_track")] == ["A"]
    repo.update("B", final_decision="reject", decided_at=time.time())
    assert [r["claim_id"] for r in repo.list_claims(view="work")] == ["Q", "A"]       # decided claims leave the open queue
    assert [r["claim_id"] for r in repo.list_claims(view="decided")] == ["B"]
    assert repo.count_view("work") == 2 and repo.count_view("decided") == 1
    assert len(repo.list_claims(limit=1, offset=1)) == 1 and repo.count_claims("ready") == 2


def test_each_job_is_leased_exactly_once_under_concurrency(repo):
    n = 120
    for i in range(n):
        repo.enqueue(f"Q{i:03d}", "P", [])
    got, lock = [], threading.Lock()

    def worker():
        while (row := repo.lease_next()):
            with lock:
                got.append(row["claim_id"])
    ts = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(got) == n and len(set(got)) == n


def test_expired_lease_is_taken_over_and_backoff_respected(repo):
    repo.enqueue("L1", "P", [])
    assert repo.lease_next(lease_s=-1)["claim_id"] == "L1"             # worker "died": lease already expired
    again = repo.lease_next()
    assert again["claim_id"] == "L1" and again["attempts"] == 2
    assert repo.retry_or_fail("L1", "boom", max_attempts=5) == "retry"
    assert repo.lease_next() is None                                    # backing off
    assert repo.retry_or_fail("L1", "boom", max_attempts=1) == "failed"


def test_duplicate_lookup_uses_keys_not_scans(repo):
    for cid, no in (("D1", "B-100"), ("D2", "B-200")):
        repo.enqueue(cid, "P", [])
        repo.register_bill(cid, {"bill_no": no, "hospital": "h", "patient": "p", "total": "500", "admission": "2026-01-01", "discharge": "2026-01-03"},
                           [f"hash-{cid}"])
    by_no = repo.other_bills("NEW", sig={"bill_no": "B-100"})
    by_page = repo.other_bills("NEW", page_hashes=["hash-D2", "zzz"])
    by_sig = repo.other_bills("NEW", sig={"admission": "2026-01-01", "discharge": "2026-01-03", "total": "500", "bill_no": ""})
    assert [o["claim_id"] for o in by_no] == ["D1"] and [o["claim_id"] for o in by_page] == ["D2"]
    assert {o["claim_id"] for o in by_sig} == {"D1", "D2"}
    assert repo.other_bills("D1", sig={"bill_no": "B-100"}) == []       # never matches itself
    assert repo.other_bills("NEW") == []


def test_sql_analytics_and_metrics(repo):
    finish(repo, "X1", flags=["duplicate_bill"], lane="investigate", decision="query", billed=1000, payable=1000, clauses=())
    finish(repo, "X2", decision="partial", billed=10000, payable=7000, clauses=("4.1", "4.2"))
    a = repo.analytics(0)
    assert a["totals"]["n"] == 2 and a["totals"]["billed"] == 11000 and a["decisions"] == {"query": 1, "partial": 1}
    assert a["flags"] == {"duplicate_bill": 1}
    assert {c["clause"]: c["amount"] for c in a["clauses"]} == {"4.1": 1500, "4.2": 1500}
    assert sum(h["n"] for h in a["time_hist"]) == 2 and len(a["timings_sample"]) == 2
    m = repo.metrics(0)
    assert m["by_status"] == {"ready": 2} and m["queue_depth"] == 0 and m["decided"] == 0


def test_audit_chain_streams_detects_tamper_and_checkpoints(repo):
    for i in range(12):
        repo.audit("C", "me", f"e{i}", {"i": i})
    assert repo.verify_audit(batch=5) == (True, None)
    cp = repo.audit_checkpoint()
    assert cp and cp["seq"] == 12
    repo.audit("C", "me", "after", {})
    assert repo.verify_audit(full=False) == (True, None)
    repo._x("UPDATE audit SET detail=? WHERE seq=3", (json.dumps({"i": 99}),))
    assert repo.verify_audit(full=True) == (False, 3)
    assert repo.verify_audit(full=False) == (True, None)               # incremental trusts checkpointed history; full catches it
    assert len(repo.audit_for("C")) == 13


def test_concurrent_audit_writers_keep_one_linear_chain(repo):
    def go(k):
        for i in range(15):
            repo.audit(f"C{k}", "w", "evt", {"i": i})
    ts = [threading.Thread(target=go, args=(k,)) for k in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert repo.verify_audit() == (True, None)
    assert repo._q("SELECT COUNT(*) AS n FROM audit")[0]["n"] == 90


def test_migrations_are_idempotent(db_target, tmp_path):
    Repo(db_target, LocalStore(tmp_path / "b")).close()
    r = Repo(db_target, LocalStore(tmp_path / "b"))
    assert [x["version"] for x in r._q("SELECT version FROM schema_version")] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]
    r.close()


# ----------------------------------------------------------------------------------- object stores
def contract(store):
    store.put_bytes("a/b.txt", b"hello")
    assert store.exists("a/b.txt") and store.get_bytes("a/b.txt") == b"hello"
    assert [k for k, _, _ in store.iter("a/")] == ["a/b.txt"]
    assert store.delete("a/b.txt") and not store.exists("a/b.txt")
    with pytest.raises(BlobNotFound):
        store.get_bytes("a/b.txt")


def test_local_store_contract_and_key_safety(tmp_path):
    contract(LocalStore(tmp_path))
    for bad in ("../x", "/abs", "a/../../x", ""):
        with pytest.raises(ValueError):
            _check_key(bad)


def test_s3_store_contract():
    moto = pytest.importorskip("moto")
    with moto.mock_aws():
        import boto3
        boto3.client("s3", region_name="ap-south-1").create_bucket(
            Bucket="starr", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
        contract(S3Store("starr", region="ap-south-1", access_key="x", secret_key="y", sse="AES256"))


def test_later_claim_waits_for_earlier_claim_on_same_policy(repo):
    repo.enqueue("E1", "STH1", [])
    time.sleep(0.01)
    repo.enqueue("L1", "STH1", [])
    repo.enqueue("O1", "STH2", [])
    assert repo.earlier_inflight("L1") and not repo.earlier_inflight("E1") and not repo.earlier_inflight("O1")
    job = repo.lease_next()
    assert job["claim_id"] == "E1"                       # oldest first, so the original always runs before its copy
    repo.defer("L1", 0) if False else None
    repo.finish("E1", make_result(), {"pages": []}, {"plan": "smart"}, [], "v1", {"cost": {"total_inr": 0.0}, "ocr_s": 0.1})
    assert not repo.earlier_inflight("L1")
    nxt = repo.lease_next()
    assert nxt["claim_id"] in ("L1", "O1")
    repo.defer(nxt["claim_id"], 0)
    row = repo.get_claim(nxt["claim_id"])
    assert row["status"] == "queued" and row["attempts"] == 0     # deferral costs no attempt


def test_registry_orders_by_arrival_not_by_indexing_time(repo):
    """Two copies arrive a moment apart; the original is indexed AFTER the copy arrived. The copy must still find it."""
    repo.enqueue("ORIG", "STH9", [])
    time.sleep(0.02)
    repo.enqueue("COPY", "STH9", [])
    time.sleep(0.02)
    sig = {"bill_no": "B-77", "hospital": "H", "patient": "P", "total": "5000", "admission": "2026-01-01", "discharge": "2026-01-03"}
    repo.register_bill("ORIG", sig, ["h1"])                       # indexed late (after COPY arrived)
    copy_arrival = repo.get_claim("COPY")["received_at"]
    assert [o["claim_id"] for o in repo.other_bills("COPY", before=copy_arrival, sig=sig, page_hashes=["h1"])] == ["ORIG"]
    orig_arrival = repo.get_claim("ORIG")["received_at"]
    repo.register_bill("COPY", sig, ["h1"])
    assert repo.other_bills("ORIG", before=orig_arrival, sig=sig, page_hashes=["h1"]) == []     # the original is never flagged by its copy


def test_two_people_can_open_the_statistics_at_once(db_target):
    """Found by the HTTP load test: rebuilding the same closed day twice at the same time failed with a duplicate key."""
    from concurrent.futures import ThreadPoolExecutor
    repo = Repo(db_target)
    with ThreadPoolExecutor(8) as pool:
        for f in [pool.submit(repo.rebuild_stats_day, "2026-12-01") for _ in range(40)]:
            f.result()
    repo.close()
