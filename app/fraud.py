"""Fraud and quality signals. Fully deterministic and explainable: each flag carries the compared
values and page evidence, so an officer sees *why* without trusting a model.

Design rule for few false alarms: OCR noise must never become a flag. Every cross-document
disagreement is re-read (targeted crop, upscaled, binarised, several variants) and only a
disagreement that survives the re-read is reported.

Flags (exactly the four values the contract allows):
  duplicate_bill     same bill number / identical page / same content signature on ANOTHER claim.
                     (Repeated pages inside one claim are not fraud - claimants often scan twice.)
  impossible_dates   discharge before admission, bill dated before admission, admission before birth,
                     or bill and discharge summary disagreeing on dates after re-read.
  total_mismatch     printed total differs from the sum of the lines after OCR cross-checking.
  name_age_mismatch  patient name or age disagrees between documents (age also vs ID-card DOB).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from rapidfuzz import fuzz

from .claimdoc import ClaimAnalysis
from .extract import parse_date
from .ocr import reread_bbox
from .rules import Member, age_on, parse_iso

FLAG_CODES = ("duplicate_bill", "impossible_dates", "total_mismatch", "name_age_mismatch")


@dataclass
class Flag:
    code: str
    detail: str
    evidence: list[dict] = field(default_factory=list)

    def asdict(self) -> dict:
        return {"code": self.code, "detail": self.detail, "evidence": self.evidence}


def _norm_name(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", s.lower())).strip()


def _sim(a: str, b: str) -> float:
    return fuzz.ratio(_norm_name(a), _norm_name(b))


# ------------------------------------------------------------------------------- names
def _name_flags(ca: ClaimAnalysis) -> list[Flag]:
    consensus = ca.fields["patient_name"]["value"]
    flags: list[Flag] = []
    if not consensus:
        return flags
    for p in ca.pages:
        f = p.fields.get("patient_name")
        if not f or not f.value:
            continue
        thr_ok, thr_confirm = (65, 60) if p.doc_type == "prescription" else (88, 80)   # handwriting is noisier
        if _sim(f.value, consensus) >= thr_ok:
            continue
        best = _sim(f.value, consensus)
        if f.ev:
            for txt in reread_bbox(ca.ocr_pages[p.index], f.ev.bbox):
                m = re.match(r"^\W*[A-Za-z/ ]+?\s*[:;]\s*(.*)$", txt)
                cand = m.group(1) if m else txt
                cand = re.split(r"(?i)collected|\|", cand)[0]
                best = max(best, _sim(cand, consensus))
        if best < thr_confirm:
            flags.append(Flag("name_age_mismatch",
                              f"Name on {p.doc_type} page '{f.value}' differs from '{consensus}' on other documents",
                              [f.ev.asdict()] if f.ev else []))
    return flags


# -------------------------------------------------------------------------------- ages
def _read_age(text: str) -> int | None:
    m = re.search(r"(\d{1,3})", re.sub(r"(?i)age\s*/?\s*sex?", "", text.split(":", 1)[-1]))
    return int(m.group(1)) if m else None


def _digit_drop(v: int, ref: int) -> bool:
    """OCR on this kind of scan drops a digit ('6' for 46) or invents one ('587' for 58). That is noise, not tampering."""
    a, b = str(v), str(ref)
    dropped = len(a) == len(b) - 1 and any(b[:i] + b[i + 1:] == a for i in range(len(b)))
    inserted = len(a) == len(b) + 1 and any(a[:i] + a[i + 1:] == b for i in range(len(a)))
    return dropped or inserted


def _age_confirmed(ca: ClaimAnalysis, p, target_ok) -> bool:
    """True if this page's age, or any independent re-read of it, satisfies target_ok."""
    f = p.fields["age"]
    if target_ok(f.value):
        return True
    for txt in reread_bbox(ca.ocr_pages[p.index], f.ev.bbox) if f.ev else []:
        v = _read_age(txt)
        if v is not None and target_ok(v):
            return True
    return False


def _age_flags(ca: ClaimAnalysis) -> list[Flag]:
    flags: list[Flag] = []
    adm = parse_iso(ca.fields["admission_date"]["value"])
    idc = (ca.by_type("id") or [None])[0]
    dob = parse_iso(idc.fields["dob"].value) if idc and "dob" in idc.fields else None
    ref = age_on(dob, adm) if dob and adm else None
    docs = [p for p in ca.pages if p.doc_type in ("bill", "discharge") and "age" in p.fields]
    seen: set[str] = set()
    ages = {p.index: p.fields["age"] for p in docs}

    if ref is not None:
        for p in docs:
            f = p.fields["age"]
            if not _age_confirmed(ca, p, lambda v: abs(v - ref) <= 1 or _digit_drop(v, ref)):
                key = f"{p.doc_type}:{f.value}"
                if key not in seen:
                    seen.add(key)
                    flags.append(Flag("name_age_mismatch",
                                      f"Age {f.value} on {p.doc_type} page vs {ref} from ID-card DOB {dob} at admission",
                                      [f.ev.asdict()] if f.ev else []))
    elif len(docs) >= 2:
        a, b = docs[0], docs[1]
        va = a.fields["age"].value
        if abs(va - b.fields["age"].value) > 1:
            vb = b.fields["age"].value
            if not (_digit_drop(va, vb) or _digit_drop(vb, va)) and \
               not _age_confirmed(ca, a, lambda v: abs(v - vb) <= 1) and not _age_confirmed(ca, b, lambda v: abs(v - va) <= 1):
                flags.append(Flag("name_age_mismatch",
                                  f"Age {va} on {a.doc_type} page vs {b.fields['age'].value} on {b.doc_type} page",
                                  [x.fields["age"].ev.asdict() for x in (a, b) if x.fields["age"].ev]))
    return flags


# ------------------------------------------------------------------------------- dates
def _date_flags(ca: ClaimAnalysis, member: Member) -> list[Flag]:
    flags: list[Flag] = []
    adm = parse_iso(ca.fields["admission_date"]["value"])
    dis = parse_iso(ca.fields["printed_discharge_date"]["value"])        # what the document actually says
    if adm and dis and dis < adm:
        ev = [e for e in (ca.fields["admission_date"]["ev"], ca.fields["printed_discharge_date"]["ev"]) if e]
        flags.append(Flag("impossible_dates", f"Discharge {dis} is before admission {adm}", ev))
    bill = ca.bill
    if bill:
        bd = bill.fields.get("bill_date")
        bdv = parse_iso(bd.value) if bd else None
        if bdv and adm and bdv < adm:
            flags.append(Flag("impossible_dates", f"Bill dated {bdv} before admission {adm}", [bd.ev.asdict()] if bd.ev else []))
        # bill vs discharge-summary disagreement (confirmed by re-read)
        disch = (ca.by_type("discharge") or [None])[0]
        if disch:
            for key in ("admission_date", "discharge_date"):
                a, b = disch.fields.get(key), bill.fields.get(key)
                if a and b and a.value != b.value:
                    ok = False
                    for pg, f, other in ((disch, a, b), (bill, b, a)):
                        for txt in reread_bbox(ca.ocr_pages[pg.index], f.ev.bbox) if f.ev else []:
                            if parse_date(txt.split(":", 1)[-1]) == other.value:
                                ok = True
                    if not ok:
                        flags.append(Flag("impossible_dates",
                                          f"{key.replace('_', ' ')} differs: {a.value} (discharge summary) vs {b.value} (bill)",
                                          [x.ev.asdict() for x in (a, b) if x.ev]))
    idc = (ca.by_type("id") or [None])[0]
    dob = parse_iso(idc.fields["dob"].value) if idc and "dob" in idc.fields else None
    if dob and adm and adm < dob:
        flags.append(Flag("impossible_dates", f"Admission {adm} before date of birth {dob}", []))
    if member.first_policy_start and member.source == "soap" and adm and adm < member.first_policy_start:
        flags.append(Flag("impossible_dates", f"Admission {adm} before policy start {member.first_policy_start}", []))
    return flags


# ------------------------------------------------------------------------------ totals
def _total_flags(ca: ClaimAnalysis) -> list[Flag]:
    flags = []
    for b in ca.bills:
        if b.total_mismatch:
            s = sum(i.amount for i in b.items)
            flags.append(Flag("total_mismatch",
                              f"Printed total {b.printed_total} does not equal the sum of its lines {s}",
                              [b.total_ev.asdict()] if b.total_ev else []))
    return flags


def bill_signature(ca: ClaimAnalysis) -> dict | None:
    bill = ca.bill
    if not bill:
        return None
    g = lambda k: str(bill.fields[k].value) if k in bill.fields else ""
    return {
        "bill_no": re.sub(r"[^A-Z0-9]", "", g("bill_no").upper()),
        "hospital": _norm_name(g("hospital")),
        "patient": _norm_name(ca.fields["patient_name"]["value"] or ""),
        "total": str(ca.fields["total_billed"]["value"]),
        "admission": ca.fields["admission_date"]["value"],
        "discharge": ca.fields["discharge_date"]["value"],
    }


def duplicate_flags(ca: ClaimAnalysis, others: list[dict]) -> list[Flag]:
    """`others`: registry rows for OTHER claims: {claim_id, bill_no, hospital, patient, total, admission,
    discharge, page_hashes}. A hit on bill number, identical page bytes, or the full content signature."""
    sig = bill_signature(ca)
    flags: list[Flag] = []
    hashes = set(ca.page_hashes)
    for o in others:
        reasons = []
        if sig and sig["bill_no"] and sig["bill_no"] == o["bill_no"] and fuzz.ratio(sig["hospital"], o["hospital"]) >= 85:
            reasons.append(f"same bill number {o['bill_no']}")
        if hashes & set(o.get("page_hashes", [])):
            reasons.append("identical page image")
        if sig and sig["patient"] and fuzz.ratio(sig["patient"], o["patient"]) >= 90 and sig["total"] == o["total"] \
                and sig["admission"] == o["admission"] and sig["discharge"] == o["discharge"] \
                and fuzz.ratio(sig["hospital"], o["hospital"]) >= 85:
            reasons.append("same patient, hospital, dates and amount")
        if reasons:
            bill = ca.bill
            flags.append(Flag("duplicate_bill", f"Bill already submitted on claim {o['claim_id']} ({', '.join(reasons)})",
                              [bill.fields["bill_no"].ev.asdict()] if bill and "bill_no" in bill.fields and bill.fields["bill_no"].ev else []))
            break
    return flags


def _core_flags(ca: ClaimAnalysis, member: Member) -> list[Flag]:
    """Compare the documents with the member of record held by the core (only when the core supplied it).
    A family floater covers several people, so the name of record is not compared there; ages are, only for single-member plans."""
    flags: list[Flag] = []
    if member.source != "soap" or member.plan == "family":
        return flags
    patient = ca.fields["patient_name"]["value"]
    if member.name and patient and _sim(member.name, str(patient)) < 85:
        flags.append(Flag("name_age_mismatch", f"Patient '{patient}' on the documents is not the member of record '{member.name}' on the policy", []))
    if member.age:
        for p in ca.pages:
            f = p.fields.get("age") if p.doc_type in ("bill", "discharge") else None
            if f and isinstance(f.value, int) and not _age_confirmed(ca, p, lambda v: abs(v - member.age) <= 1 or _digit_drop(v, member.age)):
                flags.append(Flag("name_age_mismatch", f"Age {f.value} on {p.doc_type} page vs {member.age} on the policy", [f.ev.asdict()] if f.ev else []))
                break
    return flags


_POLICY_NO = re.compile(r"[A-Z]{3}(\d{7})")


def other_policy(ca: ClaimAnalysis, filed: str) -> dict | None:
    """The first bill or ID card that prints a policy number other than the one the claim was filed under: {number, page, type}.
    Not one of the four signals: it means the cover used may be the wrong one, so the claim becomes a query. A number that is not
    printed clearly says nothing. A difference is read again first, and one odd digit is a misreading when another page agrees."""
    tail = re.search(r"\d{7}$", re.sub(r"[^A-Za-z0-9]", "", filed or ""))
    want, agreed, found = tail.group(0) if tail else "", False, []
    for p in ca.pages:
        f = p.fields.get("policy_number") if p.doc_type in ("bill", "id") else None
        m = _POLICY_NO.fullmatch(str(f.value)) if f else None
        if not m:
            continue
        if m[1] == want or (want and f.ev and any(want in re.sub(r"[^A-Za-z0-9]", "", t) for t in reread_bbox(ca.ocr_pages[p.index], f.ev.bbox))):
            agreed = True
        else:
            found.append((sum(a != b for a, b in zip(m[1], want)) if want else 7, {"number": str(f.value), "page": p.index + 1, "type": p.doc_type}))
    return next((hit for odd, hit in found if odd > 1 or not agreed), None)


def run_checks(ca: ClaimAnalysis, member: Member, others: list[dict]) -> list[Flag]:
    flags: list[Flag] = []
    flags += _core_flags(ca, member)
    flags += _total_flags(ca)
    flags += _date_flags(ca, member)
    flags += _name_flags(ca)
    flags += _age_flags(ca)
    flags += duplicate_flags(ca, others)
    # one flag code once, details merged
    merged: dict[str, Flag] = {}
    for f in flags:
        if f.code in merged:
            merged[f.code].detail += " | " + f.detail
            merged[f.code].evidence += f.evidence
        else:
            merged[f.code] = f
    return list(merged.values())
