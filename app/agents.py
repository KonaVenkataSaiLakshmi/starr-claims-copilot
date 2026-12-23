"""The claim's journey as messages between agents, for the Control Tower.

Each agent is one real step of the pipeline. Messages are built from the stored result and audit trail, never by a model, so
the view cannot say anything the claim's record does not. Every receipt points at a page, a policy clause or a stored fact.
"""
from __future__ import annotations

import json

from . import needs
from .rules import AUTO_OFFICER

AGENTS = [
    {"id": "intake", "name": "Intake", "job": "Receives the files and puts the claim in the queue", "steps": ["queued", "retry"], "time": []},
    {"id": "reader", "name": "Reader", "job": "Reads every page and notes where each value was found", "steps": ["started", "processing", "render", "ocr", "extract"], "time": ["render_s", "ocr_s", "extract_s"]},
    {"id": "member", "name": "Member", "job": "Looks the policy up in the core system", "steps": ["member"], "time": ["member_s"]},
    {"id": "fraud", "name": "Fraud", "job": "Checks for duplicates, impossible dates, wrong totals and mismatched names", "steps": ["fraud"], "time": ["fraud_s"]},
    {"id": "rules", "name": "Rules", "job": "Calculates every rupee from the policy. No AI model is involved", "steps": ["adjudicate"], "time": ["adjudicate_s"]},
    {"id": "explainer", "name": "Explainer", "job": "The AI model. Reads the policy clauses against the claim and words the reasons. It cannot change an amount, and its quotes and numbers are checked", "steps": ["explain"], "time": ["explain_s"]},
    {"id": "decision", "name": "Decision", "job": "Applies the decision rules and picks the officer lane", "steps": ["triage", "persist", "ready"], "time": []},
    {"id": "officer", "name": "Officer", "job": "Confirms clean approvals and rejections itself. Everything else waits for a person, who can also override it. Always on record", "steps": [], "time": []},
]
VERDICT = {"approve": ("ok", "Approve"), "reject": ("no", "Reject"), "partial": ("ask", "Partial"), "query": ("ask", "Investigate")}


def inr(n) -> str:
    """Indian digit grouping: 107400 -> ₹1,07,400"""
    whole, _, dec = f"{float(n or 0):.2f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    return "₹" + ",".join([p for p in [head, *parts] if p and p != "-"] + [tail]) + ("" if dec == "00" else "." + dec)


def page(ev: dict | None, label: str) -> list[dict]:
    return [{"kind": "page", "label": f"{label} · p.{ev['page'] + 1}", "page": ev["page"], "text": ev.get("text") or ""}] if ev else []


def fact(label: str, text: str = "") -> dict:
    return {"kind": "fact", "label": label, "text": text}


def _review(res: dict) -> tuple[str, list[dict], str]:
    """What the model said about the clauses: (text, receipts, state)."""
    rv = res.get("clause_review") or {}
    if rv.get("status") != "done":
        why = {"not_configured": "no model is set up", "no_policy": "I do not know which policy wording applies",
               "pending": "the model is busy, so I will finish this as soon as it answers",
               "unavailable": "the model did not give an answer I could check"}.get(rv.get("status"), "this claim was processed before clause review existed")
        return f"I did not review the clauses: {why}. The reasons are the rules engine's own words.", [fact(f"Rules {res.get('rules_version')}")], "ask"
    cl, notes = rv["clauses"], rv["notes"]
    hit = [c["clause"] for c in cl if c["applies"]]
    text = f"I read {len(cl)} policy clause(s). " + (f"Clause {', '.join(hit)} cut{'s' if len(hit) == 1 else ''} this claim." if hit else "None of them cuts this claim.")
    text += " I disagree with the rules engine on " + str(len(notes)) + ". Please check: " + " ".join(notes) if notes else " That matches the rules engine." if any(c["agrees"] for c in cl) else ""
    quoted = [c for c in cl if c["quote"] and (c["applies"] or not hit)][:4]
    return text, [{"kind": "clause", "label": f"Clause {c['clause']}", "text": f"\u201c{c['quote']}\u201d {c['why']}"} for c in quoted], "ask" if notes else "ok"


def build(repo, claim_id: str) -> dict | None:
    r = repo.get_claim(claim_id)
    if not r:
        return None
    load = lambda k: json.loads(r[k]) if r[k] else None
    files, step = load("files") or [], r["step"] or "queued"
    msgs: list[dict] = []

    def say(who: str, to: str, text: str, receipts: list[dict] | None = None, state: str = "info") -> None:
        msgs.append({"from": who, "to": to, "text": text, "receipts": receipts or [], "state": state})

    say("intake", "reader", f"New claim {claim_id} on policy {r['policy_number']}. {len(files)} file(s) attached.", [fact(f"{len(files)} file(s)")])
    out = {"claim_id": claim_id, "status": r["status"], "patient": r["patient"], "agents": [{k: v for k, v in a.items() if k != "steps"} | {"seconds": None} for a in AGENTS],
           "messages": msgs, "active": None, "verdict": None, "needs": []}
    for a in out["agents"]:
        a.pop("time")
    if r["status"] == "failed":
        say("decision", "officer", f"I could not process this claim, so I have no answer for it. {r['error'] or ''}".strip(), state="ask")
        out["needs"] = ["Can you retry the claim, or upload the documents again?"]
        out["verdict"] = {"icon": "ask", "label": "Failed", "text": "No decision was made", "by": "system"}
        return out
    res = load("result")
    if r["status"] != "ready" or not res:
        out["active"] = next((a["id"] for a in AGENTS if step in a["steps"]), "reader")
        out["progress"] = load("progress")
        return out

    an, member, timings = repo.get_analysis(claim_id) or {"pages": [], "fields": {}}, load("member") or {}, load("timings") or {}
    for a, spec in zip(out["agents"], AGENTS):
        if spec["time"]:
            a["seconds"] = round(sum(timings.get(k) or 0 for k in spec["time"]), 1)
    f = an["fields"]
    ev = lambda k: (f.get(k) or {}).get("ev")
    val = lambda k: (f.get(k) or {}).get("value")
    names = {"id": "ID", "other": "other"}
    kinds = ", ".join(dict.fromkeys(names.get(p["doc_type"], p["doc_type"]) for p in an["pages"])) or "nothing I recognise"
    unread = [lab for k, lab in (("patient_name", "patient"), ("admission_date", "admission date"), ("discharge_date", "discharge date"), ("diagnosis", "diagnosis"), ("total_billed", "bill total")) if val(k) is None]
    helped = [lab for k, lab in (("patient_name", "patient"), ("admission_date", "admission date"), ("discharge_date", "discharge date"), ("diagnosis", "diagnosis")) if k in (res.get("assisted_fields") or [])]
    text = f"I read {len(an['pages'])} page(s): {kinds}. " + (f"{val('patient_name')}, {val('diagnosis') or 'diagnosis not read'}, billed {inr(val('total_billed'))}." if val("patient_name") and val("total_billed") is not None else "")
    say("reader", "member", text.strip() + (f" I could not read: {', '.join(unread)}." if unread else "") + (f" The AI model pointed me to: {', '.join(helped)}. Please check." if helped else ""),
        page(ev("patient_name"), "Patient") + page(ev("diagnosis"), "Diagnosis") + page(ev("total_billed"), "Total"), "ask" if unread or helped else "info")

    missing, flags = res.get("missing_facts") or [], res.get("flags") or []
    if member.get("source") == "soap":
        say("member", "fraud", f"Policy found in the core: plan {member.get('plan') or 'unknown'}, sum insured {inr(member['sum_insured']) if member.get('sum_insured') else 'unknown'}, cover since {member.get('first_policy_start') or 'unknown'}.",
            [fact("Core system record", f"policy {r['policy_number']}")], "ask" if set(missing) & {"plan", "sum_insured", "first_policy_start"} else "info")
    else:
        assumed = "assumed" in (member.get("source") or "")
        say("member", "fraud", "I could not get this policy from the core system, so I used the ID card." + (" Demo setting: the waiting period is assumed to be over." if assumed else ""), [fact("ID card")], "ask")

    for fl in flags:
        rc = [x for e in (fl.get("evidence") or [])[:3] for x in page(e, "Evidence")]
        say("fraud", "rules", f"Problem found: {fl['detail']}", rc, "ask")
    if not flags:
        say("fraud", "rules", "No duplicate, date, total or identity problem found" + (" in what could be read." if unread else "."), state="info" if unread else "ok")

    billed, payable = res["fields"].get("total_billed") or 0, res["payable_amount"]
    cut = [ln for ln in res["ledger"] if ln["payable"] < ln["billed"] - 0.005]
    clauses = {c["clause"]: c["text"] for c in res.get("citations") or []}
    used = sorted({c for ln in cut for c in ln["clauses"]})
    rc = [{"kind": "clause", "label": f"Clause {c}", "text": clauses.get(c, "")} for c in used] + [x for ln in cut[:3] for x in page(ln.get("evidence"), ln["label"])]
    if not res["ledger"]:
        say("rules", "decision", "I have no bill lines to calculate from, so I will not give an amount.", state="ask")
    else:
        say("rules", "explainer", f"Payable {inr(payable)} of {inr(billed)}." + (f" {len(cut)} line(s) reduced." if cut else " Nothing deducted."), rc)
        say("explainer", "decision", *_review(res))

    out["needs"] = needs.questions(missing, [x["code"] for x in flags]) if res["decision"] == "query" else []
    icon, label = VERDICT.get(res["decision"], ("ask", "Investigate"))
    say("decision", "officer", f"{label}: {res['reason']}", [fact("Lane: " + (res.get("lane") or "-").replace("_", " "))], icon)
    out["verdict"] = {"icon": icon, "label": label, "text": f"{inr(payable)} of {inr(billed)}" if billed else "Amount not known", "by": "copilot"}
    if r["final_decision"]:
        icon, label = VERDICT.get(r["final_decision"], ("ask", r["final_decision"]))
        over = (r["final_decision"], int(r["final_payable"] or 0)) != (res["decision"], int(payable))
        auto = r["officer"] == AUTO_OFFICER
        out["auto"] = auto
        say("officer", "intake", (f"Decided automatically: {label.lower()}, {inr(r['final_payable'])}. The rules engine and the clause review agree, the core confirmed the policy, and no signal is open."
                                  if auto else f"{r['officer']} {'changed this to' if over else 'confirmed'} {label.lower()}, {inr(r['final_payable'])}."), [fact("Audit trail")], icon)
        out["verdict"] = {"icon": icon, "label": label, "text": inr(r["final_payable"]), "by": r["officer"]}
    else:
        out["active"] = "officer"
        if res.get("person_needed"):
            say("officer", "officer", "I need a person for this one: " + "; ".join(res["person_needed"]) + ".", state="ask")
    return out
