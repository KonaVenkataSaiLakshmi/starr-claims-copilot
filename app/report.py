"""One evidence pack per claim: fields with confidence and source page, documents, calculation, signals, audit.

The officer UI, the printable report and the assistant's skills all read from here, so they can never disagree.
"Confidence" means READING confidence (how clearly the OCR read the value), not the probability that the claim is right.
Money is never derived from it: amounts come from the rules engine and are cross-checked against the printed total.
"""
from __future__ import annotations

import html
import json
from typing import Any

KEY_FIELDS = [("patient_name", "Patient"), ("admission_date", "Admitted"), ("discharge_date", "Discharged"), ("diagnosis", "Diagnosis"),
              ("total_billed", "Total billed"), ("policy_number", "Policy no.")]
LOW, MID = 0.70, 0.85


def _level(c: float | None) -> str:
    return "unknown" if c is None else "high" if c >= MID else "medium" if c >= LOW else "low"


def build_report(ctx, claim_id: str) -> dict | None:
    repo = ctx.repo
    row = repo.get_claim(claim_id)
    if not row:
        return None
    res = json.loads(row["result"]) if row["result"] else None
    an = repo.get_analysis(claim_id) if row["analysis_key"] else None
    out: dict[str, Any] = {"claim_id": claim_id, "status": row["status"], "policy_number": row["policy_number"],
                           "received_at": row["received_at"], "finished_at": row["finished_at"], "rules_version": row["rules_version"],
                           "audit": repo.audit_for(claim_id)}
    raw = repo.intake_for_claim(claim_id)
    out["declared"] = json.loads(raw)["declared"] if raw else None
    if not res or not an:
        return out
    fields, reasons = [], []
    for key, label in KEY_FIELDS:
        f = an["fields"].get(key) or {}
        ev = f.get("ev") or {}
        conf = None
        if f.get("value") is not None and ev:
            conf = round(min(1.0, (ev.get("conf") or 0) / 100.0 * float(f.get("conf", 1.0) or 1.0)), 3)
        fields.append({"key": key, "label": label, "value": f.get("value"), "confidence": conf, "level": _level(conf) if f.get("value") is not None else "missing",
                       "page": ev.get("page"), "read_as": ev.get("text"), "inferred": f.get("inferred")})
        if f.get("value") is None:
            reasons.append(f"{label} was not found")
        elif f.get("inferred"):
            reasons.append(f"{label} was inferred ({f['inferred']}), not read directly")
        elif conf is not None and conf < LOW:
            reasons.append(f"{label} was read at low confidence ({conf:.0%})")
    pages = []
    for p in an["pages"]:
        pages.append({"idx": p["idx"], "file": p["file"], "doc_type": p["doc_type"], "type_score": p.get("score"), "script": p.get("script", "latin"),
                      "ocr_conf": p.get("ocr_conf"), "uncertain": p.get("uncertain", []), "src_page": p.get("src_page")})
        if (p.get("ocr_conf") or 100) < 65:
            reasons.append(f"page {p['idx'] + 1} ({p['doc_type']}) has poor scan quality (OCR {p.get('ocr_conf')}%)")
        if p.get("script", "latin") != "latin":
            reasons.append(f"page {p['idx'] + 1} is Hindi: read with lower certainty, always officer-reviewed")
    present = [f["confidence"] for f in fields if f["confidence"] is not None]
    overall = round(min(present), 3) if present else None
    if res.get("flags"):
        reasons.append("fraud/quality signals raised: " + ", ".join(sorted({f["code"] for f in res["flags"]})))
    out.update(
        fields=fields, pages=pages,
        confidence={"overall": overall, "level": _level(overall) if not reasons or overall is not None else "unknown",
                    "basis": "lowest OCR reading confidence among the key fields", "reasons": reasons,
                    "needs_attention": bool(reasons) or (overall is not None and overall < MID)},
        calculation={"ledger": res["ledger"], "citations": res["citations"], "trace": res.get("trace", []), "plan": res.get("plan"),
                     "claim_type": res.get("claim_type"), "care": res.get("care"), "care_reason": res.get("care_reason"), "network": res.get("network"),
                     "reconciliation": res.get("reconciliation") or [], "age_at_admission": res.get("age_at_admission"),
                     "member_source": res.get("member_source"), "billed": sum(l["billed"] for l in res["ledger"]), "payable": res["payable_amount"]},
        recommendation={"decision": res["decision"], "payable": res["payable_amount"], "reason": res["reason"], "lane": row["lane"]},
        signals=res.get("flags", []),
        final={"decision": row["final_decision"], "payable": row["final_payable"], "officer": row["officer"], "decided_at": row["decided_at"]}
        if row["final_decision"] else None,
        timings=json.loads(row["timings"]) if row["timings"] else None)
    return out


def render_html(r: dict) -> str:
    e = lambda x: html.escape("" if x is None else str(x))
    inr = lambda n: "₹" + f"{float(n):,.2f}"
    h = [f"<!doctype html><meta charset=utf-8><title>Claim {e(r['claim_id'])}</title><style>body{{font:14px system-ui;max-width:900px;margin:24px auto;color:#1b2430}}"
         "table{border-collapse:collapse;width:100%;margin:8px 0}td,th{border:1px solid #d7dde6;padding:5px 8px;text-align:left}th{background:#f3f5f8}.n{text-align:right}"
         "h2{margin-top:26px;border-bottom:1px solid #d7dde6}small{color:#667085}</style>",
         f"<h1>Claim {e(r['claim_id'])}</h1><small>Policy {e(r['policy_number'])} · rules {e(r.get('rules_version'))} · status {e(r['status'])}</small>"]
    if "fields" not in r:
        h.append("<p>This claim has not finished processing, so there is no report yet.</p>")
    else:
        rec, cal, cf = r["recommendation"], r["calculation"], r["confidence"]
        h.append(f"<h2>Outcome</h2><p>Recommendation: <b>{e(rec['decision'])}</b>, payable <b>{inr(rec['payable'])}</b> of {inr(cal['billed'])} billed. {e(rec['reason'])}</p>")
        if r["final"]:
            h.append(f"<p>Officer decision: <b>{e(r['final']['decision'])}</b> {inr(r['final']['payable'] or 0)} by {e(r['final']['officer'])}</p>")
        h.append(f"<h2>Confidence</h2><p>Overall reading confidence: <b>{e(cf['overall'])}</b> ({e(cf['level'])}). Basis: {e(cf['basis'])}. This is how clearly the documents were read, not the chance the claim is right.</p>")
        h.append("<ul>" + "".join(f"<li>{e(x)}</li>" for x in cf["reasons"]) + "</ul>" if cf["reasons"] else "<p>No reading concerns.</p>")
        h.append("<h2>Extracted fields</h2><table><tr><th>Field<th>Value<th>Confidence<th>Source page</tr>" + "".join(
            f"<tr><td>{e(f['label'])}<td>{e(f['value'])}<td>{e(f['confidence'])} ({e(f['level'])})<td>{'' if f['page'] is None else int(f['page']) + 1}</tr>" for f in r["fields"]) + "</table>")
        h.append("<h2>Policy calculation</h2><table><tr><th>Line<th>Page<th class=n>Billed<th class=n>Payable<th>Why / clause</tr>" + "".join(
            f"<tr><td>{e(l['label'])}<td>{int(l['evidence']['page']) + 1 if l.get('evidence') else ''}<td class=n>{inr(l['billed'])}<td class=n>{inr(l['payable'])}<td>{e(l.get('explanation') or l.get('reason'))} {' '.join('[cl. ' + e(c) + ']' for c in l['clauses'])}</tr>" for l in cal["ledger"]) + "</table>")
        h.append("<h3>Policy clauses cited</h3>" + "".join(f"<p><b>cl. {e(c.get('clause'))}</b> {e(c.get('policy'))}<br><small>{e(c.get('text'))}</small></p>" for c in cal["citations"]))
        if cal["reconciliation"]:
            h.append("<h3>Do the numbers agree?</h3><ul>" + "".join(f"<li>{'Yes' if x['ok'] else '<b>No</b>'}: {e(x['check'])} ({e(x['left'])} / {e(x['right'])})</li>" for x in cal["reconciliation"]) + "</ul>")
        h.append("<h3>Calculation trace</h3><pre>" + e("\n".join(cal["trace"])) + "</pre>")
        h.append("<h2>Signals</h2>" + ("<ul>" + "".join(f"<li><b>{e(s['code'])}</b> {e(s['detail'])}</li>" for s in r["signals"]) + "</ul>" if r["signals"] else "<p>None.</p>"))
        h.append("<h2>Documents</h2><table><tr><th>Page<th>Type<th>OCR conf<th>Script</tr>" + "".join(
            f"<tr><td>{p['idx'] + 1}<td>{e(p['doc_type'])}<td>{e(p['ocr_conf'])}<td>{e(p['script'])}</tr>" for p in r["pages"]) + "</table>")
    h.append("<h2>Audit trail</h2><table><tr><th>#<th>Actor<th>Action<th>Detail</tr>" + "".join(
        f"<tr><td>{e(a['seq'])}<td>{e(a['actor'])}<td>{e(a['action'])}<td><small>{e(json.dumps(a['detail'])[:200])}</small></tr>" for a in r["audit"]) + "</table>")
    return "".join(h)
