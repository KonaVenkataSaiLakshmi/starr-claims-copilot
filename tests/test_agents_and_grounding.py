"""Nothing on screen may be invented: model answers are checked, unknowns are said out loud, and the agent view only repeats the record."""
import json
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import agents, needs
from app.grounding import rank, unsupported
from app.llm import NoLLM, Usage, answer, explain_lines
from app.policy import load_policies
from app.rules import Member, adjudicate, decide, load_config

ROOT = Path(__file__).resolve().parents[1]
CLAIM = {"pages": [{"page": 1, "type": "id", "text": "Member name: Asha Rao\nPolicy STH2400001"},
                   {"page": 2, "type": "bill", "text": "Surgeon fee 20,000\nTreating doctor: R Mehta\nTotal 45,500"}], "fields": {"total_billed": 45500}}


class Says:
    """A model that always gives the same reply."""
    name, inr_per_mtok, context_chars, startup_check = "fake", (0, 0), 12_000, False

    def __init__(self, text):
        self.text = text

    def complete(self, system, user, max_tokens=600):
        self.user = user
        return self.text, Usage(10, 5)


# ---------------------------------------------------------------- model answers
@pytest.mark.parametrize("reply", ["The surgeon fee was 25,000 [p.2].", "Dr. Vikram Sethi treated the patient [p.2].", "Dr. Vikram Sethi treated the patient.", "It was a very good doctor.", "R Mehta [p.7]"],
                         ids=["wrong amount", "wrong name", "wrong name without a page", "nothing to check", "page that does not exist"])
def test_made_up_answers_are_never_shown(reply):
    out = answer(Says(reply), "Which doctor treated the patient?", CLAIM)
    assert out["mode"] == "extractive" and "R Mehta" in out["answer"] and out["citations"] == [2] and "Sethi" not in out["answer"]


def test_a_true_answer_without_a_page_gets_the_page_code_finds():
    out = answer(Says("R Mehta treated the patient."), "Which doctor treated the patient?", CLAIM)
    assert (out["mode"], out["citations"], out["answer"]) == ("llm", [2], "R Mehta treated the patient [p.2]")


def test_supported_answer_is_shown():
    out = answer(Says("1. The surgeon fee was ₹20,000 of 45500 [p.2]."), "What was the surgeon fee?", CLAIM)
    assert out["mode"] == "llm" and out["citations"] == [2]


@pytest.mark.parametrize("llm", [NoLLM(), Says("NOT_FOUND"), Says("The blood group is O positive.")], ids=["no model", "model does not know", "model guesses"])
def test_it_says_it_does_not_know_and_asks(llm):
    out = answer(llm, "What is the blood group of the patient?", CLAIM)
    assert out["mode"] == "unknown" and out["answer"].startswith("I don't know") and "?" in out["answer"] and out["citations"] == []


def test_common_words_do_not_count_as_a_match():
    assert rank("what is the name of this patient", ["the patient is here"]) == []
    assert rank("treating doctor", ["Total 5", "Doctor treated: X"])[0][1] == 1


def test_numbers_are_compared_by_value():
    assert unsupported("₹1,07,400 on 4 Oct 2026", "107400.00 2026-10-04") == []
    assert unsupported("₹1,07,401", "107400") == ["1,07,401"]


def test_explanation_with_a_number_the_rules_did_not_produce_is_dropped():
    line = {"label": "Room rent", "billed": 9000, "payable": 5000, "reason": "Capped at 5,000 per day.", "clauses": ["4.1"]}
    text = {"4.1": "Room rent is limited to INR 5,000 per day."}
    say = lambda s: explain_lines(Says(json.dumps({"lines": [{"n": 0, "explanation": s, "quotes": []}]})), [line], text)[0][0]
    assert say("Reduced by 4,000 to the 5,000 limit.")["assisted"]
    assert say("Reduced to 6,000.") == {"text": line["reason"], "quotes": [text["4.1"]], "assisted": False}


# ---------------------------------------------------------------- unknown facts become a question, not a decision
def judge(items=((("Pharmacy", 40000)),), admission="2026-11-01", dx="Dengue fever", start=date(2020, 1, 1)):
    cfg = load_config(ROOT / "rules", "v2026.1")
    lines = [{"label": n, "category": "pharmacy", "amount": D(a), "evidence": None} for n, a in items]
    adj = adjudicate(items=lines, room={}, admission=admission, discharge="2026-11-02", diagnosis=dx, procedure=None, printed_age=None,
                     member=Member(plan="smart", sum_insured=D(500000), dob=date(1980, 1, 1), first_policy_start=start, source="soap"), policies=load_policies(ROOT / "policies"), cfg=cfg)
    return decide(adj, [], cfg, sum((x["amount"] for x in lines), D(0)))[0], adj.missing_facts


def test_what_cannot_be_read_goes_to_an_officer():
    assert judge() == ("approve", [])
    assert judge(items=()) == ("query", ["bill_amounts"])                       # used to be "reject ₹0"
    assert judge(admission=None) == ("query", ["admission_date", "age"])               # used to skip the waiting period silently
    assert judge(dx=None) == ("query", ["diagnosis"])
    assert judge(start=date(2026, 10, 20))[0] == "reject"                       # a verified reason to reject still rejects
    from app.outcome import label
    assert label(0, 0) == "unknown" and label(100, 0) == "reject"


def test_every_gap_has_a_question():
    qs = needs.questions(list(needs.FACTS) + ["something_new"], list(needs.FLAGS))
    assert len(qs) == len(needs.FACTS) + 1 + len(needs.FLAGS) and all(q.strip() for q in qs)


# ---------------------------------------------------------------- agent view, queue filters, public address
@pytest.fixture
def client(tmp_path, monkeypatch):
    for k, v in {"DATA_DIR": str(tmp_path / "d"), "RUN_WORKER": "false", "DRIVE_ON_POLL": "false", "OFFICER_TOKEN": "", "ENABLE_EVAL_API": "true",
                 "PUBLIC_BASE_URL": "claims.example.in/", "SOAP_URL": "", "DATABASE_URL": "", "LLM_PROVIDER": "none"}.items():
        monkeypatch.setenv(k, v)
    from app.config import Settings
    from app.main import create_app
    with TestClient(create_app(Settings(), start_worker=False)) as c:
        yield c


def store(claim_id, decision, payable, billed, lane, flags=(), missing=(), final=None):
    """Put a finished claim straight into the client's database."""
    from app.config import Settings
    from app.db import Repo
    repo = Repo(Settings().effective_database, None)
    ledger = [{"label": "Pharmacy", "billed": billed, "payable": payable, "clauses": ["5.1"] if payable < billed else [], "reason": "r", "evidence": {"page": 1, "bbox": [0, 0, 1, 1], "text": "Pharmacy", "conf": 99}}] if billed else []
    res = {"decision": decision, "payable_amount": payable, "fields": {"total_billed": billed or None}, "reason": "because", "flags": [{"code": f, "detail": "Printed total differs", "evidence": []} for f in flags],
           "fraud_flags": list(flags), "ledger": ledger, "missing_facts": list(missing), "lane": lane, "rules_version": "v1", "citations": [{"clause": "5.1", "text": "Not payable: gloves."}]}
    rank_ = {"investigate": 0, "reject_review": 1, "standard": 2, "fast_track": 3}[lane]
    repo.update(claim_id, status="ready", step="ready", result=json.dumps(res), decision=decision, payable=payable, billed=billed, lane=lane, lane_rank=rank_, member=json.dumps({"source": "soap", "plan": "SMART"}))
    if final:
        repo.update(claim_id, final_decision=final, final_payable=payable, officer="Asha", decided_at=1.0)
    return repo


def add(c, claim_id):
    r = c.post("/api/claims", data={"claim_id": claim_id, "policy_number": "STH2400074"}, files=[("files", ("a.jpg", b"\xff\xd8\xff\xe0" + claim_id.encode(), "image/jpeg"))])
    assert r.status_code == 200, r.text


def test_queue_filters_and_counts(client):
    for cid in ("WAIT", "OK", "PART", "FRAUD", "REJ", "DONE", "FAIL"):
        add(client, cid)
    store("OK", "approve", 100, 100, "fast_track"); store("PART", "partial", 50, 100, "standard"); store("FRAUD", "query", 50, 100, "investigate", ["total_mismatch"])
    store("REJ", "reject", 0, 100, "reject_review"); store("DONE", "query", 50, 100, "investigate", final="partial").update("FAIL", status="failed", step="failed", error="boom")
    want = {"processing": {"WAIT"}, "ready": {"OK", "PART"}, "attention": {"FAIL", "FRAUD", "REJ"}, "decided": {"DONE"}, "work": {"WAIT", "OK", "PART", "FAIL", "FRAUD", "REJ"}, "all": {"WAIT", "OK", "PART", "FAIL", "FRAUD", "REJ", "DONE"}}
    counts = client.get("/api/queue/counts").json()
    for view, ids in want.items():
        r = client.get(f"/api/claims?view={view}")
        assert {x["claim_id"] for x in r.json()} == ids and int(r.headers["X-Total-Count"]) == counts[view] == len(ids), view
    assert [x["claim_id"] for x in client.get("/api/claims?view=attention").json()] == ["FAIL", "FRAUD", "REJ"]
    assert client.get("/api/claims?view=nonsense").status_code == 400
    assert {r["claim_id"] for r in client.get("/api/live").json()["recent"]} == want["all"]


@pytest.mark.parametrize("decision,icon", [("approve", "ok"), ("reject", "no"), ("partial", "ask"), ("query", "ask")])
def test_agents_repeat_the_record_with_the_right_verdict(client, decision, icon):
    add(client, "C1")
    waiting = client.get("/api/claims/C1/agents").json()
    assert waiting["active"] == "intake" and waiting["verdict"] is None and len(waiting["messages"]) == 1      # nothing is shown before it happened
    store("C1", decision, {"approve": 107400, "reject": 0}.get(decision, 85600), 107400, "standard", ["total_mismatch"] if decision == "query" else [])
    a = client.get("/api/claims/C1/agents").json()
    ids = {x["id"] for x in a["agents"]}
    assert a["verdict"]["icon"] == icon and a["verdict"]["by"] == "copilot" and a["active"] == "officer"
    assert all({m["from"], m["to"]} <= ids for m in a["messages"]) and "₹1,07,400" in " ".join(m["text"] for m in a["messages"])
    assert bool(a["needs"]) == (decision == "query") == bool(client.get("/api/claims/C1").json()["needs"])
    if decision == "partial":
        kinds = {r["kind"] for m in a["messages"] if m["from"] == "rules" for r in m["receipts"]}
        assert kinds == {"clause", "page"}


def test_agents_unknown_bill_decided_and_missing_claims(client):
    add(client, "C2")
    store("C2", "query", 0, 0, "investigate", missing=["bill_amounts"])
    a = client.get("/api/claims/C2/agents").json()
    assert a["verdict"]["text"] == "Amount not known" and "clearer photo" in a["needs"][0] and "₹0 of" not in json.dumps(a, ensure_ascii=False)
    assert client.get("/api/claims").json()[0]["outcome"] == "unknown"
    store("C2", "query", 0, 0, "investigate", missing=["bill_amounts"], final="reject")
    a = client.get("/api/claims/C2/agents").json()
    assert a["verdict"] == {"icon": "no", "label": "Reject", "text": "₹0", "by": "Asha"} and a["active"] is None
    assert client.get("/api/claims/NOPE/agents").status_code == 404


def test_indian_grouping():
    assert [agents.inr(n) for n in (0, 999, 1000, 107400, 12345678.5)] == ["₹0", "₹999", "₹1,000", "₹1,07,400", "₹1,23,45,678.50"]


def test_public_address(client, monkeypatch):
    assert client.get("/health").json()["public_url"] == "https://claims.example.in"
    import app.main as m
    monkeypatch.setattr(m, "download_files", lambda urls, dest, allow_private=False: [])
    r = client.post("/api/eval/claims", json={"claim_id": "E1", "policy_number": "STH2400074", "files": ["https://x.example/a.pdf"], "network": True})
    assert r.json()["status_url"] == "https://claims.example.in/api/eval/claims/E1/status"
    from app.config import Settings
    monkeypatch.delenv("PUBLIC_BASE_URL"); monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "starr.vercel.app")
    assert Settings().public_base_url == "https://starr.vercel.app"


@pytest.mark.parametrize("network", [True, False, None])
def test_hook_downloads_links_whatever_the_network_flag_says(client, monkeypatch, network):
    """`network` is about the hospital (policy clause 1.2). Claims sent with false were once refused with a 400."""
    import app.main as m
    got = []
    monkeypatch.setattr(m, "download_files", lambda urls, dest, allow_private=False: got.append(urls) or [])
    body = {"claim_id": "NET1", "policy_number": "STH2400074", "files": ["https://x.example/a.pdf"]}
    r = client.post("/api/eval/claims", json=body if network is None else {**body, "network": network})
    assert r.status_code == 200 and got == [body["files"]]
    assert next(c for c in client.get("/api/claims").json() if c["claim_id"] == "NET1")["network"] is network
    assert client.post("/api/eval/claims", json={**body, "files": ["/etc/passwd"], "network": network}).status_code == 400


@pytest.mark.parametrize("reread,flagged", [("Age / Sex: 52 / F", False), ("Age / Sex: 92 / F", True)])
def test_core_age_check_reads_the_page_again_before_it_accuses(monkeypatch, reread, flagged):
    from types import SimpleNamespace as N
    import app.fraud as fraud
    monkeypatch.setattr(fraud, "reread_bbox", lambda page, bbox: [reread])
    ev = N(bbox=[0, 0, 1, 1], asdict=lambda: {})
    ca = N(fields={"patient_name": {"value": "Geeta Menon"}}, ocr_pages=[None], pages=[N(doc_type="bill", index=0, fields={"age": N(value=92, ev=ev)})])
    member = N(source="soap", plan="smart", name="Geeta Menon", age=52)
    assert bool(fraud._core_flags(ca, member)) is flagged


# ---------------------------------------------------------------- old chats
def age(days, session):
    from app.config import Settings
    from app.db import Repo
    repo = Repo(Settings().effective_database, None)
    repo._x("UPDATE intake_sessions SET updated=updated-? WHERE session_id=?", (days * 86400, session))
    return repo


def test_assistant_chats_can_be_reopened_deleted_and_expire(client):
    H = {"X-Officer": "Asha"}
    say = lambda text, sid=None: client.post("/api/assistant", json={"text": text, "session_id": sid}, headers=H).json()
    a = say("help"); sid = a["session_id"]
    for i in range(12):
        say(f"zzz question {i}", sid)
    url = f"/api/assistant/{sid}/history"
    old = client.get(url, headers=H).json()
    assert len(old["messages"]) == 13 and old["messages"][0]["q"] == "help" and old["messages"][0]["a"] == a["answer"]        # whole answers, past the 8-turn memory
    assert client.get(url, headers={"X-Officer": "Ravi"}).status_code == 403 and client.delete(f"/api/assistant/{sid}?forget=true", headers={"X-Officer": "Ravi"}).status_code == 403
    age(29, "asst:" + sid)
    assert client.get(url, headers=H).status_code == 200
    repo = age(2, "asst:" + sid)
    assert client.get(url, headers=H).status_code == 404                        # 31 days after the last message
    assert repo.chats_purge(30, dry_run=True) == 1 and repo.chats_purge(0) == 0 and repo.chats_purge(30) == 1 and repo.chats_purge(30) == 0
    b = say("help")["session_id"]
    assert client.delete(f"/api/assistant/{b}?forget=true", headers=H).status_code == 200 and client.get(f"/api/assistant/{b}/history", headers=H).status_code == 404


def test_claimant_chats_are_deleted_unless_they_became_a_claim(client):
    draft, filed = (client.post("/api/intake/start").json() for _ in range(2))
    client.post(f"/api/intake/{draft['session_id']}/message", data={"text": "hello"})
    assert [m["role"] for m in client.get(f"/api/intake/{draft['session_id']}/history").json()][-2:] == ["user", "bot"]
    add(client, filed["claim_id"])
    assert client.delete(f"/api/intake/{filed['session_id']}").json() == {"deleted": False, "kept_with_claim": filed["claim_id"]}
    assert client.delete(f"/api/intake/{draft['session_id']}").json()["deleted"] and client.get(f"/api/intake/{draft['session_id']}/history").status_code == 404
    repo = age(31, filed["session_id"])
    assert client.get(f"/api/intake/{filed['session_id']}/history").status_code == 404 and repo.chats_purge(30) == 0 and repo.intake_for_claim(filed["claim_id"])
    assert client.get("/health").json()["chat_history_days"] == 30


def test_automatic_decisions_are_decided_counted_apart_and_can_be_overridden(client):
    for cid in ("AUTO", "MAN"):
        add(client, cid)
    repo = store("AUTO", "approve", 100, 100, "fast_track")
    store("MAN", "approve", 100, 100, "fast_track")
    repo.update("AUTO", finished_at=1.0)
    repo.update("MAN", finished_at=1.0)
    assert repo.auto_decide("AUTO", "approve", 100, "Officer agent") and not repo.auto_decide("AUTO", "reject", 0, "Officer agent")
    assert [r["claim_id"] for r in client.get("/api/claims?view=decided").json()] == ["AUTO"]
    a = client.get("/api/claims/AUTO/agents").json()
    assert a["auto"] and a["verdict"] == {"icon": "ok", "label": "Approve", "text": "₹100", "by": "Officer agent"} and "automatically" in a["messages"][-1]["text"]
    m = client.get("/api/metrics").json()
    assert (m["officer_decided"], m["auto_decided"], client.get("/api/live").json()["agreement"]["decided"]) == (0, 1, 0)
    body = {"action": "override", "decision": "partial", "payable_amount": 50, "reason": "Checked the bill by phone"}
    assert client.post("/api/claims/AUTO/decision", json=body, headers={"X-Officer": "officer AGENT"}).status_code == 400
    assert client.post("/api/claims/AUTO/decision", json=body, headers={"X-Officer": "Asha"}).json()["overridden"]
    assert client.get("/api/metrics").json()["officer_decided"] == 1


def _pack():
    line = lambda label, b, p, c: {"label": label, "billed": b, "payable": p, "clauses": c, "reason": "r"}
    return {"calculation": {"billed": 51950.0, "ledger": [line("Pharmacy", 5300.0, 5300.0, []), line("Room rent", 46000.0, 46000.0, []), line("Diet charges for attendant", 400.0, 0.0, ["5.1"]), line("Gloves", 250.0, 0.0, ["5.1"])]},
            "recommendation": {"payable": 51300.0}}


@pytest.mark.parametrize("question,has", [
    ("what's 650?", ["₹650 is the part of the bill that is not payable", "Diet charges for attendant: ₹400 [cl. 5.1]", "Gloves: ₹250 [cl. 5.1]"]), ("2hat's 650?", ["not payable"]),
    ("why is ₹650 less", ["Gloves"]), ("250", ["billed for Gloves", "payable ₹0", "[cl. 5.1]"]), ("what is 51,300", ["amount payable"]), ("51950?", ["total billed"]), ("what is the 5300 charge", ["billed for Pharmacy"])])
def test_an_amount_named_without_words_is_explained_from_the_calculation(question, has):
    from app.explain import amount
    text, _ = amount(_pack(), question)
    assert all(h in text for h in has), text


@pytest.mark.parametrize("question", ["what's 777?", "who prescribed 650 mg paracetamol", "which medicine costs 400", "is the patient 52", "what does clause 5.1 say", "hello"])
def test_other_questions_with_numbers_are_left_to_the_model(question):
    from app.explain import amount
    assert amount(_pack(), question) is None


PAYS = {"approve": 100, "partial": 50, "reject": 0, "query": 50}


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("new", PAYS)
@pytest.mark.parametrize("rec", PAYS)
def test_an_officer_can_override_any_decision_to_any_other(client, rec, new, auto):
    add(client, "O")
    repo = store("O", rec, PAYS[rec], 100, "standard", ["name_age_mismatch"] if rec == "query" else [])
    if auto:                                                                    # already decided by the officer agent
        repo.update("O", final_decision=rec, final_payable=PAYS[rec], officer="Officer agent", decided_at=1.0)
    for who, d in (("Asha", new), ("Ravi", "reject" if new != "reject" else "approve")):          # and a second officer can change it again
        r = client.post("/api/claims/O/decision", headers={"X-Officer": who}, json={"action": "override", "decision": d, "payable_amount": PAYS[d], "reason": "Checked with the hospital"})
        assert r.status_code == 200, r.text
        c = client.get("/api/claims/O").json()
        assert (c["final_decision"], c["final_payable"], c["officer"]) == (d, PAYS[d], who)


def test_an_officer_can_pay_a_claim_whose_bill_could_not_be_read(client):
    add(client, "U")
    store("U", "query", 0, 0, "investigate", missing=["bill_amounts"])
    r = client.post("/api/claims/U/decision", headers={"X-Officer": "Asha"}, json={"action": "override", "decision": "partial", "payable_amount": 4200, "reason": "Read the bill myself, page 2"})
    assert r.status_code == 200 and client.get("/api/claims/U").json()["final_payable"] == 4200


def test_search_and_core_check(client):
    for cid in ("S-1", "S_2"):
        add(client, cid)
    store("S-1", "approve", 100, 100, "fast_track").update("S-1", patient="Lalitha Bhatt", final_decision="approve", final_payable=100, officer="Asha", decided_at=1.0)
    ids = lambda q, view="all": [r["claim_id"] for r in client.get("/api/claims", params={"q": q, "view": view}).json()]
    assert ids("lalitha") == ["S-1"] == ids("s-1") == ids("BHATT", "decided") and ids("lalitha", "work") == [] and ids("nobody") == []
    assert ids("s_") == ["S_2"] and ids("%") == [] and len(ids("sth24")) == 2 and ids("s_2", "work") == ["S_2"]
    h = {"X-Officer": "Asha"}
    assert client.post("/api/claims/S-1/reconcile", headers=h).status_code == 409                      # no core set up

    class Core:
        def get_claim_status(self, cid):
            return {"status": "RECEIVED", "reference": "R1", "decision": self.said, "payable": self.pay}
    from app.config import Settings
    from app.main import create_app
    from app.pipeline import build_context
    ctx = build_context(Settings(), core=Core())
    client = TestClient(create_app(Settings(), start_worker=False, ctx=ctx))
    Core.pay, Core.said = 100, ""                                                                     # the sandbox does not send the decision word
    assert client.post("/api/claims/S-1/reconcile", headers=h).json()["matched"]
    Core.pay = 90
    assert client.post("/api/claims/S-1/reconcile", headers=h).json()["differences"] == ["payable: here 100, core 90"]
    Core.pay, Core.said = 100, "reject"
    assert client.post("/api/claims/S-1/reconcile", headers=h).json()["differences"] == ["decision: here approve, core reject"]
    assert client.post("/api/claims/S_2/reconcile", headers=h).status_code == 409


def test_a_push_with_a_lost_answer_is_settled_without_a_decision_word(tmp_path):
    from app.db import Repo
    from app.soap import reconcile_pending

    class Core:
        def get_claim_status(self, cid):
            return {"status": "DECIDED" if cid == "A" else "PENDING", "reference": "R9" if cid == "A" else "", "decision": "", "payable": 0}
    repo = Repo(tmp_path / "x.db", None)
    for rid, cid in (("1", "A"), ("2", "B")):
        repo.outbox_put(rid, cid, "reject", 0)
    reconcile_pending(repo, Core())
    assert (repo.outbox_get("1")["state"], repo.outbox_get("1")["reference"], repo.outbox_get("2")["state"]) == ("confirmed", "R9", "pending")
