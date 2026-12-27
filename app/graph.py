"""LangGraph orchestration.

Two graphs, deliberately different in how they route:

1. CLAIM WORKFLOW (`build_claim_graph`) - extract -> member -> fraud -> adjudicate -> explain -> triage -> persist.
   Routing is DETERMINISTIC code (conditional edges), never an LLM: the same claim must always give the same amount
   and decision, an LLM supervisor would add ~1-3 s and tokens per claim, and nothing here is ambiguous. The graph
   still earns its place: explicit nodes (each timed and retried by the queue), a visible topology, and a triage
   edge that sets the officer-queue lane (fast_track / standard / investigate / reject_review).

2. OFFICER COPILOT (`build_copilot_graph`) - intent router -> specialist -> respond. Questions ARE open-ended, so the
   router uses rules and the assistant's skills (free, ~0 ms); a question none of them knows goes to the model once, together
   with the claim's pages, record and policy clauses. Specialists are grounded in ONE claim; "what-if" re-runs the deterministic rules engine and never asks a model for a number.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import date
from decimal import Decimal
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from rapidfuzz import fuzz

from . import fraud as fraud_mod, reconcile
from .claimdoc import analyze_files
from .grounding import rank
from .explain import ASKS_DECISION, WHAT_IF, ask
from .llm import NoLLM, Usage, locate_fields, review_claim
from .policy import plan_key
from .injection import scan
from .rules import AUTO_OFFICER, Member, adjudicate, decide, detect_care, parse_iso, pick_config, review_reasons, why_a_person


# =============================================================================== claim workflow
class ClaimState(TypedDict, total=False):
    claim_id: str
    row: Any
    ca: Any
    member: Member
    flags: list
    adj: Any
    decision: str
    reason: str
    ledger: list
    llm_usage: Usage
    review: dict
    books: list
    assisted: list         # fields the model pointed to because the parser missed them
    bill_items: list
    orders: list           # text on the pages that tries to instruct the software (app/injection.py)
    lane: str
    base_lane: str         # before the clause review had its say
    review_again: float | None   # seconds until an unfinished review is run again
    timings: dict
    result: dict
    t0: float
    cfg: dict
    scratch: str


log = logging.getLogger("starr.graph")

LANES = {"approve": "fast_track", "partial": "standard", "query": "investigate", "reject": "reject_review"}


def named_clauses(text: str) -> list[str]:
    """Clause numbers a question asks for: "clause 4.2", "clauses 4.1 and 4.2", "cl. 5.1"."""
    found = re.findall(r"\b(?:clauses?|cl\.?|section)\s*((?:\d+\.\d+(?:\s*(?:,|and|&)\s*)?)+)", text, re.I)
    return list(dict.fromkeys(n for part in found for n in re.findall(r"\d+\.\d+", part)))


def _cite(pol, clause: str, cfg: dict) -> dict:
    """Policy clause, or a change-request rule from the rules file (its own `text` is the citation)."""
    if clause in pol.clauses:
        return pol.cite(clause)
    for r in [*(cfg.get("extra_copay_rules") or []), {"id": None, **(cfg.get("day_care") or {})}]:
        if r.get("clause", r.get("id")) == clause:
            return {"clause": clause, "policy": f"Rules {cfg['version']}", "text": r.get("text", r.get("id", "")), "page": 0}
    return pol.cite(clause)


def _network(row) -> bool | None:
    return None if row.get("network") is None else bool(row["network"])


def _review_facts(s: "ClaimState", pol) -> dict:
    """What the model needs to judge the clauses. No name, policy number or hospital: it is sent outside."""
    f, adj, m = s["ca"].fields, s["adj"], s["member"]
    adm, dis, start = parse_iso(f["admission_date"]["value"]), parse_iso(f["discharge_date"]["value"]), m.first_policy_start
    bill = s["ca"].bill
    room = {k: bill.fields[k].value for k in ("room_type", "room_rate", "room_days") if bill and k in bill.fields}
    return {"plan": pol.plan if pol else None, "diagnosis": f["diagnosis"]["value"], "procedure": f["procedure"]["value"],
            "claim type": adj.claim_type, "stay": "day care" if adj.care == "daycare" else "inpatient", "admitted": adm, "discharged": dis, "first policy start date": start,
            "days of cover before admission": (adm - start).days if adm and start else None,
            "months of cover before admission": (adm.year - start.year) * 12 + adm.month - start.month - (adm.day < start.day) if adm and start else None,
            "age at admission": adj.age_at_admission, "sum insured": m.sum_insured, "room type": room.get("room_type"),
            "room rent billed per day": room.get("room_rate"), "room days": room.get("room_days")}


def _in_force(pol, waived: list[str]) -> dict[str, str]:
    """The policy clauses that count for this claim: a day care claim may have some of them waived."""
    return {c: t for c, t in pol.clauses.items() if c not in waived} if pol else {}


def _comparable(adj) -> set[str] | None:
    """Which clauses the engine really decided on. A rejected claim stops at one clause; with facts missing it decided on none."""
    if adj.missing_facts:
        return set()
    return {adj.reject_clause} if adj.reject_clause else None


def _lane(base: str, ctl: dict, review: dict, assisted: list, orders: list) -> str:
    """A clean claim leaves the fast lane when the model found a field, disagrees or has not answered, or a page gives orders."""
    if base == "fast_track" and (assisted or orders or (ctl["disagreement_leaves_fast_track"] and review["notes"])
                                 or (ctl["no_review_leaves_fast_track"] and review["status"] in ("unavailable", "pending"))):
        return "standard"
    return base


REVIEW_TRIES = 10


def _next_try(ctx, review: dict) -> float | None:
    """Seconds until an unfinished review is run again. A rate limit never uses up a try; other failures do, and after ten a person
    decides without it. Marks the review as pending. None = nothing more to do."""
    if review["status"] != "unavailable":
        return None
    limit = getattr(ctx.llm, "blocked_until", 0.0) - time.monotonic()
    tries = review.get("tries", 0) + (0 if limit > 0 else 1)
    review["tries"] = tries
    if tries >= REVIEW_TRIES:
        return None
    review["status"] = "pending"
    return limit + 1 if limit > 0 else min(6 * 3600.0, 30.0 * 2 ** tries)


def officer_agent(ctx, claim_id: str, decision: str, payable: int, reason: str, version: str) -> None:
    """Confirm the recommendation without a person. A person can still override it, with a reason, like any decision."""
    from .soap import push_decision

    repo = ctx.repo
    if not repo.auto_decide(claim_id, decision, payable, AUTO_OFFICER):
        return                                                                 # a person got there first
    repo.audit(claim_id, AUTO_OFFICER, "officer.auto_decided", {"final": {"decision": decision, "payable": payable}, "reason": reason, "rules_version": version})
    if ctx.core is not None and ctx.settings.soap_push_decisions:
        try:
            repo.update(claim_id, push_state=push_decision(repo, ctx.core, claim_id, decision, payable, reason, 0)["state"])
        except Exception as e:                                                 # the decision stands; the outbox keeps it for another try
            repo.update(claim_id, push_state="failed")
            log.warning("automatic decision for %s not pushed yet: %s", claim_id, e)


def finish_review(ctx) -> bool:
    """Run one clause review that could not be finished when its claim was processed, usually because the model's free limit was
    reached. No review is skipped: the claim waits for a person until this is done, then the officer agent may decide it."""
    import json

    row = ctx.repo.lease_review()
    if row is None:
        return False
    cid, res = row["claim_id"], json.loads(row["result"])
    todo, old = res["review_input"], res["clause_review"]
    cfg = next((c for c in ctx.all_cfgs if c["version"] == res["rules_version"]), ctx.cfg)
    pol = ctx.policies.get(res["plan"] or "")
    explained, review, usage = review_claim(ctx.llm, res["ledger"], _in_force(pol, res.get("waived_clauses") or []), todo["facts"], sections=cfg["model"]["review_sections"],
                                             compare=None if todo["compare"] is None else set(todo["compare"]))
    review["tries"] = old.get("tries", 0)
    again = _next_try(ctx, review)
    before = review_reasons(res["decision"], todo["reject_clause"], old)
    res.update(clause_review=review, lane=_lane(todo["lane"], cfg["model"], review, res["assisted_fields"], res["document_instructions"]),
               person_needed=[w for w in res["person_needed"] if w not in before] + review_reasons(res["decision"], todo["reject_clause"], review),
               cost_inr=round(res["cost_inr"] + usage.cost_inr(*ctx.llm.inr_per_mtok), 4))
    if again is None:
        for d, ex in zip(res["ledger"], explained):
            d.update(explanation=ex["text"], quotes=ex["quotes"], llm_assisted=ex["assisted"])
        res.pop("review_input")
    if not ctx.repo.save_review(cid, row["received_at"], res, again):
        return True
    if again is None:
        ctx.repo.audit(cid, "system", "clause_review.finished", {k: review[k] for k in ("status", "model", "notes")} | {"decided_before": row["final_decision"]})
        if not res["person_needed"]:
            officer_agent(ctx, cid, res["decision"], res["payable_amount"], res["reason"], res["rules_version"])
    return True


def build_claim_graph(ctx):
    from .pipeline import _eyes, jsonable, resolve_member       # late import: pipeline imports this module

    st, repo = ctx.settings, ctx.repo

    def extract(s: ClaimState) -> ClaimState:
        import json
        from pathlib import Path

        from .storage import materialize, jpeg_of

        scratch = Path(s["scratch"])
        row = repo.get_claim(s["claim_id"])
        refs = json.loads(row["files"])
        files = [materialize(ctx.blobs, r, scratch, i) for i, r in enumerate(refs)]        # originals fetched into scratch
        ca = analyze_files(s["claim_id"], files, scratch, st.ocr_langs, st.ocr_dpi,
                           lambda step, d, t: repo.set_progress(s["claim_id"], step, d, t), ocr_cache=ctx.ocr_cache)
        pages = []
        for p in ca.pages:
            op = ca.ocr_pages[p.index]
            key = f"pages/{ca.page_hashes[p.index]}.jpg"                                  # content-addressed: identical pages stored once
            if not ctx.blobs.exists(key):
                ctx.blobs.put_bytes(key, jpeg_of(Path(op.image_path), st.page_jpeg_quality), "image/jpeg")
            fi, pn = ca.page_src[p.index]
            pages.append({"idx": p.index, "file": op.file, "sha": ca.page_hashes[p.index], "doc_type": p.doc_type, "image_key": key,
                          "src_ref": refs[fi], "src_page": pn, "width": op.width, "height": op.height})
        repo.save_pages(s["claim_id"], pages)
        orders = [hit for p in ca.pages for hit in scan(ca.ocr_pages[p.index].text, p.index + 1)]
        if orders:
            repo.audit(s["claim_id"], "system", "security.instructions_in_document", {"found": orders[:10]})
        assisted, usage = _recover(ca) if ctx.cfg["model"]["recover_missed_fields"] else ([], Usage())
        repo.audit(s["claim_id"], "system", "extracted", {"pages": len(ca.pages), "types": [p.doc_type for p in ca.pages], "located_by_model": assisted})
        return {"row": row, "ca": ca, "timings": dict(ca.timings), "assisted": assisted, "orders": orders, "llm_usage": usage}

    def _recover(ca) -> tuple[list[str], Usage]:
        """Fields the parser missed that the model can point to on a page. The quote gives the place to highlight."""
        from .extract import Ev

        wanted = [k for k in ("patient_name", "admission_date", "discharge_date", "diagnosis") if not ca.fields[k]["value"]]
        found, usage = locate_fields(ctx.llm, wanted, [{"page": p.index + 1, "type": p.doc_type, "text": ca.ocr_pages[p.index].text} for p in ca.pages])
        for k, hit in found.items():
            i = hit["page"] - 1
            line = max(ca.ocr_pages[i].lines, key=lambda ln: fuzz.ratio(ln.text.lower(), hit["quote"].lower()))
            ca.fields[k] = {"value": hit["value"], "ev": Ev(i, line.bbox, line.text, line.conf).asdict(),
                            "inferred": "found by the AI model, its quote is on the page"}
        return sorted(found), usage

    def member(s: ClaimState) -> ClaimState:
        t = time.perf_counter()
        repo.set_progress(s["claim_id"], "member", 0, 1)
        m = resolve_member(ctx, s["row"]["policy_number"], s["ca"])
        return {"member": m, "timings": {**s["timings"], "member_s": round(time.perf_counter() - t, 3)}}

    def fraud(s: ClaimState) -> ClaimState:
        t = time.perf_counter()
        repo.set_progress(s["claim_id"], "fraud", 0, 1)
        flags = fraud_mod.run_checks(s["ca"], s["member"], repo.other_bills(s["claim_id"], before=s["row"]["received_at"], sig=fraud_mod.bill_signature(s["ca"]), page_hashes=s["ca"].page_hashes))
        return {"flags": flags, "timings": {**s["timings"], "fraud_s": round(time.perf_counter() - t, 3)}}

    def adjudicate_node(s: ClaimState) -> ClaimState:
        t = time.perf_counter()
        repo.set_progress(s["claim_id"], "adjudicate", 0, 1)
        ca = s["ca"]
        items, room = [], {}
        for b in ca.bills:
            for it in b.items:
                items.append({"label": it.label, "category": it.category, "amount": it.amount,
                              "evidence": it.ev.asdict() if it.ev else None, "corrected": it.corrected})
        with_room = next((b for b in ca.bills if "room_rate" in b.fields), ca.bill)
        if with_room:
            for k in ("room_type", "room_rate", "room_days"):
                if k in with_room.fields:
                    room[k.split("_", 1)[1]] = with_room.fields[k].value
        disch = ca.by_type("discharge")
        age_f = (ca.bill.fields.get("age") if ca.bill else None) or (disch[0].fields.get("age") if disch else None)
        dx, proc = ca.fields["diagnosis"]["value"], ca.fields["procedure"]["value"]
        cfg = pick_config(ctx.all_cfgs, ctx.cfg, ca.fields["admission_date"]["value"], st.rule_mode)
        care = detect_care(cfg, "\n".join([*(ca.ocr_pages[p.index].text for p in disch), dx or "", proc or ""]),
                           ca.fields["admission_date"]["value"], ca.fields["discharge_date"]["value"])
        adj = adjudicate(items=items, room=room, admission=ca.fields["admission_date"]["value"],
                         discharge=ca.fields["discharge_date"]["value"], diagnosis=dx, procedure=proc,
                         printed_age=age_f.value if age_f else None, member=s["member"], policies=ctx.policies, cfg=cfg,
                         eyes=_eyes(f"{dx or ''} {proc or ''}"), network=_network(s["row"]), care=care)
        billed = ca.fields["total_billed"]["value"] or Decimal(0)
        books = reconcile.bills(ca, room_limit="4.1" not in adj.waived) + reconcile.ledger(adj, billed)                    # nothing is paid on numbers that do not agree
        adj.missing_facts += reconcile.open_facts(books)
        filed, other = s["row"]["policy_number"], fraud_mod.other_policy(ca, s["row"]["policy_number"])
        if other:
            adj.missing_facts.append("policy_match")
        decision, reason = decide(adj, [f.code for f in s["flags"]], cfg, billed)
        if other:
            reason = f"Filed under policy {filed}, but page {other['page']} ({other['type']}) shows {other['number']}" + (f"; {reason}" if s["flags"] else "")
        return {"cfg": cfg, "bill_items": items, "adj": adj, "decision": decision, "reason": reason, "books": books,
                "timings": {**s["timings"], "adjudicate_s": round(time.perf_counter() - t, 3)}}

    def explain(s: ClaimState) -> ClaimState:
        t = time.perf_counter()
        pol = ctx.policies.get(s["adj"].plan or "")
        clause_texts = _in_force(pol, s["adj"].waived)
        ledger = [ln.asdict() for ln in s["adj"].lines]
        repo.set_progress(s["claim_id"], "explain", 0, 1)
        explained, review, usage = review_claim(ctx.llm, ledger, clause_texts, _review_facts(s, pol), compare=_comparable(s["adj"]),
                                                 sections=s["cfg"]["model"]["review_sections"])
        again = _next_try(ctx, review)
        first = s["llm_usage"]
        usage = Usage(usage.input_tokens + first.input_tokens, usage.output_tokens + first.output_tokens)
        for d, ex in zip(ledger, explained):
            d.update(explanation=ex["text"], quotes=ex["quotes"], llm_assisted=ex["assisted"])
        return {"ledger": ledger, "llm_usage": usage, "review": review, "review_again": again,
                "timings": {**s["timings"], "explain_s": round(time.perf_counter() - t, 3)}}

    def triage(s: ClaimState) -> ClaimState:
        """Deterministic routing: which officer lane does this claim go to?"""
        base = "investigate" if s["flags"] else LANES[s["decision"]]
        if base == "fast_track" and any(getattr(pg, "script", "latin") != "latin" for pg in s["ca"].pages):
            base = "standard"                      # Hindi pages are read with lower certainty: a person always looks first
        return {"base_lane": base, "lane": _lane(base, s["cfg"]["model"], s["review"], s["assisted"], s["orders"])}

    def route_after_triage(s: ClaimState) -> str:
        return "needs_officer" if s["lane"] in ("investigate", "reject_review") else "clean"

    def mark_officer(s: ClaimState) -> ClaimState:
        ctx.repo.audit(s["claim_id"], "system", "triage.officer_review", {"lane": s["lane"], "reason": s["reason"]})
        return {}

    def persist(s: ClaimState) -> ClaimState:
        from .pipeline import COST_INR_PER_SEC

        ca, adj, flags = s["ca"], s["adj"], s["flags"]
        f = ca.fields
        tb = f["total_billed"]["value"]
        pol = ctx.policies.get(adj.plan or "")
        timings = dict(s["timings"])
        timings["total_s"] = round(time.perf_counter() - s["t0"], 3)
        usage = s["llm_usage"]
        cost = {"ocr_compute_inr": round(timings["total_s"] * st.cost_inr_per_sec, 4),
                "llm_inr": round(usage.cost_inr(*ctx.llm.inr_per_mtok), 4), "llm_tokens": [usage.input_tokens, usage.output_tokens]}
        cost["total_inr"] = round(cost["ocr_compute_inr"] + cost["llm_inr"], 4)
        timings["cost"] = cost
        result = {
            "decision": s["decision"], "payable_amount": int(adj.payable),
            "fields": {"patient_name": f["patient_name"]["value"], "admission_date": f["admission_date"]["value"],
                       "discharge_date": f["discharge_date"]["value"], "diagnosis": f["diagnosis"]["value"],
                       "total_billed": jsonable(tb) if tb is not None else None},
            "fraud_flags": sorted({fl.code for fl in flags}), "reason": s["reason"],
            "citations": [_cite(pol, c, s["cfg"]) for c in adj.clauses] if pol else [],
            "ledger": s["ledger"], "trace": adj.trace, "flags": [fl.asdict() for fl in flags],
            "plan": adj.plan, "claim_type": adj.claim_type, "age_at_admission": adj.age_at_admission,
            "care": adj.care, "care_reason": adj.care_reason, "waived_clauses": adj.waived, "network": _network(s["row"]), "reconciliation": s["books"],
            "member_source": s["member"].source, "missing_facts": sorted(set(adj.missing_facts)),
            "clause_review": s["review"], "assisted_fields": s["assisted"], "document_instructions": s["orders"][:10], "rules_version": s["cfg"]["version"], "lane": s["lane"], "cost_inr": cost["total_inr"],
            "ocr_corrections": [{"label": i["label"], "amount": float(i["amount"])} for i in s["bill_items"] if i.get("corrected")],
            "needs_review": s["lane"] in ("investigate", "reject_review"),
        }
        result["person_needed"] = why_a_person(s["decision"], adj, s["cfg"], billed=Decimal(str(tb or 0)), review=s["review"], assisted=s["assisted"],
                                               member_source=s["member"].source, latin=all(getattr(p, "script", "latin") == "latin" for p in ca.pages), flags=flags, orders=s["orders"],
                                               nights=(dis - adm).days if (adm := parse_iso(f["admission_date"]["value"])) and (dis := parse_iso(f["discharge_date"]["value"])) else None)
        if s["review_again"] is not None:
            compare = _comparable(adj)
            result["review_input"] = {"facts": _review_facts(s, pol), "compare": None if compare is None else sorted(compare), "lane": s["base_lane"],
                                      "reject_clause": adj.reject_clause}
        from . import outcome as outcome_mod
        result["outcome"] = outcome_mod.build(tb, adj.payable, s["decision"], s["reason"], result["fraud_flags"], sorted(set(adj.missing_facts)))
        analysis = {
            "fields": jsonable(ca.fields),
            "pages": [{"idx": p.index, "file": ca.ocr_pages[p.index].file, "doc_type": p.doc_type, "score": p.type_score, "script": getattr(p, "script", "latin"),
                       "ocr_conf": round(sum(l.conf for l in ca.ocr_pages[p.index].lines) / max(1, len(ca.ocr_pages[p.index].lines)), 1),
                       "src_page": ca.page_src[p.index][1] if getattr(ca, "page_src", None) else None,
                       "width": ca.ocr_pages[p.index].width, "height": ca.ocr_pages[p.index].height,
                       "fields": {k: {"value": jsonable(v.value), "ev": v.ev.asdict() if v.ev else None, "conf": v.conf} for k, v in p.fields.items()},
                       "uncertain": p.uncertain, "text": ca.ocr_pages[p.index].text} for p in ca.pages],
        }
        m = s["member"]
        repo.register_bill(s["claim_id"], fraud_mod.bill_signature(ca), ca.page_hashes)
        repo.finish(s["claim_id"], jsonable(result), analysis,
                    jsonable({"plan": m.plan, "sum_insured": m.sum_insured, "dob": m.dob,
                              "first_policy_start": m.first_policy_start, "source": m.source}),
                    [fl.asdict() for fl in flags], s["cfg"]["version"], timings)
        repo.audit(s["claim_id"], "system", "recommended",
                   {"decision": s["decision"], "payable": result["payable_amount"], "flags": result["fraud_flags"],
                    "rules_version": s["cfg"]["version"], "lane": s["lane"], "reason": s["reason"],
                    "clause_review": {k: s["review"][k] for k in ("status", "model", "notes")}})
        if s["review_again"] is not None:
            repo.review_later(s["claim_id"], s["review_again"])
        if not result["person_needed"]:
            officer_agent(ctx, s["claim_id"], s["decision"], result["payable_amount"], s["reason"], s["cfg"]["version"])
        return {"result": result, "timings": timings}

    g = StateGraph(ClaimState)
    for name, fn in (("extract", extract), ("member", member), ("fraud", fraud), ("adjudicate", adjudicate_node),
                     ("explain", explain), ("triage", triage), ("officer_lane", mark_officer), ("persist", persist)):
        g.add_node(name, fn)
    g.add_edge(START, "extract")
    g.add_edge("extract", "member")
    g.add_edge("member", "fraud")
    g.add_edge("fraud", "adjudicate")
    g.add_edge("adjudicate", "explain")
    g.add_edge("explain", "triage")
    g.add_conditional_edges("triage", route_after_triage, {"needs_officer": "officer_lane", "clean": "persist"})
    g.add_edge("officer_lane", "persist")
    g.add_edge("persist", END)
    return g.compile(name="claim_workflow")


# ================================================================================ officer copilot
class CopilotState(TypedDict, total=False):
    claim_id: str
    question: str
    intent: str
    route_mode: str        # rule | skill | open question
    answer: str
    citations: list
    detail: dict
    cost_inr: float


INTENT_RULES: list[tuple[str, re.Pattern]] = [
    ("what_if", re.compile(WHAT_IF, re.I)),
    ("explain_line", re.compile(r"\b(gap|shortfall|short ?paid|under ?paid|deductions?|deducted)\b|\b(difference|balance)\b.*\b(bill|billed|paid|payable|amount)\b"
                                r"|\b(bill|billed|paid|payable|amount)\b.*\b(difference|balance)\b", re.I)),
    ("decision", re.compile("|".join(f"(?:{p})" for p in ASKS_DECISION), re.I)),
    ("fraud_why", re.compile(r"\b(flag|flagged|fraud|suspicious|duplicate|mismatch|tamper|forg)", re.I)),
    ("explain_line", re.compile(r"\b(why|how)\b.*\b(deduct|reduc|payable|paid|pay|capped|cut|lower|less|disallow|not payable|amount|proportion)|\bexplain\b|\bcalculation\b|\bbreak ?down\b", re.I)),
    ("policy", re.compile(r"\bclause\b|\bclauses\s+\d|\bpolicy\b|\bwaiting period\b|\bco-?pay\b|\bsub-?limit\b|\bexclusion\b|\bcovered\b|\bcoverage\b|\bwording\b|\broom rent limit\b", re.I)),
    ("doc_qa", re.compile(r"\b(who|when|which|where|what)\b.*\b(name|date|admit|admitted|discharge|diagnos|doctor|hospital|bill|procedure|age|dob|lab)", re.I)),
]


KEYWORD_CLAUSES = [
    (r"co-?pay|copayment|cost sharing", ["6.1"]), (r"waiting|initial|specific", ["3.1", "3.2"]), (r"room|icu|proportion", ["4.1", "4.2"]),
    (r"cataract|sub-?limit", ["4.3"]), (r"non-?payable|admission kit|toiletr|gloves|attendant|documentation|telephone|cosmetic charges", ["5.1"]),
    (r"exclu|self-?inflicted|outside india|cosmetic treat", ["5.2"]), (r"fraud|duplicate|altered|inconsistent|misrepresent", ["7.4"]),
    (r"sum insured|maximum", ["1.3"]), (r"submit|documents? required|within \d+ days|payment is made|settle", ["7.1", "7.3"]),
    (r"hospitali[sz]ation|24 hours|day ?care", ["1.1"]), (r"network", ["1.2"]), (r"cover|inpatient|in-patient", ["2.1"]),
]


def classify_intent(question: str) -> tuple[str, str]:
    """-> (intent, how it was chosen). Rules first, then the officer assistant's skills, so both chats understand the same questions.
    Anything else is `doc_qa`: the model reads the question together with the pages, the record and the policy, in one call."""
    from . import skills as sk, skills_builtin  # noqa: F401  (registers the built-ins)
    for name, rx in INTENT_RULES:
        if rx.search(question):
            return name, "rule"
    for s in sorted(sk.REGISTRY.values(), key=lambda s: s.priority):
        if s.scope == "claim" and any(p.search(question) for p in s.patterns):
            return s.name, "skill"
    return "doc_qa", "open question"


def build_copilot_graph(ctx):
    import json

    from . import skills as sk
    from .assistant import SkillContext
    sk.load_dir(ctx.settings.skills_dir)

    def load(cid: str) -> dict:
        row = ctx.repo.get_claim(cid)
        if not row or not row["result"]:
            raise KeyError(f"claim {cid} not processed")
        return {"row": row, "result": json.loads(row["result"]), "analysis": ctx.repo.get_analysis(cid),
                "member": json.loads(row["member"] or "{}")}

    def router(s: CopilotState) -> CopilotState:
        intent, mode = classify_intent(s["question"])
        return {"intent": intent, "route_mode": mode, "cost_inr": 0.0}

    def pick(s: CopilotState) -> str:
        return s["intent"] if s["intent"] in ("explain_line", "policy", "fraud_why", "what_if", "doc_qa") else "skill"

    def skill_node(s: CopilotState) -> CopilotState:
        load(s["claim_id"])                                               # not processed yet: say so
        out = sk.REGISTRY[s["intent"]].handler(SkillContext(ctx, s["question"], s["claim_id"], [s["claim_id"]], "copilot"))
        return {"answer": out.answer, "citations": [{k: x[k]} for x in out.sources for k in ("page", "clause") if k in x], "detail": {}}

    def explain_line_node(s: CopilotState) -> CopilotState:
        d = load(s["claim_id"])
        ledger = d["result"]["ledger"]
        q = s["question"].lower()
        named = [ln for ln in ledger if fuzz.partial_ratio(ln["label"].lower(), q) >= 85]
        lines = named or [ln for ln in ledger if ln["payable"] < ln["billed"] - 0.005]
        if not lines:
            return {"answer": f"Every line is payable in full. Payable INR {d['result']['payable_amount']}.", "citations": [], "detail": {}}
        billed, payable = sum(ln["billed"] for ln in ledger), d["result"]["payable_amount"]
        out = [] if named else [f"Billed INR {billed:,.0f}, payable INR {payable:,.0f}: INR {billed - payable:,.0f} is not payable."]
        out += [f"- {ln['label']}: billed {ln['billed']:,.0f}, payable {ln['payable']:,.2f}. {ln.get('explanation') or ln['reason']}" for ln in lines]
        cl = sorted({c for ln in lines for c in ln["clauses"]})
        return {"answer": "\n".join(out), "citations": [{"clause": c} for c in cl], "detail": {"lines": lines}}

    def policy_node(s: CopilotState) -> CopilotState:
        d = load(s["claim_id"])
        pol = ctx.policies.get(d["result"].get("plan") or "")
        if not pol:
            return {"answer": "The plan for this claim is not known, so I cannot quote its policy wording.", "citations": []}
        q = s["question"].lower()
        named = named_clauses(q)                               # a clause asked for by its number is that clause, or a plain "no such clause"
        if named and not any(c in pol.clauses for c in named):
            return {"answer": f"{pol.title} has no clause {', '.join(named)}.", "citations": []}
        hits = [c for c in named if c in pol.clauses]
        for rx, clauses in KEYWORD_CLAUSES if not hits else ():  # then the deterministic keyword -> clause map
            if re.search(rx, q):
                hits += [c for c in clauses if c in pol.clauses and c not in hits]
        if not hits:
            ids = list(pol.clauses)
            hits = [ids[i] for share, i in rank(q, [pol.clauses[c] for c in ids])[:2] if share >= 0.5]
        if not hits:
            return doc_node(s)
        hits = hits[:3]
        return {"answer": "\n".join(f"Clause {c} ({pol.title}): {pol.clauses[c]}" for c in hits),
                "citations": [pol.cite(c) for c in hits]}

    def fraud_node(s: CopilotState) -> CopilotState:
        d = load(s["claim_id"])
        flags = d["result"].get("flags", [])
        if not flags:
            return {"answer": f"No fraud or quality signals were raised on this claim. Decision: {d['result']['decision']}.", "citations": []}
        return {"answer": "\n".join(f"- {f['code']}: {f['detail']}" for f in flags) + "\nEach flag links to the page region it came from in the claim view.",
                "citations": [e for f in flags for e in f.get("evidence", [])]}

    def what_if_node(s: CopilotState) -> CopilotState:
        d = load(s["claim_id"])
        q = s["question"].lower()
        m = d["member"]
        member = Member(plan=m.get("plan"), sum_insured=Decimal(str(m["sum_insured"])) if m.get("sum_insured") else None,
                        dob=parse_iso(m.get("dob")), first_policy_start=parse_iso(m.get("first_policy_start")), source=m.get("source", ""))
        changes = []
        mp = re.search(r"\b(smart|family|senior)\b", q)
        if mp:
            member.plan, _ = mp.group(1), changes.append(f"plan = {mp.group(1)}")
        ma = re.search(r"\bage\s*(?:was|is|of)?\s*(\d{2,3})\b|\b(\d{2,3})\s*(?:years|yrs|year old)", q)
        printed_age = None
        if ma:
            printed_age = int(ma.group(1) or ma.group(2))
            member.dob = None
            changes.append(f"age = {printed_age}")
        bill_pg = next((p for p in d["analysis"]["pages"] if p["doc_type"] == "bill"), None)
        room = {}
        if bill_pg:
            f = bill_pg["fields"]
            room = {"type": f.get("room_type", {}).get("value", "normal"), "rate": Decimal(str(f["room_rate"]["value"])) if "room_rate" in f else None,
                    "days": f.get("room_days", {}).get("value")}
        rescale_room = False
        mr = re.search(r"room\D{0,25}?(\d[\d,]*)\s*(?:/|per)?\s*(?:day|night)?", q)
        if mr and room.get("rate") is not None:
            room["rate"] = Decimal(mr.group(1).replace(",", ""))
            changes.append(f"room rate = {room['rate']}/day")
            rescale_room = True
        if re.search(r"\bicu\b", q):
            room["type"] = "icu"
            changes.append("room = ICU")
        network, care = _network(d["row"]), (d["result"].get("care") or "inpatient", d["result"].get("care_reason") or "")
        if re.search(r"\bnetwork\b", q):
            network = not re.search(r"\bnon.?network|\b(not|outside|out)\b[\w\s]{0,12}\bnetwork", q)
            changes.append("network hospital" if network else "hospital outside the network")
        if re.search(r"\bday.?care\b", q):
            care = ("daycare", "asked in this question")
            changes.append("day care")
        elif re.search(r"\bin.?patient\b", q):
            care = ("inpatient", "")
            changes.append("inpatient")
        if not changes:
            return {"answer": "I can re-run the rules for: a different plan (smart/family/senior), age, room rate per day, ICU, day care or inpatient, or a hospital in or outside the network. Try e.g. 'what if the room was 4000 per day?'.", "citations": []}
        items = [{"label": ln["label"], "category": ln["category"], "amount": Decimal(str(ln["billed"]))} for ln in d["result"]["ledger"]]
        if rescale_room and room.get("days"):                      # the room-rent line moves with the rate
            for it in items:
                if it["category"] == "room_rent":
                    it["amount"] = room["rate"] * int(room["days"])
        fields = d["result"]["fields"]
        adj = adjudicate(items=items, room=room, admission=fields["admission_date"], discharge=fields["discharge_date"],
                         diagnosis=fields["diagnosis"], procedure=None, printed_age=printed_age, member=member,
                         policies=ctx.policies, network=network, care=care,
                         cfg=next((c for c in ctx.all_cfgs if c["version"] == d["result"].get("rules_version")), ctx.cfg))
        before = d["result"]["payable_amount"]
        return {"answer": f"With {', '.join(changes)}: payable would be INR {int(adj.payable):,} (currently INR {before:,}). "
                          f"Computed by the rules engine, not the language model.\n" + "\n".join(adj.trace),
                "citations": [{"clause": c} for c in adj.clauses], "detail": {"before": before, "after": int(adj.payable)}}

    def doc_node(s: CopilotState) -> CopilotState:
        load(s["claim_id"])
        out = ask(ctx, s["claim_id"], s["question"])
        return {"answer": out["answer"], "citations": [{"page": c} for c in out["citations"]] + [{"clause": c} for c in out.get("clauses") or []],
                "cost_inr": s.get("cost_inr", 0) + out["usage"].cost_inr(*ctx.llm.inr_per_mtok), "detail": {"mode": out["mode"], "grounded": out["grounded"], "note": out.get("note"), "asked_model": out.get("asked_model", False)}}

    def respond(s: CopilotState) -> CopilotState:
        return {"answer": s["answer"]}

    g = StateGraph(CopilotState)
    g.add_node("router", router)
    for n, fn in (("explain_line", explain_line_node), ("policy", policy_node), ("fraud_why", fraud_node),
                  ("what_if", what_if_node), ("doc_qa", doc_node), ("skill", skill_node), ("respond", respond)):
        g.add_node(n, fn)
    g.add_edge(START, "router")
    g.add_conditional_edges("router", pick, {k: k for k in ("explain_line", "policy", "fraud_why", "what_if", "doc_qa", "skill")})
    for n in ("explain_line", "policy", "fraud_why", "what_if", "doc_qa", "skill"):
        g.add_edge(n, "respond")
    g.add_edge("respond", END)
    return g.compile(name="officer_copilot")
