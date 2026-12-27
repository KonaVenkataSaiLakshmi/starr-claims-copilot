"""Why a claim was decided as it was, told from its stored record. Used by both chats, so they cannot disagree.

A decision is a fact on file, not something to reason about: `decision` words it, and `record` is the same facts as text the
model may quote. A model answer that speaks about paying or rejecting is never shown without the recorded decision."""
from __future__ import annotations

import re
import time

from . import needs
from .grounding import _numbers, words

DONE = {"approve": "approved", "partial": "approved in part", "reject": "rejected", "query": "sent back as a query"}
WORD = {"approve": "Approve", "partial": "Partial", "reject": "Reject", "query": "Query (a person must check it first)"}
_OUT = r"reject\w*|den(?:y|ied|ial)|declin\w*|refus\w*|approv\w*|accepted|turned down|disallowed"
WHAT_IF = r"\bwhat if\b|\bsuppose\b|\bif (the|it|she|he|they)\b.*\b(was|were|had|is)\b|\bwould (the )?(payable|amount)\b|\bhypothetical"
ASKS_DECISION = [
    rf"\b(why|how come|how)\b.*\b({_OUT}|partial\w*|quer(?:y|ied)|not (?:paid|covered)|(?:zero|nothing) (?:paid|payable))\b",
    rf"\b(reasons?|grounds?|basis|cause|justif\w*)\b.*\b({_OUT}|decision|partial)\b",
    r"\b(decision|verdict|outcome|recommendation)\b",
    rf"\b(can|could|should|will|would|is|was|has|did|does)\s+(this|it|that|the|we|i|you|he|she|they|his|her|their|claim)\b.*\b({_OUT}|paid|pay|covered|payable|eligible)\b",
    rf"\bwho\b.*\b({_OUT}|decided?)\b",
    rf"^\W*(?:is |it |was |claim )*({_OUT})\W*$",
]
SPEAKS_OF_DECISION = re.compile(rf"\b(can|could|should|will|would|may|must|is|are|be|was|been|get)\b[^.\n]{{0,40}}\b(paid|payable|covered|eligible|reimbursed|{_OUT})\b", re.I)


def inr(n) -> str:
    from .agents import inr as money
    return money(n)


def headline(r: dict) -> str:
    """One sentence: what was decided, by whom, and how much is payable."""
    rec, fin, billed = r["recommendation"], r["final"], inr(r["calculation"]["billed"])
    if fin:
        when = time.strftime(" on %d %b %Y", time.localtime(fin["decided_at"])) if fin.get("decided_at") else ""
        return f"{r['claim_id']} was {DONE.get(fin['decision'], fin['decision'])} by {fin['officer']}{when}: {inr(fin['payable'])} of {billed} is payable."
    return f"{r['claim_id']} is not decided yet. Recommended: {WORD.get(rec['decision'], rec['decision'])}, {inr(rec['payable'])} of {billed} payable."


def decision(r: dict, result: dict) -> tuple[str, list[str]]:
    """-> (answer, clauses it rests on). `r` is the evidence pack (app/report.py), `result` the stored result."""
    rec, fin, cal = r["recommendation"], r["final"], r["calculation"]
    out = [headline(r)]
    changed = fin and (fin["decision"], int(fin["payable"] or 0)) != (rec["decision"], int(rec["payable"]))
    if changed:
        said = next((a["detail"].get("reason") for a in reversed(r["audit"]) if a["action"] == "officer.overridden"), "")
        out.append(f"The officer changed the recommendation, which was {WORD[rec['decision']]}, {inr(rec['payable'])}. Officer's reason: {said or 'none recorded'}")
    cut = [ln for ln in cal["ledger"] if ln["payable"] < ln["billed"] - 0.005]
    why = rec["reason"]
    if rec["decision"] == "approve":
        why = "the treatment is covered and within the policy limits" + ("; only small items the policy never pays for were deducted." if cut else ", and nothing was deducted.")
    elif rec["decision"] == "partial":
        why = "the treatment is covered, but part of the bill is above a policy limit or not payable."
    out.append(("Reason for the recommendation: " if changed else "Why: ") + why)
    if cut and rec["decision"] != "reject":
        out += ["Deducted:"] + [f"• {ln['label']}: {inr(ln['billed'])} → {inr(ln['payable'])}" + "".join(f" [cl. {c}]" for c in ln["clauses"]) for ln in cut[:8]]
    if r["signals"]:
        out += ["Signals:"] + [f"• {s['code'].replace('_', ' ')}: {s['detail']}" for s in r["signals"]]
    if not fin:
        asks = needs.questions(result.get("missing_facts") or [], [s["code"] for s in r["signals"]]) if rec["decision"] == "query" else []
        out += (["To settle it:"] + [f"• {q}" for q in asks]) if asks else []
        if result.get("person_needed"):
            out.append("A person decides because: " + "; ".join(result["person_needed"]) + ".")
    rests = re.findall(r"clause (\d+(?:\.\d+)*)", rec["reason"]) if rec["decision"] == "reject" else []
    used = set(rests) or {c for ln in cut for c in ln["clauses"]}
    cites = [c for c in cal["citations"] if not used or c["clause"] in used][:4]
    out += (["Policy wording:"] + [f"• cl. {c['clause']}: “{c['text'][:320]}{'…' if len(c['text']) > 320 else ''}”" for c in cites]) if cites else []
    return "\n".join(out), [c["clause"] for c in cites]


def _care(cal: dict) -> str:
    said = {"daycare": "day care", "inpatient": "inpatient"}.get(cal.get("care"), "not recorded")
    place = {True: ", network hospital", False: ", hospital outside the network"}.get(cal.get("network"), "")
    return said + (f" ({cal['care_reason']})" if cal.get("care_reason") else "") + place


def record(r: dict, result: dict) -> str:
    """The same facts for the model to read, without names."""
    rec, cal = r["recommendation"], r["calculation"]
    lines = [headline(r), f"Recommended by the rules engine: {rec['decision']}, payable {rec['payable']} of {cal['billed']}. Reason: {rec['reason']}",
             f"Plan: {cal['plan']}. Claim type: {_care(cal)}. Treatment group: {cal['claim_type']}. Age at admission: {cal['age_at_admission']}. Member data from: {cal['member_source']}."]
    lines.append(f"Not payable in total (the gap between billed and payable): {round((cal['billed'] or 0) - rec['payable'], 2):g}.")
    lines += [f"Line: {ln['label']}, billed {ln['billed']}, payable {ln['payable']}" + (f", clause {', '.join(ln['clauses'])}" if ln["clauses"] else "") for ln in cal["ledger"]]
    lines += [f"Signal: {s['code']}: {s['detail']}" for s in r["signals"]] or ["Signals: none."]
    if result.get("person_needed"):
        lines.append("A person decides because: " + "; ".join(result["person_needed"]))
    return "\n".join(lines)


_ABOUT_MONEY = words("amount amounts rupee rupees inr total sum number figure value gap difference deducted deduction cut missing less paid payable billed charge charges bill mean means")


def amount(r: dict, question: str) -> tuple[str, list[str]] | None:
    """"What's 650?": an amount of this claim named without saying which. -> (what it is, clauses), or None when the question is about
    something else or the amount is not one of the claim's. Only looked up in the calculation, so nothing can be made up."""
    cal, rec = r["calculation"], r["recommendation"]
    asked = {n for n in _numbers(question) if n >= 1}
    if not asked or not cal["billed"] or len(words(question) - _ABOUT_MONEY) > 1:              # one odd word may be a typing slip
        return None
    same = lambda a, n: a is not None and abs(a - n) < 0.5
    paid, gap = rec["payable"], cal["billed"] - rec["payable"]
    out, clauses = [], []

    def row(ln: dict) -> str:
        clauses.extend(c for c in ln["clauses"] if c not in clauses)
        return "".join(f" [cl. {c}]" for c in ln["clauses"])

    for n in sorted(asked):
        if same(gap, n):
            out.append(f"{inr(gap)} is the part of the bill that is not payable: billed {inr(cal['billed'])}, payable {inr(paid)}. It is made up of:")
            out += [f"• {ln['label']}: {inr(ln['billed'] - ln['payable'])}" + row(ln) for ln in cal["ledger"] if ln["billed"] - ln["payable"] >= 0.5]
        elif same(cal["billed"], n):
            out.append(f"{inr(n)} is the total billed. Payable: {inr(paid)}.")
        elif same(paid, n):
            out.append(f"{inr(n)} is the amount payable, out of {inr(cal['billed'])} billed.")
        else:
            for ln in cal["ledger"]:
                cut = ln["billed"] - ln["payable"]
                what = "billed for" if same(ln["billed"], n) else "payable for" if same(ln["payable"], n) else "deducted from" if same(cut, n) else None
                if what:
                    out.append(f"{inr(n)} is the amount {what} {ln['label']}: billed {inr(ln['billed'])}, payable {inr(ln['payable'])}." + (row(ln) if cut >= 0.5 else ""))
    return ("\n".join(out), clauses) if out else None


def ask(ctx, claim_id: str, question: str, r: dict | None = None) -> dict:
    """A question no fixed answer covers: from the claim's pages, its record and the policy wording, or "I don't know"."""
    import json

    from .grounding import rank
    from .llm import Usage, answer
    from .report import build_report
    r = r or build_report(ctx, claim_id)
    if found := amount(r, question):
        return {"answer": found[0], "citations": [], "clauses": found[1], "record": True, "grounded": True, "mode": "record", "usage": Usage()}
    result, a = json.loads(ctx.repo.get_claim(claim_id)["result"]), ctx.repo.get_analysis(claim_id)
    pol = ctx.policies.get(result.get("plan") or "")
    ids = list(pol.clauses) if pol else []
    near = [ids[i] for _, i in rank(question, [pol.clauses[c] for c in ids])[:3]] if pol else []
    applied = [c["clause"] for c in r["calculation"]["citations"] if pol and c["clause"] in pol.clauses]
    out = answer(ctx.llm, question, {
        "pages": [{"page": p["idx"] + 1, "type": p["doc_type"], "text": p["text"]} for p in a["pages"]], "fields": {k: v.get("value") for k, v in a["fields"].items()},
        "record": record(r, result), "clauses": {c: pol.clauses[c] for c in dict.fromkeys(applied + near)}, "min_match": ctx.cfg["model"]["answer_min_match"]})
    if out["mode"] == "llm" and SPEAKS_OF_DECISION.search(out["answer"]):
        if out["record"] or out["clauses"]:
            out["answer"] += "\nOn file: " + headline(r)
        else:                                                              # an opinion drawn from the documents alone
            out["answer"], out["clauses"] = decision(r, result)
            out.update(mode="decision", citations=[])
    return out
