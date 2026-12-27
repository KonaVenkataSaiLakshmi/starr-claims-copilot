"""M7 rehearsal: a new claim type and a new co-pay rule ship as a new versioned rules file, with no code change."""
import shutil
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import yaml

from app.policy import load_policies
from app.rules import Member, adjudicate, load_config

ROOT = Path(__file__).resolve().parents[1]


def run(cfg, dx, network=None):
    pols = load_policies(ROOT / "policies")
    m = Member(plan="smart", sum_insured=D(500000), dob=date(1980, 1, 1), first_policy_start=date(2020, 1, 1), source="soap")
    return adjudicate(items=[{"label": "Surgery", "category": "surgeon", "amount": D(40000), "evidence": None}],
                      room={"type": "single", "rate": D(1000), "days": 1}, admission="2026-11-01", discharge="2026-11-02",
                      diagnosis=dx, procedure=None, printed_age=None, member=m, policies=pols, cfg=cfg, network=network)


def test_new_file_adds_claim_type_and_copay_without_touching_v1(tmp_path):
    shutil.copy(ROOT / "rules/2026-12-22.v1.yaml", tmp_path / "2026-12-22.v1.yaml")
    v1 = load_config(tmp_path)
    new = yaml.safe_load((tmp_path / "2026-12-22.v1.yaml").read_text())
    new["version"] = "2026-12-23.v2"
    new["claim_types"].insert(-1, {"id": "maternity", "keywords": ["maternity", "caesarean", "delivery"], "specific_waiting": True})
    new["extra_copay_rules"] = [{"id": "maternity-copay", "clause": "CR-1", "pct": 15, "when": {"claim_type": "maternity"}}]
    (tmp_path / "2026-12-23.v2.yaml").write_text(yaml.safe_dump(new))

    v2 = load_config(tmp_path)
    assert v1["version"] == "2026-12-22.v1" and v2["version"] == "2026-12-23.v2"
    before, after = run(v1, "Caesarean delivery"), run(v2, "Caesarean delivery")
    assert before.claim_type == "inpatient" and after.claim_type == "maternity"
    assert after.payable == before.payable * D("0.85")
    assert any("CR-1" in l.clauses for l in after.lines) or any("CR-1" in r for l in after.lines for r in l.reasons)
    assert run(v2, "Dengue fever").payable == run(v1, "Dengue fever").payable          # nothing else moved
    assert load_config(tmp_path, "2026-12-22.v1")["version"] == "2026-12-22.v1"         # old version stays replayable


def test_copay_can_depend_on_the_network_hospital(tmp_path):
    cfg = load_config(ROOT / "rules", "v2026.1")
    plain = run(cfg, "Dengue fever", False)
    assert plain.payable == run(cfg, "Dengue fever", True).payable and any("not a network hospital" in t for t in plain.trace)     # no such rule yet
    new = {**cfg, "extra_copay_rules": [{"id": "non-network", "clause": "CR-2", "pct": 10, "when": {"network": False}}]}
    assert run(new, "Dengue fever", False).payable == plain.payable * D("0.9")
    assert run(new, "Dengue fever", True).payable == plain.payable
    assert "network_hospital" in run(new, "Dengue fever", None).missing_facts          # not told: a person finds out


def test_admission_date_selection(tmp_path):
    from app.rules import load_all_configs, pick_config
    shutil.copy(ROOT / "rules/2026-12-22.v1.yaml", tmp_path / "2026-12-22.v1.yaml")
    v2 = yaml.safe_load((tmp_path / "2026-12-22.v1.yaml").read_text())
    v2.update(version="2026-12-23.v2", effective_from="2026-12-23")
    (tmp_path / "2026-12-23.v2.yaml").write_text(yaml.safe_dump(v2))
    cfgs = load_all_configs(tmp_path)
    assert pick_config(cfgs, cfgs[-1], "2026-11-01", "admission_date")["version"] == "2026-12-22.v1"
    assert pick_config(cfgs, cfgs[-1], "2026-12-24", "admission_date")["version"] == "2026-12-23.v2"
    assert pick_config(cfgs, cfgs[-1], "2026-11-01", "latest")["version"] == "2026-12-23.v2"
