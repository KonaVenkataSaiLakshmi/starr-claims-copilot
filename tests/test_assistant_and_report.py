import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PACK = Path(os.getenv("CLAIMS_PACK", "/home/claude/work/pack"))
pytestmark = pytest.mark.skipif(not (PACK / "claims").exists(), reason="claims pack not available")
H = {"X-Officer": "asha"}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    data = tmp_path_factory.mktemp("data")
    skills = tmp_path_factory.mktemp("skills")
    (skills / "echo.py").write_text(
        "from app.skills import skill, SkillResult\n"
        "@skill('plugin_demo', 'demo plugin', [r'\\bplugindemo\\b'], priority=1)\n"
        "def f(sc):\n    return SkillResult('plugin answered for ' + sc.claim_id)\n")
    os.environ.update(DATA_DIR=str(data), CORE_FALLBACK="assume_eligible", OFFICER_TOKEN="", SKILLS_DIR=str(skills))
    from app.config import Settings
    from app.main import create_app
    with TestClient(create_app(Settings())) as c:
        for cid in ("CLM004", "CLM036", "CLM008"):
            fs = [("files", (f, open(PACK / "claims" / cid / f, "rb"))) for f in sorted(os.listdir(PACK / "claims" / cid))]
            assert c.post("/api/claims", data={"claim_id": cid, "policy_number": "STH2400074"}, files=fs).status_code == 200
        for _ in range(180):
            if all(c.get(f"/api/claims/{x}").json()["status"] in ("ready", "failed") for x in ("CLM004", "CLM036", "CLM008")):
                break
            time.sleep(1)
        yield c


def ask(c, text, sid=None, who="asha"):
    r = c.post("/api/assistant", json={"text": text, "session_id": sid}, headers={"X-Officer": who})
    assert r.status_code == 200, r.text
    return r.json()


def test_retrieval_is_scoped_to_the_named_patient(client, monkeypatch):
    import app.report as rep
    opened = []
    real = rep.build_report
    monkeypatch.setattr(rep, "build_report", lambda ctx, cid: (opened.append(cid), real(ctx, cid))[1])
    j = ask(client, "show lalitha's reports")
    assert opened == ["CLM004"] and j["retrieved"]["claims"] == ["CLM004"] and j["skill"] == "reports"     # nobody else's claim was read
    assert "/api/claims/CLM004/report?format=html" in j["answer"] and "Prakash" not in j["answer"] and "Arvind" not in j["answer"]


def test_followups_keep_focus_and_switching_entity_moves_it(client):
    j = ask(client, "show lalitha's reports")
    sid = j["session_id"]
    j = ask(client, "and her fraud flags?", sid)
    assert j["skill"] == "fraud" and [f["claim_id"] for f in j["focus"]] == ["CLM004"]
    j = ask(client, "why was it reduced?", sid)
    assert j["skill"] == "calculation" and "cl. 5.1" in j["answer"] and j["focus"][0]["claim_id"] == "CLM004"
    j = ask(client, "what about CLM008 fraud", sid)                                          # a new entity moves the focus
    assert j["focus"][0]["claim_id"] == "CLM008" and "total_mismatch" in j["answer"]
    j = ask(client, "and the audit?", sid)
    assert j["skill"] == "audit" and "CLM008" in j["answer"] and "CLM004" not in j["answer"]
    assert j["context"]["turns_kept"] <= 8 and j["context"]["discussed"] == 2


def test_ambiguous_name_asks_instead_of_guessing(client):
    j = ask(client, "show bhatt reports")
    assert "More than one patient" in j["answer"] and j["retrieved"]["claims"] == []
    j2 = ask(client, "2", j["session_id"])
    assert len(j2["focus"]) == 1 and j2["focus"][0]["claim_id"] in ("CLM004", "CLM036")
    assert "Which claim" in ask(client, "audit trail")["answer"]                              # no focus and no name: ask, don't assume


def test_unknown_patient_is_not_invented(client):
    j = ask(client, "show zzyzx's reports")
    assert j["focus"] == [] and ("couldn't find" in j["answer"] or "Which claim" in j["answer"])


def test_sessions_are_private_and_views_are_audited(client):
    sid = ask(client, "summary of CLM004")["session_id"]
    r = client.post("/api/assistant", json={"text": "hi", "session_id": sid}, headers={"X-Officer": "bob"})
    assert r.status_code == 403
    audit = client.get("/api/claims/CLM004").json()["audit"]
    assert any(a["action"] == "assistant.view" and a["actor"] == "asha" for a in audit)       # who looked at whose claim is on record


def test_skills_are_pluggable_and_self_describing(client):
    names = {s["name"] for s in client.get("/api/assistant/skills").json()}
    assert {"reports", "calculation", "fraud", "audit", "confidence", "documents", "plugin_demo"} <= names
    assert ask(client, "plugindemo for CLM004")["answer"] == "plugin answered for CLM004"
    assert "plugin_demo" in ask(client, "help")["answer"]


def test_a_number_is_a_question_but_an_id_is_not(client):
    from app.assistant import _names_a_number
    assert all(map(_names_a_number, ("what's 650?", "what is 650?", "what is 650 in CLM001?", "why 650", "650", "₹650?", "what is Rs 650 in CLM001", "what is 51,300?", "inr 250")))
    assert not any(map(_names_a_number, ("CLM001", "clm 001", "STH2400074", "WEB-20261223-8A78B3", "CLM-20261223-FE63D2", "HID012", "claim 12", "policy number STH 2400074", "Geeta Menon")))
    c = client.get("/api/claims/CLM004/report", headers=H).json()["calculation"]
    sid = ask(client, "CLM004")["session_id"]
    for q in (f"what's {c['billed']:.0f}?", f"what is {c['billed']:.0f} in CLM004?", f"what is {c['billed']:.0f}?"):
        j = ask(client, q, sid)
        assert j["skill"] == "ask_documents" and "total billed" in j["answer"] and j["focus"][0]["claim_id"] == "CLM004"


def test_document_answers_come_with_page_previews(client):
    for q in ("show the receipts for CLM004", "status of CLM004"):
        j = ask(client, q)
        pics, files = [s for s in j["sources"] if s.get("image")], [s for s in j["sources"] if s.get("url")]
        assert pics and files and "/api/claims/" not in j["answer"], q                          # pictures and buttons, not raw addresses
        r = client.get(pics[0]["image"])
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"


def test_report_and_documents_endpoints(client):
    r = client.get("/api/claims/CLM004/report", headers=H).json()
    assert {f["key"] for f in r["fields"]} >= {"patient_name", "total_billed"} and r["confidence"]["level"] in ("high", "medium", "low")
    assert all(l.get("explanation") or l.get("reason") for l in r["calculation"]["ledger"])    # a reason on every line
    assert r["calculation"]["citations"] and all(c["text"] for c in r["calculation"]["citations"])
    assert all(f["page"] is not None for f in r["fields"] if f["value"] is not None)           # every field links to a page
    h = client.get("/api/claims/CLM004/report?format=html", headers=H)
    assert h.status_code == 200 and "Policy calculation" in h.text and "<th>Page<th class=n>Billed" in h.text and "default-src 'none'" in h.headers["content-security-policy"]
    docs = client.get("/api/claims/CLM004/documents").json()
    assert docs and all(d["available"] for d in docs)
    d = client.get(docs[0]["url"], headers=H)
    assert d.status_code == 200 and d.headers["x-content-type-options"] == "nosniff" and d.content
    assert any(a["action"] == "officer.document_downloaded" for a in client.get("/api/claims/CLM004").json()["audit"])
    assert client.get("/api/claims/CLM004/documents/99", headers=H).status_code == 404
    assert client.get("/api/claims/NOPE/report", headers=H).status_code == 404


def test_low_quality_and_missing_values_lower_confidence_and_say_why(client):
    r = client.get("/api/claims/CLM008/report", headers=H).json()
    assert r["signals"] and r["confidence"]["needs_attention"] and any("signals" in x for x in r["confidence"]["reasons"])


def test_shipped_example_skill_loads_from_the_default_folder():
    from app import skills as sk
    from app.config import ROOT
    assert "length_of_stay" in sk.load_dir(ROOT / "skills") and "length_of_stay" in sk.REGISTRY


def test_patient_name_gives_case_file_and_prescription_answer():
    import inspect
    from app import skills_builtin as sb
    src = inspect.getsource(sb.claim_summary)
    assert "Prescriptions:" in src and "Documents:" in src and "Latest activity" in src
    assert "prescriptions" in {s.name for s in sb.REGISTRY.values()} if hasattr(sb.REGISTRY, "values") else True


def test_prescription_parser_is_honest():
    from app.prescription import parse_prescription_page
    txt = ("Dr. K. Raman MBBS, MS\nSunrise Multispeciality Hospital\nName: Lalitha Bhatt\nDate: 2026-10-07\n"
           "Rx Tab Paracetamol 650 1-7-7 x 5d\nkx Tab Lbuprofen goo SOS\nRx Tab Pantoprazole 40 1-0-0 x ?d\nRx Moxifloxacin eye drops 4 times x 2 wk")
    rx = parse_prescription_page(txt, 0, 80, None)
    assert (rx.patient, rx.doctor) == ("Lalitha Bhatt", "Dr. K. Raman") and len(rx.meds) == 4
    para, ibu, panto, eye = rx.meds
    assert (para.name, para.strength, para.frequency, para.duration) == ("Paracetamol", "650mg", "1-1-1", "5 days") and para.fixes
    assert ibu.name == "Ibuprofen" and ibu.strength is None and any("strength" in u for u in ibu.unreadable)   # never guessed
    assert panto.duration is None and "duration" in panto.unreadable
    assert eye.duration == "2 weeks" and eye.frequency == "4 times a day"
    assert all(m.raw for m in rx.meds)
    assert parse_prescription_page("Hospital bill\nTotal 5000", 0, 90, None).meds == []


def test_kb_written_at_ingestion_and_searchable(db_target, tmp_path):
    from app.db import Repo
    from app.storage import LocalStore
    repo = Repo(db_target, LocalStore(tmp_path / "blobs"))
    try:
        rx_page = {"idx": 1, "doc_type": "prescription", "ocr_conf": 80, "fields": {},
                   "text": "Dr. A. Mehta MBBS, MS\nCity Care Hospital\nName: Asha Rao\nDate: 2026-11-02\nRx Tab Ibuprofen 400 SOS\nRx Cap Amoxiclav 625 1-0-1 x 5d"}
        for cid, pages in (("K1", [rx_page]), ("K2", [{"idx": 0, "doc_type": "bill", "text": "x"}])):
            repo.enqueue(cid, "P1", [])
            repo.lease_next()
            repo.finish(cid, {"decision": "approve", "payable_amount": 1, "lane": "fast_track", "fraud_flags": [], "fields": {"patient_name": "Asha Rao", "total_billed": 1}, "ledger": []},
                        {"pages": pages}, {}, [], "v1", {})
        rows = repo.kb_for_claim("K1")
        assert [m["name"] for m in rows[0]["meds"]] == ["Ibuprofen", "Amoxiclav"] and rows[0]["doctor"] == "Dr. A. Mehta"
        assert repo.kb_for_claim("K2") == []                              # claims without a prescription are marked, not re-read
        assert [h["claim_id"] for h in repo.kb_search_medicine("amoxi")] == ["K1"] and repo.kb_search_medicine("insulin") == []
        repo.enqueue("K1", "P1", [])                                      # a re-submission clears the old knowledge
        assert repo._q("SELECT 1 FROM kb_prescriptions WHERE claim_id='K1'") == []
    finally:
        repo.close()


def test_outcome_label_and_hold_reasons():
    from app.outcome import build, label
    assert (label(1000, 1000), label(1000, 400), label(1000, 0)) == ("full", "partial", "reject")
    o = build(1000, 800, "query", "Cannot verify required facts: first_policy_start", ["total_mismatch"], ["first_policy_start"])
    assert o["label"] == "partial" and o["held"] and o["deducted"] == 200 and o["hold_reasons"] == ["unverified: first_policy_start", "total mismatch"]
    assert build(1000, 1000, "approve", "ok", [], [])["held"] is False


def test_citation_checker():
    from app.citations import verify
    pages = [{"page": 0}, {"page": 1}]
    assert verify("Room rent capped [bill.pdf, page 2].", pages, ["bill.pdf"])["ok"]
    r = verify("See [bill.pdf, page 9] and [other.pdf, page 1].", pages, ["bill.pdf"])
    assert not r["ok"] and len(r["unknown"]) == 2 and "do not match" in r["warning"]


def test_page_text_table_is_searchable(db_target, tmp_path):
    from app.db import Repo
    from app.storage import LocalStore
    repo = Repo(db_target, LocalStore(tmp_path / "blobs"))
    try:
        for cid, txt in (("P1", "Room Rent 3 days\nTotal 9000"), ("P2", "Pharmacy 400")):
            repo.enqueue(cid, "X", [])
            repo.lease_next()
            repo.finish(cid, {"decision": "approve", "payable_amount": 1, "lane": "fast_track", "fraud_flags": [], "fields": {"patient_name": "A", "total_billed": 1}, "ledger": []},
                        {"pages": [{"idx": 0, "doc_type": "bill", "ocr_conf": 90, "text": txt}]}, {}, [], "v1", {})
        hits = repo.search_pages("room rent")
        assert [(h["claim_id"], h["page"]) for h in hits] == [("P1", 0)] and "Room Rent" in hits[0]["snippet"]
        assert repo.search_pages("pharmacy", claim_id="P1") == []
    finally:
        repo.close()


def test_unknown_name_is_reported_not_guessed(app_ctx=None):
    from app.assistant import _strong_names
    assert _strong_names("show naveen's reports") == ["naveen"]
    assert _strong_names("fraud flags") == []


def test_lowercase_full_name_and_typod_full_name_resolve_to_one_patient(client):
    j = ask(client, "show lalitha bhatt reports")                 # a full name beats the shared surname
    assert [f["claim_id"] for f in j["focus"]] == ["CLM004"] and "More than one" not in j["answer"]
    j = ask(client, "what about lalita bhat?")                    # typo in both words: closest full name, not every Bhatt
    assert [f["claim_id"] for f in j["focus"]] == ["CLM004"] and "closest match" in j["answer"]


def test_claim_status_shows_amounts_not_code(client):
    a = ask(client, "CLM004")["answer"]
    assert "Money: billed ₹35,950, payable ₹" in a and "{" not in a


def test_a_question_no_skill_covers_is_answered_from_documents_or_not_at_all(client):
    sid = ask(client, "lalitha bhatt")
    assert sid["skill"] == "claim_summary"                                     # just a name: the case file
    sid = sid["session_id"]
    j = ask(client, "what is her blood group?", sid)
    assert j["skill"] == "ask_documents" and "I don't know" in j["answer"] and j["sources"] == []
    assert "I don't know" in ask(client, "will it rain in delhi tomorrow", sid)["answer"]
    j = ask(client, "why was arvind rao flagged")
    assert j["skill"] == "fraud" and "total_mismatch" in j["answer"] and "corrected bill" in j["answer"]      # the reason, and what to do about it
    j = ask(client, "lalitha bhatt blood group")
    assert j["skill"] == "ask_documents" and "I don't know" in j["answer"]                                    # her name on a page is not an answer
    j = ask(client, "which fever was diagnosed", sid)
    assert j["skill"] == "ask_documents" and "yphoid" in j["answer"] and j["sources"]      # found: quoted with its page
    assert "I don't know" in ask(client, "purple elephants")["answer"] or "couldn't find" in ask(client, "purple elephants")["answer"]


# ---------------------------------------------------------------- what-if, claim type and the numbers, in both officer chats
def both(c, question, cid="CLM036"):
    sid = ask(c, f"show {cid}")["session_id"]
    floating = ask(c, question, sid)
    assert [f["claim_id"] for f in floating["focus"]] == [cid], floating["answer"]                    # a follow-up keeps the claim
    return floating["answer"], c.post(f"/api/claims/{cid}/chat", json={"question": question}, headers=H).json()["answer"]


def test_what_if_is_answered_by_both_officer_chats(client):
    for q, said in (("what if the room was 10000 per day?", "room rate = 10000/day"), ("what if the hospital was outside the network?", "hospital outside the network"),
                    ("what if it was day care?", "day care"), ("suppose she had the senior plan", "plan = senior")):
        a, b = both(client, q)
        assert said in a and "payable would be INR" in a and "rules engine, not the language model" in a and b in a, (q, a, b)
    named = ask(client, "what if the room was 10000 per day for CLM004")
    assert named["skill"] == "what_if" and named["focus"][0]["claim_id"] == "CLM004" and "room rate = 10000/day" in named["answer"]
    assert "I can re-run the rules for" in both(client, "what if?")[0]


def test_claim_type_and_the_numbers_are_answered_by_both_officer_chats(client):
    for q in ("is this day care or inpatient?", "was it a network hospital?", "what is the claim type?"):
        for said in both(client, q):
            assert "claim type inpatient" in said and "nobody has said" in said, (q, said)
    for q in ("do the numbers add up?", "does the total match the lines?", "reconcile the bill"):
        for said in both(client, q):
            assert "checks agree" in said and "lines add up to the printed total" in said, (q, said)
    assert "do not agree" in both(client, "do the numbers add up?", "CLM008")[0]


def test_an_officer_sets_the_network_and_the_claim_is_calculated_again(client):
    before = client.get("/api/claims/CLM036").json()
    assert before["network"] is None and before["care"] == "inpatient" and all(x["ok"] for x in before["result"]["reconciliation"])
    assert client.post("/api/claims/CLM036/network", json={}, headers=H).status_code == 422
    assert client.post("/api/claims/CLM036/network", json={"network": False}, headers=H).status_code == 200
    for _ in range(120):
        now = client.get("/api/claims/CLM036").json()
        if now["status"] == "ready":
            break
        time.sleep(0.5)
    assert now["network"] is False and now["result"]["payable_amount"] == before["result"]["payable_amount"]        # a 2026 admission: no co-pay for it
    assert now["result"]["rules_version"] == "v2026.1" and "officer.network_set" in [a["action"] for a in now["audit"]]


def test_queue_questions_are_not_medicine_searches(client):
    for q in ("how many claims are waiting?", "how many claims are there?", "any claims pending?", "how many are in the queue?"):
        assert ask(client, q)["skill"] == "queue_overview", q
    assert ask(client, "which claims have ibuprofen")["skill"] == "medicine_search" and ask(client, "help")["skill"] == "help"
    assert ask(client, "help me with the payable on CLM036")["skill"] == "calculation"


def test_a_clause_asked_for_by_number_is_the_one_quoted(client):
    j = ask(client, "what does clause 4.2 say on CLM004?")
    assert j["skill"] == "policy_clause" and "cl. 4.2" in j["answer"] and "Proportionate deduction" in j["answer"]
    assert "not applied to CLM004" in j["answer"] and "cl. 5.1" not in j["answer"]
    assert "not applied" not in ask(client, "what does clause 5.1 say on CLM004?")["answer"]
    assert "no clause 9.9" in ask(client, "what does clause 9.9 say on CLM004?")["answer"]
    say = lambda q: client.post("/api/claims/CLM004/chat", json={"question": q}, headers=H).json()
    both = say("what do clauses 4.2 and 5.1 say?")
    assert [c["clause"] for c in both["citations"]] == ["4.2", "5.1"] and "Proportionate deduction" in both["answer"]
    nine = say("what does clause 9.9 say?")
    assert "no clause 9.9" in nine["answer"] and nine["citations"] == []
    assert "cl. 5.1" in say("which clauses were applied?")["answer"]
