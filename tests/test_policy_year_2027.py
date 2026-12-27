"""The change request (M7): rules by admission date, day care claims, the co-pay outside the network, and bills that must add up."""
import sys
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
import yaml

from app import reconcile
from app.config import Settings
from app.policy import load_policies
from app.rules import Adjudication, Member, adjudicate, decide, detect_care, load_all_configs, load_config, pick_config, why_a_person

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "evals"))
from change_request import CASES, run_case, score  # noqa: E402

RULES, POLICIES = load_all_configs(ROOT / "rules"), load_policies(ROOT / "policies")
OLD, NEW = load_config(ROOT / "rules", "v2026.1"), load_config(ROOT / "rules", "v2027.1")


def pay(cfg, items, plan="smart", age=45, network=True, care=("inpatient", ""), room=(5000, 1), dx="Dengue fever"):
    m = Member(plan=plan, sum_insured=D(500000), dob=date(2027 - age, 1, 1), first_policy_start=date(2015, 1, 1), source="soap")
    return adjudicate(items=[{"label": c, "category": c, "amount": D(a)} for c, a in items], room={"type": "normal", "rate": D(room[0]), "days": room[1]}, admission="2027-01-15",
                      discharge="2027-01-16", diagnosis=dx, procedure=None, printed_age=None, member=m, policies=POLICIES, cfg=cfg, network=network, care=care)


# ---------------------------------------------------------------- which rules
@pytest.mark.parametrize("admitted,version", [("2026-10-04", "v2026.1"), ("2026-12-31", "v2026.1"), ("2027-01-01", "v2027.1"), ("2028-05-05", "v2027.1")])
def test_the_admission_date_picks_the_rules(admitted, version):
    assert pick_config(RULES, RULES[0], admitted, "admission_date")["version"] == version


def test_no_date_means_the_rules_of_today_and_a_pin_beats_the_date():
    assert pick_config(RULES, RULES[0], None, "admission_date")["version"] == pick_config(RULES, RULES[0], date.today().isoformat(), "admission_date")["version"]
    assert Settings(rules_version="latest", rules_selection="admission_date").rule_mode == "admission_date"
    pinned = Settings(rules_version="v2026.1", rules_selection="admission_date")
    assert pick_config(RULES, OLD, "2027-06-01", pinned.rule_mode)["version"] == "v2026.1"


def test_2026_amounts_are_those_of_the_version_before():
    v3 = load_config(ROOT / "rules", "2026-12-23.v3")
    for plan, age, network in (("smart", 45, None), ("smart", 65, False), ("senior", 70, False), ("family", 30, True)):
        items = [("room_rent", 8000), ("surgeon", 20000), ("pharmacy", 5000), ("gloves", 500)]
        a, b = (pay(c, items, plan, age, network, ("daycare", "x"), (8000, 1)) for c in (v3, OLD))
        assert (a.payable, a.trace, a.missing_facts) == (b.payable, b.trace, b.missing_facts)


# ---------------------------------------------------------------- day care
@pytest.mark.parametrize("text,stay,want", [
    ("Admitted for day care chemotherapy", ("2027-01-10", "2027-01-11"), "daycare"), ("DAY-CARE procedure", ("2027-01-10", "2027-01-11"), "daycare"),
    ("Daycare ward", ("2027-01-10", "2027-01-11"), "daycare"), ("day\ncare surgery", ("2027-01-10", "2027-01-11"), "daycare"),
    ("Recovered well", ("2027-01-10", "2027-01-10"), "daycare"), ("Recovered well", ("2027-01-10", "2027-01-11"), "inpatient"),
    ("Not a day care case", ("2027-01-10", "2027-01-12"), "inpatient"), ("Sunrise Day Care Centre", ("2027-01-10", "2027-01-15"), "inpatient"),
    ("Sunrise Day Care Centre. Day care lithotripsy", ("2027-01-10", "2027-01-11"), "daycare"),
    ("Converted from day care to inpatient", ("2027-01-10", "2027-01-13"), "inpatient"),
    ("Take care day and night", ("2027-01-10", "2027-01-11"), "inpatient"), ("", (None, None), "inpatient")])
def test_day_care_or_inpatient(text, stay, want):
    for cfg in (OLD, NEW):
        assert detect_care(cfg, text, *stay)[0] == want


def test_day_care_lifts_the_room_limit_only():
    items = [("room_rent", 10000), ("surgeon", 20000), ("gloves", 500)]
    a = pay(NEW, items, care=("daycare", "same day"), room=(10000, 1))
    assert a.payable == D(30000) and a.waived == ["4.1", "4.2"] and set(a.clauses) == {"5.1", "CR-1"}
    assert pay(NEW, items, room=(10000, 1)).payable == D(15000) == pay(OLD, items, care=("daycare", "same day"), room=(10000, 1)).payable
    assert "day care" in decide(a, [], NEW, D(30500))[1]


def test_day_care_with_a_long_stay_is_not_decided_automatically():
    a = pay(NEW, [("pharmacy", 1000)], care=("daycare", "x"))
    ask = lambda n: why_a_person("approve", a, NEW, billed=D(1000), review={"status": "done", "notes": [], "clauses": []}, assisted=[], member_source="soap", latin=True, flags=[], nights=n)
    assert ask(1) == [] and "4 nights" in ask(4)[0]


# ---------------------------------------------------------------- co-pay
@pytest.mark.parametrize("plan,age,network,want", [("smart", 45, True, 50000), ("smart", 45, False, 42500), ("smart", 65, True, 45000), ("smart", 65, False, 37500),
                                                   ("family", 45, False, 42500), ("senior", 70, True, 40000), ("senior", 70, False, 35000)])
def test_co_pays_are_added_and_limited_to_thirty_percent(plan, age, network, want):
    a = pay(NEW, [("pharmacy", 50000)], plan, age, network)
    assert a.payable == D(want) and sum(ln.payable for ln in a.lines) == a.payable and ("CR-2" in a.clauses) == (network is False)


def test_a_limited_co_pay_says_how_it_was_reached():
    a = pay(NEW, [("pharmacy", 50000)], "senior", 70, False)
    assert "Co-pay 30% (20% + 15% = 35%, limited to 30%) (clause 6.1 + CR-2)" in a.lines[0].reasons


def test_network_not_stated_is_asked_only_when_it_matters():
    assert decide(pay(NEW, [("pharmacy", 50000)], network=None), [], NEW, D(50000))[0] == "query"
    assert decide(pay(OLD, [("pharmacy", 50000)], network=None), [], OLD, D(50000))[0] == "approve"


def test_mistakes_in_the_new_settings_stop_the_start(tmp_path):
    good = yaml.safe_load((ROOT / "rules/v2027.1.yaml").read_text())
    for bad in ({**good, "max_copay_pct": 0}, {**good, "day_care": {"match": "x", "waives": ["4.1"]}}, {**good, "day_care": {"wavies": []}}):
        (tmp_path / "r.yaml").write_text(yaml.safe_dump(bad))
        with pytest.raises(ValueError):
            load_config(tmp_path)


# ---------------------------------------------------------------- do the numbers agree
def bill(lines, total, rate=None, days=None, index=0, mismatch=False):
    f = {k: NS(value=v) for k, v in (("room_rate", rate and D(rate)), ("room_days", days)) if v}
    return NS(index=index, items=[NS(label=c, category=c, amount=D(a)) for c, a in lines], printed_total=None if total is None else D(total), fields=f, total_mismatch=mismatch)


@pytest.mark.parametrize("b,ask", [
    (bill([("room_rent", 15000), ("pharmacy", 5000)], 20000, 5000, 3), []), (bill([("pharmacy", 5000)], None), ["bill_total"]),
    (bill([("pharmacy", 5000)], 6000, mismatch=True), []),                                         # one of the four signals already
    (bill([("room_rent", 25000)], 25000, 5000, 3), ["room_charge"]), (bill([("room_rent", 25000)], 25000), ["room_charge"])])
def test_what_does_not_add_up_is_asked(b, ask):
    assert reconcile.open_facts(reconcile.bills(NS(bills=[b], bill_conflicts=[]))) == ask


def test_day_care_needs_no_daily_rate_but_a_wrong_one_is_still_asked():
    rent = [("room_rent", 9000)]
    check = lambda b: reconcile.open_facts(reconcile.bills(NS(bills=[b], bill_conflicts=[]), room_limit=False))
    assert check(bill(rent, 9000)) == [] and check(bill(rent, 9000, 5000, 1)) == ["room_charge"]


def test_two_rooms_and_two_versions_of_a_bill_are_asked():
    a, b = bill([("room_rent", 5000)], 5000, 5000, 1), bill([("room_rent", 9000)], 9000, 9000, 1, index=3)
    assert reconcile.open_facts(reconcile.bills(NS(bills=[a, b], bill_conflicts=[]))) == ["room_charge"]
    assert reconcile.open_facts(reconcile.bills(NS(bills=[a], bill_conflicts=[(a, b)]))) == ["bill_copies"]


def test_the_calculation_is_checked_against_itself():
    a = pay(NEW, [("pharmacy", 50000), ("gloves", 100)], "senior", 70, False)
    assert reconcile.open_facts(reconcile.ledger(a, D(50100))) == [] and reconcile.open_facts(reconcile.ledger(a, D(60000))) == ["calculation"]
    a.lines[0].payable += 5
    assert reconcile.open_facts(reconcile.ledger(a, D(50100))) == ["calculation"]
    unknown = Adjudication(None, "inpatient", D(5), D(0), a.lines, [], [], missing_facts=["plan"])
    assert reconcile.ledger(unknown, D(5)) == []                                                    # nothing was calculated


# ---------------------------------------------------------------- the whole pipeline, with real OCR of drawn pages
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_the_case_through_the_pipeline(case, tmp_path):
    out = score(case, run_case(case, tmp_path))
    assert out["ok"], out
    assert out["got"]["rules_version"] == case.want[3]
