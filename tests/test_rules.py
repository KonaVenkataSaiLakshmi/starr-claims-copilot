from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from app.policy import load_policies
from app.rules import Member, adjudicate, decide, load_config

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def env():
    return load_policies(ROOT / "policies"), load_config(ROOT / "rules", "v2026.1")


def item(label, cat, amt):
    return {"label": label, "category": cat, "amount": D(str(amt)), "evidence": None}


def run(env, items, plan="smart", si=500000, dob=date(1980, 1, 1), room=(5000, 3), dx="Dengue fever", proc=None, adm="2026-11-01", dis="2026-11-04"):
    pols, cfg = env
    m = Member(plan=plan, sum_insured=D(si), dob=dob, first_policy_start=date(2020, 1, 1), source="soap")
    return adjudicate(items=items, room={"type": "single", "rate": D(room[0]), "days": room[1]}, admission=adm, discharge=dis,
                      diagnosis=dx, procedure=proc, printed_age=None, member=m, policies=pols, cfg=cfg), cfg


def test_plain_claim_pays_in_full(env):
    adj, _ = run(env, [item("Room", "room_rent", 15000), item("Medicines", "medicines", 5000)])
    assert adj.payable == D(20000) and adj.reject_reason is None


def test_room_rent_cap_and_proportionate_deduction(env):
    # smart: normal room limit 1% of SI = 5000/day. Charged 7000/day -> room paid 5000*5, doctor visits scaled by 5000/7000
    adj, _ = run(env, [item("Room", "room_rent", 35000), item("Doctor visit", "doctor_visit", 7000)], room=(7000, 5))
    by = {l.label: l for l in adj.lines}
    assert by["Room"].payable == D(25000)
    assert by["Doctor visit"].payable == D(5000)
    assert "4.1" in by["Room"].clauses and "4.2" in by["Doctor visit"].clauses


def test_non_payables_removed(env):
    adj, _ = run(env, [item("Room", "room_rent", 15000), item("Admission kit", "admission_kit", 400)])
    assert adj.payable == D(15000)
    assert any("5.1" in l.clauses for l in adj.lines)


def test_copay_for_senior_member(env):
    adj, _ = run(env, [item("Room", "room_rent", 9000)], plan="smart", dob=date(1950, 1, 1), room=(3000, 3))
    assert adj.payable == D(8100)                       # 10% co-pay, clause 6.1


def test_cataract_sublimit(env):
    adj, _ = run(env, [item("Surgery", "surgeon", 70000)], dx="Cataract", proc="Cataract surgery", room=(1000, 1))
    assert adj.payable <= D(40000)


def test_sum_insured_ceiling(env):
    adj, _ = run(env, [item("Surgery", "surgeon", 90000)], si=50000, room=(500, 1))
    assert adj.payable == D(50000)


def test_initial_waiting_period_rejects(env):
    pols, cfg = env
    m = Member(plan="smart", sum_insured=D(500000), dob=date(1980, 1, 1), first_policy_start=date(2026, 10, 20), source="soap")
    adj = adjudicate(items=[item("Room", "room_rent", 15000)], room={"type": "single", "rate": D(5000), "days": 3},
                     admission="2026-11-01", discharge="2026-11-04", diagnosis="Dengue fever", procedure=None, printed_age=None,
                     member=m, policies=pols, cfg=cfg)
    assert adj.reject_reason and adj.reject_clause == "3.1"


def test_missing_member_facts_means_query_not_guess(env):
    pols, cfg = env
    adj = adjudicate(items=[item("Room", "room_rent", 15000)], room={"type": "single", "rate": D(5000), "days": 3},
                     admission="2026-11-01", discharge="2026-11-04", diagnosis="Dengue fever", procedure=None, printed_age=None,
                     member=Member(source="none", missing=["plan"]), policies=pols, cfg=cfg)
    decision, _ = decide(adj, [], cfg, adj.billed)
    assert decision == "query"


def test_fraud_flag_forces_query(env):
    adj, cfg = run(env, [item("Room", "room_rent", 15000)])
    assert decide(adj, ["duplicate_bill"], cfg, adj.billed)[0] == "query"
    assert decide(adj, [], cfg, adj.billed)[0] == "approve"


def test_rules_are_versioned_files():
    cfg = load_config(ROOT / "rules", "v2026.1")
    assert cfg["version"] == "v2026.1" and load_config(ROOT / "rules")["version"] == "v2027.1" and "extra_copay_rules" in cfg
