"""Built-in assistant skills. Answers are assembled from a claim's evidence pack (app/report.py). Only `ask_documents` may use a
model, and its answer is checked against the claim's pages (app/grounding.py) before anyone sees it."""
from __future__ import annotations

import json
import re
import time
from urllib.parse import quote

from . import explain
from .skills import REGISTRY, SkillResult, skill

inr = lambda n: "₹" + f"{float(n):,.2f}".rstrip("0").rstrip(".") if n is not None else "-"
ago = lambda ts: "-" if not ts else (lambda d: f"{d / 60:.0f} min" if d < 5400 else f"{d / 3600:.1f} h" if d < 172800 else f"{d / 86400:.1f} d")(time.time() - ts)


def _unfinished(r: dict) -> SkillResult | None:
    if "fields" not in r:
        return SkillResult(f"Claim {r['claim_id']} is {r['status']}; there is no extracted data or calculation yet.", followups=["audit trail"])
    return None


def _previews(cid: str, r: dict, docs: list[dict]) -> list[dict]:
    """What the officer chatbot shows as pictures: every page read, then the original files (opening one is audited)."""
    return ([{"type": "page", "claim": cid, "page": p["idx"] + 1, "label": p["doc_type"], "image": f"/api/claims/{quote(cid, safe='')}/pages/{p['idx']}/image"} for p in r["pages"]] +
            [{"type": d["name"], "claim": cid, "url": d["url"]} for d in docs if d["available"]])


@skill("claim_summary", "Case file for a claim or patient: status, documents, prescriptions, payable, signals, latest activity", [r"\b(summar\w*|overview|status|tell me about|what happened|details|about|case|file)\b"], priority=90)
def claim_summary(sc):
    r = sc.report(sc.claim_id)
    if (u := _unfinished(r)):
        return u
    f = {x["key"]: x["value"] for x in r["fields"]}
    rec, cal, fin = r["recommendation"], r["calculation"], r["final"]
    head = (f"{r['claim_id']} · {f.get('patient_name') or 'patient not read'} · policy {r.get('policy_number') or '-'}\n"
            f"Status: {r['status']}" + (f" · officer decision {fin['decision']} {inr(fin['payable'])} by {fin['officer']}" if fin else f" · awaiting an officer (copilot: {rec['decision']}, lane {rec['lane']})"))
    stay = f"Stay: {f.get('diagnosis') or 'diagnosis not read'}, admitted {f.get('admission_date') or '-'} → discharged {f.get('discharge_date') or '-'}"
    word = {"approve": "APPROVE", "partial": "PARTIAL", "reject": "REJECT", "query": "INVESTIGATE (an officer must check it first)"}.get(rec["decision"], rec["decision"])
    money = f"Recommended decision: {word}" + f"\nMoney: billed {inr(cal['billed'])}, payable {inr(rec['payable'])}" + (f", {inr(cal['billed'] - rec['payable'])} deducted ({rec['reason']})" if rec['payable'] < (cal['billed'] or 0) - 0.005 else "")
    docs = sc.documents(sc.claim_id)
    by: dict[str, list[int]] = {}
    for p in r["pages"]:
        by.setdefault(p["doc_type"], []).append(p["idx"] + 1)
    kinds = ", ".join(f"{k} (p. {', '.join(map(str, v))})" for k, v in by.items()) or "none"
    kb = sc.ctx.repo.kb_for_claim(sc.claim_id)
    if kb:
        meds = [m for k in kb for m in k["meds"]]
        rxline = ("Prescribed (read from the prescription, " + f"{kb[0]['doctor'] or 'doctor not read'}): " +
                  "; ".join(" ".join(str(x) for x in (m["name"] or "unrecognised", m["strength"], m["frequency"], m["duration"]) if x) for m in meds) +
                  ". Ask “prescription” for the scanned lines and OCR fixes.") if meds else "Prescriptions: page received but no medicine line could be read; open the original."
    else:
        rxline = "Prescriptions: none received."
    sig = ("Signals: " + "; ".join(f"{x['code']} ({x['detail']})" for x in r["signals"])) if r["signals"] else "Signals: none"
    last = "\n".join(f"  • {a['action']}" + (f" by {a['actor']}" if a['actor'] not in ('system',) else "") for a in [x for x in r["audit"] if not x["action"].startswith("assistant.") and not x["action"].endswith("_viewed")][-5:])
    txt = "\n".join([head, stay, money, f"Documents: {kinds}", rxline, sig,
                     f"Reading confidence: {r['confidence']['level']}", "Latest activity:\n" + last]).replace("\n\n", "\n")
    return SkillResult(txt, [{"type": "claim", "claim": sc.claim_id}, *_previews(sc.claim_id, r, docs)], ["policy calculation", "fraud signals", "confidence", "audit trail", "receipts"])


@skill("decision", "Why a claim was approved, reduced, rejected or queried, by whom, and the clause it rests on", explain.ASKS_DECISION, priority=12)
def decision(sc):
    r = sc.report(sc.claim_id)
    if (u := _unfinished(r)):
        return u
    import json as _j
    txt, clauses = explain.decision(r, _j.loads(sc.ctx.repo.get_claim(sc.claim_id)["result"]))
    return SkillResult(txt, [{"type": "claim", "claim": sc.claim_id}] + [{"type": "clause", "claim": sc.claim_id, "clause": c} for c in clauses],
                       ["policy calculation", "fraud signals", "audit trail"])


def _med_line(m: dict) -> str:
    bits = [m["name"] or "unrecognised drug", m["strength"], m["frequency"], m["duration"]]
    txt = " · ".join(str(x) for x in bits if x)
    flags = ""
    if m["unreadable"]:
        flags += " — could not read: " + ", ".join(m["unreadable"])
    if m["fixes"]:
        flags += " — OCR fixes: " + "; ".join(m["fixes"])
    return f"• {txt}  [line as scanned: “{m['raw']}”]{flags}"


@skill("prescriptions", "What was prescribed (from the prescription knowledge base), doctor, hospital, and the pharmacy lines on the bill", [r"prescri|medicin|medication|dosage|\brx\b|\bdrugs?\b|pharmacy|tablet"], priority=18)
def prescriptions(sc):
    rows = sc.ctx.repo.kb_for_claim(sc.claim_id)
    r = sc.report(sc.claim_id)
    if not rows:
        return SkillResult(f"No prescription was received for {sc.claim_id}." if "pages" in r else f"{sc.claim_id} has no analysed documents yet.", followups=["documents"])
    import json as _j
    row = sc.ctx.repo.get_claim(sc.claim_id)
    refs = _j.loads(row["files"]) if row and row["files"] else []
    docs = dict(enumerate(sc.documents(sc.claim_id)))
    claim_patient = next((f["value"] for f in r.get("fields", []) if f["key"] == "patient_name"), None)
    out, cites = [], []
    for k in rows:
        who = k["patient"] or "name not read"
        same = ""
        if claim_patient and k["patient"]:
            from rapidfuzz import fuzz
            same = " (matches the claim)" if fuzz.token_sort_ratio(k["patient"].lower(), str(claim_patient).lower()) >= 85 else f" (DIFFERS from the claim's patient {claim_patient})"
        out.append(f"Prescription page {k['page'] + 1}: {who}{same}, dated {k['rx_date'] or 'not read'}; {k['doctor'] or 'doctor not read'}, {k['hospital'] or 'hospital not read'}. OCR {k['ocr_conf']:.0f}%.")
        out += [_med_line(m) for m in k["meds"]] or ["• no medicine lines could be read; open the original."]
        cites.append({"type": "page", "claim": sc.claim_id, "page": k["page"] + 1})
    pg = {g["idx"]: g for g in sc.ctx.repo.get_pages(sc.claim_id)}
    links = sorted({docs[refs.index(pg[k["page"]]["src_ref"])]["url"] for k in rows if k["page"] in pg and pg[k["page"]]["src_ref"] in refs and refs.index(pg[k["page"]]["src_ref"]) in docs})
    lines = [x for x in r.get("calculation", {}).get("ledger", []) if any(w in x["label"].lower() for w in ("pharm", "medic", "drug"))]
    bill = ("\nOn the bill: " + "; ".join(f"{x['label']} billed {inr(x['billed'])} → payable {inr(x['payable'])}" for x in lines)) if lines else ""
    note = "\nRead by OCR at ingestion and kept in the prescription knowledge base; the scanned line is shown beside every parsed value, and anything unreadable is left blank rather than guessed."
    return SkillResult("\n".join(out) + bill + note + ("\nOriginal (audited): " + ", ".join(links) if links else ""), cites, ["policy calculation", "documents", "confidence"])


@skill("medicine_search", "Which claims carry a given medicine", [r"^(?!.*\b(waiting|pending|queued?|undecided|open claims?|backlog)\b)(?!\W*how many claims\W*(are there\W*)?$).*\b(which|who|list|find|search|any|how many)\b.*\b(claims?|patients?|prescribed|prescriptions?|taking|have|has|with)\b"], scope="global", priority=15)
def medicine_search(sc):
    import re as _re
    from rapidfuzz import fuzz as _fz, process as _pr
    from .prescription import FORMULARY
    names = [k.split()[0].lower() for k in FORMULARY]
    term = ""
    for w in _re.findall(r"[A-Za-z]{4,}", sc.text):
        h = _pr.extractOne(w.lower(), names, scorer=_fz.ratio, score_cutoff=80)
        if h:
            term = h[0]
            break
    if not term:
        m = _re.search(r"(?:prescribed|taking|with|on|have|has)\s+([A-Za-z]{5,})\W*$", sc.text)
        term = m[1] if m else ""
    if len(term) < 4:
        return SkillResult("Which medicine? For example: “which claims have ibuprofen”.")
    hits = sc.ctx.repo.kb_search_medicine(term)
    if not hits:
        return SkillResult(f"No claim in the prescription knowledge base lists “{term}”. (Only claims processed so far are searched.)")
    return SkillResult(f"{len(hits)} prescription(s) list “{term}”:\n" + "\n".join(f"• {h['claim_id']} · {h['patient'] or 'name not read'} · {h['rx_date'] or 'date not read'}" for h in hits[:20]), [{"type": "claim", "claim": h["claim_id"]} for h in hits[:20]])


@skill("page_search", "Which pages mention a word or phrase (across claims, or on the claim in focus)", [r"\b(mention\w*|contain\w*|say|says|word|phrase|search|find)\b.*\b(pages?|documents?|bills?|text)\b|\bpages? (with|mention\w*|contain\w*)\b"], scope="global", priority=14)
def page_search(sc):
    import re as _re
    m = _re.search(r"[\"“']([^\"”']{2,60})[\"”']", sc.text) or _re.search(r"(?:mention\w*|contain\w*|says?|word|phrase|for|with)\s+([A-Za-z0-9][A-Za-z0-9 .-]{1,40}?)\s*(?:\?|$)", sc.text, _re.I)
    term = (m[1] if m else "").strip()
    if len(term) < 3:
        return SkillResult("What should I look for? For example: which pages mention “room rent”.")
    scoped = sc.claims[0] if sc.claims and _re.search(r"(?i)\b(this claim|his|her|their|the claim)\b", sc.text) else None
    hits = sc.ctx.repo.search_pages(term, scoped)
    if not hits:
        return SkillResult("No page " + ("on this claim " if scoped else "") + f"mentions “{term}”.")
    out = [f"{len(hits)} page(s) mention “{term}”:"] + [f"• {h['claim_id']} · page {h['page'] + 1} ({h['doc_type']}, OCR {h['ocr_conf']:.0f}%): …{h['snippet']}…" for h in hits[:12]]
    return SkillResult("\n".join(out), [{"type": "page", "claim": h["claim_id"], "page": h["page"] + 1} for h in hits[:12]])


@skill("reports", "The evidence report for a claim (fields, calculation, signals, audit), printable", [r"\breports?\b", r"evidence pack", r"printable", r"\bpdf\b"], priority=20)
def reports(sc):
    r = sc.report(sc.claim_id)
    link = f"/api/claims/{sc.claim_id}/report?format=html"
    if (u := _unfinished(r)):
        return u
    cal, cf = r["calculation"], r["confidence"]
    txt = (f"Report for {sc.claim_id}: {len(r['fields'])} fields, {len(r['pages'])} pages, {len(cal['ledger'])} calculation lines, {len(r['signals'])} signal(s), "
           f"{len(r['audit'])} audit entries. Outcome: {r['recommendation']['decision']}, payable {inr(cal['payable'])} of {inr(cal['billed'])}. "
           f"Reading confidence {cf['level']}. Open the printable report: {link}")
    return SkillResult(txt, [{"type": "report", "claim": sc.claim_id, "url": link}], ["policy calculation", "audit trail", "receipts"], {"report_url": link})


@skill("calculation", "How the payable amount was calculated, line by line with the clause", [r"\b(payable|calculat\w*|deduct\w*|reduced|co-?pay|room rent|breakdown|ledger|why .*(less|lower|cut))\b"], priority=30)
def calculation(sc):
    r = sc.report(sc.claim_id)
    if (u := _unfinished(r)):
        return u
    cal = r["calculation"]
    cut = [l for l in cal["ledger"] if l["payable"] < l["billed"] - 0.005]
    lines = [f"• {l['label']}: billed {inr(l['billed'])} → payable {inr(l['payable'])}. {l.get('explanation') or l.get('reason')} " + " ".join(f"[cl. {c}]" for c in l["clauses"]) for l in (cut or cal["ledger"][:6])]
    head = f"{sc.claim_id}: billed {inr(cal['billed'])}, payable {inr(cal['payable'])}" + (f", {inr(cal['billed'] - cal['payable'])} deducted on {len(cut)} line(s):" if cut else ": every line payable in full.")
    src = [{"type": "ledger", "claim": sc.claim_id}] + [{"type": "clause", "claim": sc.claim_id, "clause": c} for l in cut for c in l["clauses"]]
    return SkillResult(head + "\n" + "\n".join(lines) + f"\nRules version {r['rules_version']}.", src, ["policy clause", "fraud signals", "confidence"])


@skill("policy_clause", "Quote the exact policy clause behind a deduction", [r"\b(clauses?|policy (says|wording)|wording|waiting period|sub-?limit|non-?payable|exclusion)\b"], priority=25)
def policy_clause(sc):
    r = sc.report(sc.claim_id)
    if (u := _unfinished(r)):
        return u
    cites = r["calculation"]["citations"]
    from .graph import named_clauses
    if (named := named_clauses(sc.text)):                                                   # asked for by number: quote that one, applied or not
        row = sc.ctx.repo.get_claim(sc.claim_id)
        pol = sc.ctx.policies.get((json.loads(row["result"]) if row and row["result"] else {}).get("plan") or "")
        if not pol:
            return SkillResult(f"The plan for {sc.claim_id} is not known, so I cannot quote its policy wording.")
        applied = {c["clause"] for c in cites}
        txt = "\n".join(f"cl. {c} ({pol.title}): “{pol.clauses[c]}”" + ("" if c in applied else f" It was not applied to {sc.claim_id}.")
                        if c in pol.clauses else f"{pol.title} has no clause {c}." for c in named[:5])
        return SkillResult(txt, [{"type": "clause", "claim": sc.claim_id, "clause": c} for c in named[:5] if c in pol.clauses], ["policy calculation"])
    if not cites:
        return SkillResult("No policy clause was applied to this claim (nothing was deducted).")
    txt = "\n".join(f"cl. {c['clause']} ({c['policy']}): “{c['text']}”" for c in cites[:5])
    return SkillResult("Clauses applied to " + sc.claim_id + ", quoted from the policy:\n" + txt, [{"type": "clause", "claim": sc.claim_id, "clause": c["clause"]} for c in cites[:5]], ["policy calculation"])


@skill("fraud", "Fraud and quality signals, and why a claim is held, with the page they point to", [r"\b(fraud|flag\w*|held|on hold|investigat\w*|duplicate|suspicious|tamper\w*|mismatch\w*|impossible|signals?)\b"], priority=20)
def fraud(sc):
    r = sc.report(sc.claim_id)
    if (u := _unfinished(r)):
        return u
    import json as _j
    from . import needs
    row = sc.ctx.repo.get_claim(sc.claim_id)
    missing = (_j.loads(row["result"]) if row and row["result"] else {}).get("missing_facts") or []
    asks = needs.questions(missing, [s["code"] for s in r["signals"]]) if r["recommendation"]["decision"] == "query" else []
    help_ = ("\nWhat I need to know:\n" + "\n".join("• " + q for q in asks)) if asks else ""
    if missing and not r["signals"]:
        return SkillResult(f"{sc.claim_id} has no fraud signal. It is held because a fact is missing.{help_}", [{"type": "claim", "claim": sc.claim_id}], ["confidence", "audit trail"])
    if not r["signals"]:
        return SkillResult(f"No fraud or quality signals on {sc.claim_id}.", [{"type": "claim", "claim": sc.claim_id}], ["confidence", "audit trail"])
    txt = "\n".join(f"• {s['code']}: {s['detail']}" for s in r["signals"])
    return SkillResult(f"{len(r['signals'])} signal(s) on {sc.claim_id}:\n{txt}{help_}", [{"type": "page", "claim": sc.claim_id, "page": e["page"] + 1} for s in r["signals"] for e in s.get("evidence", [])[:2]], ["policy calculation", "audit trail"])


@skill("audit", "Who did what and when on a claim", [r"\b(audit|history|timeline|trail|who (decided|approved|overrode|changed|looked))\b"], priority=20)
def audit(sc):
    r = sc.report(sc.claim_id)
    rows = r["audit"][-10:]
    txt = "\n".join(f"#{a['seq']} {time.strftime('%d %b %H:%M', time.localtime(a['ts']))} · {a['actor']} · {a['action']}" for a in rows)
    return SkillResult(f"Last {len(rows)} of {len(r['audit'])} audit entries for {sc.claim_id} (hash-chained, tamper-evident):\n{txt}", [{"type": "audit", "claim": sc.claim_id}], ["confidence", "receipts"])


@skill("confidence", "How confidently each value was read, and why a claim needs attention", [r"\b(confiden\w*|sure|certain|reliab\w*|trust|ocr|scan quality|accura\w*)\b"], priority=20)
def confidence(sc):
    r = sc.report(sc.claim_id)
    if (u := _unfinished(r)):
        return u
    cf = r["confidence"]
    rows = "\n".join(f"• {f['label']}: {f['value']} — {f['level']}" + (f" ({f['confidence']:.0%}, page {f['page'] + 1})" if f["confidence"] is not None else "") for f in r["fields"])
    why = ("\nWhy it needs attention:\n" + "\n".join("• " + x for x in cf["reasons"])) if cf["reasons"] else "\nNothing was read unclearly."
    return SkillResult(f"Reading confidence for {sc.claim_id}: {cf['level']} (lowest key field {cf['overall']}). This is how clearly the documents were read, not the chance the claim is right.\n{rows}{why}",
                       [{"type": "page", "claim": sc.claim_id, "page": f["page"] + 1} for f in r["fields"] if f["page"] is not None], ["receipts", "fraud signals"])


@skill("documents", "The receipts and documents received, with type and download link", [r"\b(receipts?|documents?|files?|bills?|scans?|originals?|download|attachments?)\b"], priority=40)
def documents(sc):
    r = sc.report(sc.claim_id)
    if "pages" not in r:
        return SkillResult(f"{sc.claim_id} has no analysed documents yet.")
    docs = sc.documents(sc.claim_id)
    pages = "\n".join(f"• page {p['idx'] + 1}: {p['doc_type']} (OCR {p['ocr_conf']}%)" + (" · Hindi" if p["script"] != "latin" else "") for p in r["pages"])
    gone = "".join(f"\n• {d['name']}: purged under retention" for d in docs if not d["available"])
    return SkillResult(f"{len(docs)} file(s), {len(r['pages'])} page(s) for {sc.claim_id}:\n{pages}{gone}", _previews(sc.claim_id, r, docs), ["confidence", "audit trail"])


@skill("declared_vs_read", "What the claimant typed in chat versus what the documents say", [r"\b(declared|typed|claimant (said|wrote)|self.?reported|chat)\b"], priority=30)
def declared_vs_read(sc):
    r = sc.report(sc.claim_id)
    d = r.get("declared")
    if not d:
        return SkillResult(f"{sc.claim_id} did not come through the claimant chat, so there is nothing declared to compare.")
    read = {f["key"]: f["value"] for f in r.get("fields", [])}
    rows = []
    for k, lab, rk in (("patient_name", "patient", "patient_name"), ("admission_date", "admitted", "admission_date"), ("discharge_date", "discharged", "discharge_date"), ("claimed_amount", "total", "total_billed")):
        if d.get(k) is not None:
            same = str(d[k]) == str(read.get(rk)) or (k == "claimed_amount" and read.get(rk) is not None and abs(float(d[k]) - float(read[rk])) < 0.5)
            rows.append(f"• {lab}: typed {d[k]} · documents {read.get(rk)} {'✓' if same else '✗ differs'}")
    return SkillResult(f"Typed by the claimant vs read from documents ({sc.claim_id}):\n" + ("\n".join(rows) or "• nothing comparable was typed"), [{"type": "claim", "claim": sc.claim_id}])


@skill("what_if", "What would be payable with another room rate, plan, age, day care or network hospital: the rules engine runs again",
       [explain.WHAT_IF], priority=8)
def what_if(sc):
    from .graph import build_copilot_graph
    if (u := _unfinished(sc.report(sc.claim_id))):
        return u
    sc.ctx.copilot_graph = sc.ctx.copilot_graph or build_copilot_graph(sc.ctx)              # the same calculation as the claim's Copilot tab
    question = re.sub(rf"(?i)\b{re.escape(sc.claim_id)}\b", " ", sc.text)
    out = sc.ctx.copilot_graph.invoke({"claim_id": sc.claim_id, "question": question})
    return SkillResult(f"{sc.claim_id}: {out['answer']}", [{"type": "clause", "claim": sc.claim_id, "clause": c["clause"]} for c in out["citations"] if c.get("clause")],
                       ["policy calculation", "summary"], out.get("detail") or None)


@skill("claim_type", "Is the claim day care or inpatient, and was it a network hospital", [r"\bclaim type\b|\btype of claim\b|\b(is|was)\b.*\b(day.?care|in.?patient)\b|\bnetwork hospital\b|\b(in|outside|out of|non)[\s-]+(the )?network\b"], priority=28)
def claim_type(sc):
    r = sc.report(sc.claim_id)
    if (u := _unfinished(r)):
        return u
    cal = r["calculation"]
    kind = {"daycare": "day care", "inpatient": "inpatient"}.get(cal.get("care"), "not recorded (it was processed before claim types were added)")
    place = {True: "Network hospital: yes.", False: "Network hospital: no."}.get(cal.get("network"), "Network hospital: nobody has said. An officer can set it on the claim screen.")
    rules = [c for c in cal["citations"] if str(c["clause"]).startswith("CR-")]
    return SkillResult(f"{sc.claim_id}: claim type {kind}" + (f", because {cal['care_reason']}" if cal.get("care_reason") else "") + f". {place} Rules version {r['rules_version']}."
                       + "".join(f"\n[cl. {c['clause']}] {c['text']}" for c in rules), [{"type": "clause", "claim": sc.claim_id, "clause": c["clause"]} for c in rules], ["policy calculation", "summary"])


@skill("books", "Do the numbers agree: lines against the printed total, room rent against rate x days", [r"\breconcil\w*|\b(adds?|added) up\b|\bbooks?\b|\b(numbers|totals?|lines|sums?)\b.*\b(agree|match|balance|tally|correct)\b"], priority=18)
def books(sc):
    r = sc.report(sc.claim_id)
    if (u := _unfinished(r)):
        return u
    rows = r["calculation"].get("reconciliation") or []
    if not rows:
        return SkillResult(f"{sc.claim_id} was processed before these checks were added, so nothing is recorded. Retry the claim to run them.")
    side = lambda v: "not read" if v is None else inr(v)
    bad = [x for x in rows if not x["ok"]]
    head = f"{len(bad)} of {len(rows)} checks do not agree" if bad else f"All {len(rows)} checks agree"
    return SkillResult(f"{sc.claim_id}: {head}.\n" + "\n".join(f"• {'✓' if x['ok'] else '✗'} {x['check']}" + ("" if x["left"] is None and x["right"] is None else f": {side(x['left'])} / {side(x['right'])}") for x in rows),
                       [{"type": "page", "claim": sc.claim_id, "page": x["page"]} for x in rows if x["page"]], ["policy calculation", "fraud signals"])


@skill("ask_documents", "Any other question about one claim, answered only from its documents, record and policy, or “I don't know”", [], priority=95)
def ask_documents(sc):
    r = sc.report(sc.claim_id)
    if "fields" not in r:
        return SkillResult(f"I don't know yet: {sc.claim_id} has no analysed documents.", followups=["audit trail"], data={"unknown": True})
    sc.loaded[sc.claim_id] = {"sections": ["page text", "record"]}
    who = str(next((f["value"] for f in r["fields"] if f["key"] == "patient_name"), "") or "")
    question = sc.text                                                    # naming the claim is not part of the question, and would match every page
    for w in [sc.claim_id, *who.split()]:
        question = re.sub(rf"(?i)\b{re.escape(w)}\b", " ", question)
    out = explain.ask(sc.ctx, sc.claim_id, question.strip() or sc.text, r)
    return SkillResult(f"{sc.claim_id}: {out['answer']}".replace(f"{sc.claim_id}: {sc.claim_id} ", f"{sc.claim_id} "), [{"type": "page", "claim": sc.claim_id, "page": n} for n in out["citations"]]
                       + [{"type": "clause", "claim": sc.claim_id, "clause": c} for c in out.get("clauses") or []],
                       ["summary", "documents", "policy calculation"], {"mode": out["mode"], "unknown": out["mode"] == "unknown"})


@skill("queue_overview", "Queue health: how many are waiting, oldest, SLA, lanes", [r"\b(queue|backlog|waiting|sla|oldest|how many|workload|throughput)\b|\bclaims?\b.*\b(pending|undecided)\b"], scope="global", priority=60)
def queue_overview(sc):
    L = sc.live()
    A = L["awaiting"]
    lanes = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in sorted(L["lanes"].items())) or "none"
    return SkillResult(f"{A['n']} claim(s) waiting for an officer (oldest {ago(time.time() - A['oldest_age_s']) if A['n'] else '-'}); {A['at_risk']} at risk and {A['breached']} breached vs the {L['sla_h']} h target. "
                       f"{L['backlog']} in the machine, {L['failed']} failed. Lanes: {lanes}. Throughput {L['rate_per_min']}/min.", [{"type": "live"}], ["who is waiting longest?"])


@skill("help", "List what the assistant can do (generated from the installed skills)", [r"\bhelp\b(?!\s+(me\s+)?(with|understand|find))|\b(what can you do|skills?|commands?)\b"], scope="global", priority=5)
def help_skill(sc):
    rows = [f"• {s.name}: {s.description}" for s in sorted(REGISTRY.values(), key=lambda s: s.name)]
    return SkillResult("Name a patient or claim id, then ask for any of:\n" + "\n".join(rows) + "\nFollow-ups keep the same patient until you name another.")
