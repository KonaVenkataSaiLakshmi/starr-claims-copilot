"""What the model may do, and the switches in the rules file that control it. The pipeline is the real one; the model is a stand-in."""
import json
import re
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
import yaml

from app.config import Settings
from app.grounding import only_date
from app.llm import NoLLM, Usage, locate_fields
from app.pipeline import build_context, process_claim
from app.policy import load_policies
from app.rules import Adjudication, Member, adjudicate, decide, detect_claim_type, load_config, text_matches, why_a_person

ROOT = Path(__file__).resolve().parents[1]
CFG = load_config(ROOT / "rules", "v2026.1")


# ---------------------------------------------------------------- decisions
@pytest.mark.parametrize("text,want", [
    ("Renal calculus", "kidney_stones"), ("Calculus of left ureter", "kidney_stones"), ("PCNL", "kidney_stones"), ("Kidney stone", "kidney_stones"),
    ("Gallbladder calculus", "inpatient"), ("Common bile duct calculi", "inpatient"), ("Urinary bladder stone lithotripsy", "inpatient"),
    ("Right inguinal hernia repair", "inguinal_hernia"), ("Hernia repair", "inguinal_hernia"), ("Umbilical hernia repair", "inpatient"),
    ("Total knee replacement", "knee_replacement"), ("TKR left", "knee_replacement"), ("Replacement of right knee", "knee_replacement"),
    ("Total hip arthroplasty", "inpatient"), ("Hip arthroplasty, knee pain", "inpatient"), ("Phacoemulsification", "cataract"), ("TLH with BSO", "hysterectomy"), ("Dengue fever", "inpatient")])
def test_treatment_is_matched_to_the_right_waiting_period(text, want):
    assert detect_claim_type(CFG, text, None)["id"] == want


def test_accidents_and_exclusions_are_not_confused_with_illness():
    hit = lambda k, t: text_matches(CFG[k], t)
    assert hit("accident", "Fracture of femur") and hit("accident", "Head injury") and hit("accident", "Fracture with acute kidney injury")
    assert not hit("accident", "Acute kidney injury") and not hit("accident", "Cerebrovascular accident")
    assert hit("excluded", "Cosmetic surgery") and hit("excluded", "Self-inflicted wound") and not hit("excluded", "Non-cosmetic repair")


@pytest.mark.parametrize("rate,extra,want", [(5000, 0, "approve"), (5000, 500, "approve"), (5000, 9000, "partial"), (5200, 0, "partial")],
                         ids=["nothing cut", "small non-payable", "large non-payable", "room rent cut a little"])
def test_only_small_non_payables_can_still_be_approved(rate, extra, want):
    items = [{"label": n, "category": c, "amount": D(a), "evidence": None} for n, c, a in
             [("Room", "room_rent", rate * 2), ("Pharmacy", "pharmacy", 60000), ("Kit", "admission_kit", extra)] if a]
    adj = adjudicate(items=items, room={"type": "normal", "rate": D(rate), "days": 2}, admission="2026-11-01", discharge="2026-11-03", diagnosis="Dengue fever",
                     procedure=None, printed_age=None, cfg=CFG, policies=load_policies(ROOT / "policies"),
                     member=Member(plan="smart", sum_insured=D(500000), dob=date(1980, 1, 1), first_policy_start=date(2020, 1, 1), source="soap"))
    assert decide(adj, [], CFG, sum(i["amount"] for i in items))[0] == want


@pytest.mark.parametrize("change,word", [
    (lambda c: c["claim_types"][0].update(speciffic_waiting=True), "speciffic_waiting"), (lambda c: c["model"].update(can_approve=True), "can_approve"),
    (lambda c: c.update(extra_copay_rules=[{"id": "x", "pct": 5, "when": {"minimum_age": 60}}]), "minimum_age"),
    (lambda c: c.update(extra_copay_rules=[{"id": "x", "pct": 5, "when": {"claim_type": "daycare"}}]), "daycare"),
    (lambda c: c["claim_types"][0].update(match="cataract("), "cataract")])
def test_a_mistake_in_the_rules_file_stops_the_start(tmp_path, change, word):
    c = yaml.safe_load((ROOT / "rules/2026-12-23.v3.yaml").read_text())
    change(c)
    (tmp_path / "x.yaml").write_text(yaml.safe_dump(c))
    with pytest.raises(ValueError, match=word):
        load_config(tmp_path)


@pytest.mark.parametrize("change,word", [
    ({}, None), ({"decision": "partial"}, "partial"), ({"decision": "query"}, "checked first"), ({"flags": ["x"]}, "signal"), ({"assisted": ["diagnosis"]}, "find a value"),
    ({"latin": False}, "script"), ({"member_source": "id_card"}, "core"), ({"review": {"status": "unavailable", "notes": [], "clauses": []}}, "did not run"),
    ({"review": {"status": "done", "notes": ["n"], "clauses": []}}, "disagree"), ({"cap": 5000}, "limit"), ({"off": True}, "switched off")])
def test_the_officer_agent_only_decides_clean_claims(change, word):
    change = dict(change)
    cfg = {**CFG, "decision": {**CFG["decision"], "auto_decide_max_inr": change.pop("cap", None)}}
    if change.pop("off", False):
        cfg["decision"]["auto_decide"] = []
    args = {"billed": D(9000), "review": {"status": "done", "notes": [], "clauses": []}, "assisted": [], "member_source": "soap", "latin": True, "flags": []}
    why = why_a_person(change.pop("decision", "approve"), Adjudication("smart", "inpatient", D(9000), D(9000), [], [], []), cfg, **{**args, **change})
    assert why == [] if word is None else len(why) == 1 and word in why[0]


# ---------------------------------------------------------------- finding a value the parser missed
class Stand:
    """Answers the two questions the pipeline asks. `clauses` and `fields` are what it says."""
    name, model, inr_per_mtok, context_chars, startup_check = "stand-in", "stand-in", (0.0, 0.0), 12000, False

    def __init__(self, clauses=(), fields=None, fail=False):
        self.clauses, self.fields, self.fail, self.sent = list(clauses), fields or {}, fail, []

    def complete(self, system, user, max_tokens=600):
        self.sent.append(user)
        if self.fail:
            raise RuntimeError("model down")
        said = {c["id"] for c in self.clauses}                          # every other clause gets "not enough facts", so the review is complete
        rest = [clause(c, None) for c in re.findall(r"(?m)^Clause (\d+\.\d+):", user) if c not in said and c[0] in "3456"]
        return json.dumps(self.fields if user.startswith("Fields:") else {"clauses": self.clauses + rest}), Usage(10, 5)


PAGE = [{"page": 2, "type": "discharge", "text": "Date of Admission: 12/10/2026  Ward 4\nFinal Diagnosis - Dengue fever\nDate of Discharge: 14/10/2026"}]


@pytest.mark.parametrize("field,said,want", [
    ("admission_date", {"value": "2026-10-12", "page": 2, "quote": "Date of Admission: 12/10/2026"}, "2026-10-12"),
    ("admission_date", {"value": "2026-01-01", "page": 2, "quote": "Date of Admission: 12/10/2026"}, "2026-10-12"),          # the date comes from the quote
    ("admission_date", {"value": "2026-10-14", "page": 2, "quote": "Date of Discharge: 14/10/2026"}, None),                  # wrong label
    ("admission_date", {"value": "2026-10-12", "page": 1, "quote": "Date of Admission: 12/10/2026"}, None),                  # wrong page
    ("diagnosis", {"value": "Dengue fever", "page": 2, "quote": "Final Diagnosis - Dengue fever"}, "Dengue fever"),
    ("diagnosis", {"value": "Malaria", "page": 2, "quote": "Final Diagnosis - Dengue fever"}, None),
    ("diagnosis", {"value": "Malaria", "page": 2, "quote": "Final Diagnosis - Malaria"}, None),
    ("diagnosis", None, None)])
def test_a_missed_field_needs_a_quote_from_the_page(field, said, want):
    got, _ = locate_fields(Stand(fields={field: said}), [field], PAGE)
    assert (got.get(field) or {}).get("value") == want


def test_nothing_is_located_without_a_model():
    assert locate_fields(NoLLM(), ["diagnosis"], PAGE)[0] == {} and locate_fields(Stand(fail=True), ["diagnosis"], PAGE)[0] == {}


def test_only_date():
    assert only_date("Adm 3rd Oct 2026") == only_date("2026-10-03") == only_date("03.10.2026") == "2026-10-03"
    assert only_date("03/10/2026 to 05/10/2026") is None and only_date("31/02/2026") is None and only_date("none") is None


# ---------------------------------------------------------------- the whole pipeline
@pytest.fixture
def run(tmp_path, monkeypatch):
    import app.graph as graph
    real = graph.analyze_files

    def go(name, llm, blank=None, controls=None, start=None, keep=None, policy="STH2400222"):
        if start:                                                       # the policy core answered, as on the live site
            monkeypatch.setattr("app.pipeline.resolve_member", lambda *a: Member(plan="smart", sum_insured=D(500000), dob=date(1980, 1, 1), first_policy_start=start, source="soap"))
        rules = tmp_path / name / "rules"
        rules.mkdir(parents=True)
        c = yaml.safe_load((ROOT / "rules/2026-12-23.v3.yaml").read_text())
        c["model"].update(controls or {})
        (rules / "r.yaml").write_text(yaml.safe_dump(c))

        def analyse(*a, **k):
            ca = real(*a, **k)
            if blank:
                ca.fields[blank] = {"value": None, "ev": None}
            return ca

        monkeypatch.setattr(graph, "analyze_files", analyse)
        s = Settings(data_dir=tmp_path / name, scratch_dir=tmp_path / name / "s", blob_dir=tmp_path / name / "b", database_url="", blob_backend="local",
                     run_worker=False, soap_url="", core_fallback="assume_eligible", rules_dir=rules, ocr_engine="tesseract")
        s.ensure_dirs()
        ctx = build_context(s, llm=llm)
        files = [str(p) for p in sorted((ROOT / "samples/claims/CLM004").iterdir()) if p.suffix.lower() in (".pdf", ".jpg", ".jpeg", ".png")]
        if keep is not None:
            keep.append(ctx)
        ctx.repo.enqueue("C", policy, files, "new")
        process_claim(ctx, "C")
        row = ctx.repo.get_claim("C")
        return json.loads(row["result"]) | {"final": row["final_decision"], "by": row["officer"], "audit": [a["action"] for a in ctx.repo.audit_for("C")]}
    return go


def clause(c, applies, quote=""):
    return {"id": c, "applies": applies, "why": "As the wording says.", "quote": quote}


def test_the_model_reviews_an_approved_claim_and_can_only_slow_it_down(run):
    agree, base = Stand([clause("5.1", True, "documentation charges")]), run("none", NoLLM())
    a = run("agree", agree)
    assert (base["decision"], a["decision"], a["payable_amount"]) == ("approve", "approve", base["payable_amount"])
    assert a["clause_review"]["status"] == "done" and a["clause_review"]["notes"] == [] and a["lane"] == "fast_track"
    assert len(agree.sent) == 1 and not re.search(re.escape(a["fields"]["patient_name"]), agree.sent[0], re.I) and "STH2400222" not in agree.sent[0]
    assert a["final"] is None and "core" in a["person_needed"][0]                                    # demo ID-card data: a person decides
    d = run("differ", Stand([clause("5.2", True, "outside India are excluded")]))
    assert (d["decision"], d["payable_amount"], d["lane"]) == ("approve", base["payable_amount"], "standard") and "5.2" in d["clause_review"]["notes"][0]
    assert run("differ-off", Stand([clause("5.2", True, "outside India are excluded")]), controls={"disagreement_leaves_fast_track": False})["lane"] == "fast_track"
    down = run("down", Stand(fail=True))
    assert (down["decision"], down["lane"], down["clause_review"]["status"]) == ("approve", "standard", "pending")


@pytest.mark.parametrize("days,applies,final", [(3000, False, "approve"), (5, True, "reject"), (5, False, None)])
def test_a_review_the_model_could_not_do_is_finished_later_not_skipped(run, days, applies, final):
    from app.graph import finish_review

    seen, adm = [], date(2026, 10, 1)
    r = run("later", Stand(fail=True), start=adm - __import__("datetime").timedelta(days=days), keep=seen)
    ctx = seen[0]
    assert r["clause_review"]["status"] == "pending" and r["final"] is None and any("waiting for the AI model" in w for w in r["person_needed"])
    assert ctx.repo.reviews_waiting()[0] == 1 and not finish_review(ctx)                           # not due yet
    ctx.repo.review_later("C", -1)
    assert finish_review(ctx) and ctx.repo.reviews_waiting()[0] == 1                                # still down: kept for another time
    ctx.llm = Stand([clause("5.1", True, "documentation charges")] if days > 100 else [clause("3.1", applies, "within 30 days of the first policy start")])
    ctx.repo.review_later("C", -1)
    assert finish_review(ctx) and ctx.repo.reviews_waiting() == (0, None)
    row = ctx.repo.get_claim("C")
    res = json.loads(row["result"])
    assert res["clause_review"]["status"] == "done" and "review_input" not in res and (row["final_decision"], row["officer"]) == (final, "Officer agent" if final else None)
    assert bool(res["person_needed"]) == (final is None) and (res["decision"], res["payable_amount"]) == (r["decision"], r["payable_amount"])
    assert "clause_review.finished" in [a["action"] for a in ctx.repo.audit_for("C")]


def test_cover_time_from_the_policy_core_reaches_the_model(run):
    ok = Stand([clause("5.1", True, "documentation charges")])
    r = run("core", ok, start=date(2020, 1, 15))
    adm = date.fromisoformat(r["fields"]["admission_date"])
    assert r["decision"] == "approve" and r["clause_review"]["status"] == "done"
    assert f"days of cover before admission: {(adm - date(2020, 1, 15)).days}\n" in ok.sent[0] and "first policy start date: 2020-01-15" in ok.sent[0]
    assert (r["final"], r["by"], r["person_needed"]) == ("approve", "Officer agent", []) and r["audit"][-1] == "officer.auto_decided"
    unsure = run("unsure", Stand([clause("5.1", True, "documentation charges")]), start=date.fromordinal(adm.toordinal() - 5))
    assert (unsure["decision"], unsure["final"]) == ("reject", None) and "did not confirm" in unsure["person_needed"][0]
    late = run("new-policy", Stand([clause("3.1", True, "within 30 days of the first policy start")]), start=date.fromordinal(adm.toordinal() - 5))
    assert (late["decision"], late["payable_amount"], late["clause_review"]["notes"]) == ("reject", 0, [])
    assert late["final"] == "reject"


def test_a_field_the_model_found_is_used_and_marked_or_switched_off(run):
    text = {}
    seen = Stand([clause("5.1", True, "documentation charges")])
    assert run("lost", seen, blank="diagnosis")["decision"] == "query"                               # model says nothing: ask the officer
    page = seen.sent[0]
    line = next(ln for ln in page.splitlines() if "iagnos" in ln and not ln.startswith("Fields:"))
    text["diagnosis"] = {"value": re.split(r"[:;]\s*", line)[-1].strip(), "quote": line, "page": int(re.findall(r"\[page (\d+)\]", page[:page.index(line)])[-1])}
    ok = Stand([clause("5.1", True, "documentation charges")], text)
    r = run("found", ok, blank="diagnosis")
    assert (r["decision"], r["assisted_fields"], r["lane"]) == ("approve", ["diagnosis"], "standard")
    off = run("off", Stand([], text), blank="diagnosis", controls={"recover_missed_fields": False})
    assert (off["decision"], off["assisted_fields"]) == ("query", [])
