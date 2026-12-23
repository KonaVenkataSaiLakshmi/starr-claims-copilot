"""Traceability gate: every requirement in the brief points at evidence that exists and meets its bar.
Run `python evals/run_evals.py` and `python evals/stress.py` first so the reports are current (CI does)."""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REP = ROOT / "evals" / "reports"


def _doc(name: str) -> str:
    return (ROOT / "docs" / name).read_text()


def test_M1_plan_covers_pilot_metrics_risks_residency():
    t = _doc("ROLLOUT.md").lower()
    for need in ("5 officers", "success metrics", "risks", "residency"):
        assert need in t, need


@pytest.mark.skipif(not (REP / "latest.json").exists(), reason="run evals first")
def test_M2_M3_M4_G1_gold_metrics():
    g = json.loads((REP / "latest.json").read_text())["summary"]
    assert g["field_f1_micro"] >= 0.98 and g["decision_accuracy"] >= 0.95                   # M2 field accuracy, M3 decisions
    assert g["payable_abs_error_inr"]["exact_rate"] >= 0.95                                  # M3 payable amount
    assert g["fraud_flags"]["recall"] >= 0.95 and g["fraud_flags"]["precision"] >= 0.95      # M4 on the gold set
    for k in ("cost_inr_per_claim", "latency_s_per_step", "field_accuracy", "payable_abs_error_inr", "decision_confusion"):
        assert k in g                                                                        # G1: every metric the brief names is reported


@pytest.mark.skipif(not (REP / "stress.json").exists(), reason="run stress eval first")
def test_M4_every_fraud_type_is_exercised_by_planted_cases():
    s = json.loads((REP / "stress.json").read_text())
    assert s["passed"] == s["claims"]
    planted = {r["group"] for r in s["results"]}
    assert {"duplicate_bill", "total_mismatch", "name_mismatch", "age_mismatch", "impossible_dates"} <= planted
    assert all(v[0] == v[1] for k, v in s["groups"].items())                                 # robustness to blur/rotation/jpeg/noise too


def test_M3_rejections_are_measured_and_limits_are_not_overstepped():
    """The labelled claims hold no rejection, so evals/reject.py measures it."""
    r = json.loads((REP / "reject.json").read_text())
    assert r["passed"] == r["cases"] and sum(r["confusion"]["reject"].values()) >= 8
    assert {x["clause"] for x in r["results"]} == {"3.1", "3.2", "5.2", None}                 # every rule that rejects, and cases that must not be rejected


def test_M5_M6_M7_G2_endpoints_and_modules_exist():
    from app.main import create_app
    from app.config import Settings
    import os, tempfile
    os.environ["DATA_DIR"] = tempfile.mkdtemp()
    paths = {r.path for r in create_app(Settings()).routes}
    for p in ("/api/claims", "/api/claims/{claim_id}/decision", "/api/claims/{claim_id}/pages/{idx}/image", "/api/claims/{claim_id}/push",
              "/api/core/reconcile", "/api/metrics", "/api/audit/verify", "/api/claims/{claim_id}/report", "/api/assistant", "/api/intake/start", "/api/live"):
        assert p in paths, p
    assert any((ROOT / "rules").glob("*.yaml")) and (ROOT / "docs" / "CHANGE_REQUESTS.md").exists() and (ROOT / "CHANGELOG.md").exists()   # M7 machinery


def test_traceability_doc_lists_every_requirement():
    t = _doc("REQUIREMENTS.md")
    for rid in ("M1", "M2", "M3", "M4", "M5", "M6", "M7", "G1", "G2"):
        assert re.search(rf"\|\s*{rid}\b", t), rid
