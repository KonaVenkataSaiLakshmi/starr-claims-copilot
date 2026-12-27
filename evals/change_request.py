#!/usr/bin/env python3
"""Evals for the change request (M7: policy year 2027) and for bills that are read correctly but do not add up.

  python evals/change_request.py

The claims pack has no 2027 admission, no day care claim and no hospital outside the network, so each case here is a made-up claim drawn
as page images (bill, discharge summary, ID card) and sent through the real pipeline: OCR, extraction, fraud checks, rules. Only the
member record the policy core would return is supplied. Expected amounts were worked out by hand from the wording and the request.
The change request cases run twice, with the rules pinned to v2026.1 (before) and as deployed (after). Writes evals/reports/change_request.json.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import shutil
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@dataclass
class Case:
    id: str
    about: str
    group: str                                   # change request | books
    plan: str
    age: int
    stay: tuple[str, str]
    room: tuple[int, int]                        # rate per day, days
    items: list[tuple[str, int]]
    network: bool | None
    want: tuple[str, int | None, str, str]       # decision, payable (None = not compared), claim type, rules version
    diagnosis: str = "Dengue fever"
    procedure: str = "Medical management"
    course: str = "Recovered well. Discharged in stable condition."
    cover_days: int = 3650                       # days of cover before admission
    total: int | str | None = None               # printed total: None = the true sum, "" = not printed
    second_bill: list[tuple[str, int]] = field(default_factory=list)
    repeat_bill: bool = False                    # the same bill page sent twice
    flags: tuple[str, ...] = ()
    ask: str | None = None                       # the missing fact that must be asked for
    billed: int | None = None


SURGERY = [("Room Rent", 10000), ("Surgeon Fees", 20000), ("Pharmacy", 5000), ("Gloves", 500)]
MEDICAL = [("Room Rent", 15000), ("Pharmacy", 35000)]
DC = "Admitted for a day care procedure and discharged in stable condition."
CR, BOOKS, OLD, NEW = "change request", "books", "v2026.1", "v2027.1"
NOV, JAN, FEB = ("2026-11-10", "2026-11-13"), ("2027-01-15", "2027-01-18"), ("2027-02-01", "2027-02-04")
CASES = [
    Case("CR-01", "Last day of the old rules: day care, outside the network, senior", CR, "senior", 68, ("2026-12-31", "2026-12-31"), (10000, 1), SURGERY, False,
         ("partial", 16000, "daycare", OLD), course=DC),                                 # (10000 + 20000) x 5000/10000 + 5000 = 20000, less 20%
    Case("CR-02", "The same claim one day later", CR, "senior", 68, ("2027-01-01", "2027-01-01"), (10000, 1), SURGERY, False,
         ("partial", 24500, "daycare", NEW), course=DC),                                 # 35000, less 20% + 15% limited to 30%
    Case("CR-03", "Day care by the summary's words, one night", CR, "smart", 45, ("2027-01-10", "2027-01-11"), (10000, 1), SURGERY, True,
         ("approve", 35000, "daycare", NEW), course=DC),
    Case("CR-04", "Day care by its dates only", CR, "family", 39, ("2027-01-12", "2027-01-12"), (10000, 1), SURGERY, True, ("approve", 35000, "daycare", NEW)),
    Case("CR-05", "Inpatient in 2027: the room limit still applies", CR, "smart", 45, ("2027-01-10", "2027-01-13"), (10000, 3),
         [("Room Rent", 30000), ("Surgeon Fees", 20000), ("Pharmacy", 5000)], True, ("partial", 30000, "inpatient", NEW)),
    Case("CR-06", "Senior, outside the network: 35% limited to 30%", CR, "senior", 68, JAN, (5000, 3), MEDICAL, False, ("partial", 35000, "inpatient", NEW)),
    Case("CR-07", "Smart, aged 65, outside the network: 10% + 15%", CR, "smart", 65, FEB, (5000, 3), MEDICAL, False, ("partial", 37500, "inpatient", NEW)),
    Case("CR-08", "Smart, aged 45, outside the network: 15%", CR, "smart", 45, FEB, (5000, 3), MEDICAL, False, ("partial", 42500, "inpatient", NEW)),
    Case("CR-09", "Senior in the network: 20% as before", CR, "senior", 68, JAN, (5000, 3), MEDICAL, True, ("partial", 40000, "inpatient", NEW)),
    Case("CR-10", "Day care outside the network, with a non-payable item", CR, "smart", 32, ("2027-01-20", "2027-01-20"), (10000, 1),
         [("Room Rent", 10000), ("Surgeon Fees", 30000), ("Toiletries", 1000)], False, ("partial", 34000, "daycare", NEW), course=DC),
    Case("CR-11", "Day care cataract: the sub-limit stays, then 30%", CR, "senior", 72, ("2027-02-10", "2027-02-10"), (12000, 1),
         [("Room Rent", 12000), ("Surgeon Fees", 40000), ("Implants", 25000)], False, ("partial", 21000, "daycare", NEW),
         diagnosis="Cataract", procedure="Phacoemulsification with IOL", course=DC),
    Case("CR-12", "Day care cataract after 12 months of cover: still not payable", CR, "smart", 60, ("2027-02-10", "2027-02-10"), (4000, 1),
         [("Room Rent", 4000), ("Surgeon Fees", 25000)], True, ("reject", 0, "daycare", NEW), diagnosis="Cataract", cover_days=365),
    Case("CR-13", "Network not stated in 2027: a person is asked", CR, "smart", 45, FEB, (5000, 3), MEDICAL, None,
         ("query", None, "inpatient", NEW), ask="network_hospital"),
    Case("CR-14", "The summary says it is NOT day care", CR, "smart", 45, ("2027-01-10", "2027-01-12"), (10000, 2),
         [("Room Rent", 20000), ("Pharmacy", 5000)], True, ("partial", 15000, "inpatient", NEW), course="This was not a day care procedure."),
    Case("BK-01", "Books balance", BOOKS, "smart", 45, NOV, (5000, 3), MEDICAL, True, ("approve", 50000, "inpatient", OLD)),
    Case("BK-02", "Every line read correctly, printed total Rs 9,000 too high", BOOKS, "smart", 45, NOV, (5000, 3), MEDICAL, True,
         ("query", None, "inpatient", OLD), total=59000, flags=("total_mismatch",), billed=50000),
    Case("BK-03", "No printed total: nothing to check the lines against", BOOKS, "smart", 45, NOV, (5000, 3), MEDICAL, True,
         ("query", None, "inpatient", OLD), total="", ask="bill_total"),
    Case("BK-04", "Total is right, but room rent is not rate x days", BOOKS, "smart", 45, NOV, (5000, 3),
         [("Room Rent", 25000), ("Pharmacy", 35000)], True, ("query", None, "inpatient", OLD), ask="room_charge"),
    Case("BK-05", "Two bills in one claim: both count in the amount billed", BOOKS, "smart", 45, NOV, (5000, 3), MEDICAL, True,
         ("approve", 62000, "inpatient", OLD), second_bill=[("Pharmacy", 8000), ("Diagnostics", 4000)], billed=62000),
    Case("BK-06", "The same bill sent twice counts once", BOOKS, "smart", 45, NOV, (5000, 3), MEDICAL, True,
         ("approve", 50000, "inpatient", OLD), repeat_bill=True, billed=50000),
]
PLANS = {"smart": "Starr Smart Health", "family": "Starr Family Floater", "senior": "Starr Senior Care"}
POLICY = "STH2700001"


def _page(lines: list[tuple[str, str]], path: Path) -> str:
    """A4 at 200 dpi. Each line is (text, amount); an empty text draws a rule."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (1654, 2339), "white")
    d, y = ImageDraw.Draw(img), 130
    for n, (text, amount) in enumerate(lines):
        font = ImageFont.load_default(46 if n < 2 else 34)
        if text:
            d.text((130, y), text, fill=(25, 25, 25), font=font)
            d.text((1520, y), amount, fill=(25, 25, 25), font=font, anchor="ra")
        else:
            d.line((130, y + 20, 1520, y + 20), fill=(60, 60, 60), width=2)
        y += 78 if n < 2 else 60
    img.save(path, quality=92)
    return str(path)


def papers(c: Case, dest: Path) -> list[str]:
    dest.mkdir(parents=True, exist_ok=True)
    (adm, dis), born = c.stay, date.fromisoformat(c.stay[0]).year - c.age

    def bill(no: str, items: list, total, room: bool) -> list[tuple[str, str]]:
        head = ["Lakeside Hospital", "FINAL BILL / INVOICE", f"Bill No: {no}", f"Bill Date: {dis}", "Patient: Meera Joshi", f"Age / Sex: {c.age} / F",
                f"Policy No: {POLICY}", f"Admitted: {adm}", f"Discharged: {dis}"] + ([f"Room: Single room @ Rs {c.room[0]:,}/day x {c.room[1]}"] if room else [])
        total = sum(a for _, a in items) if total is None else total
        return [(t, "") for t in head] + [("", ""), ("Particulars", "Amount (Rs)")] + [(t, f"{a:,}.00") for t, a in items] + [("", "")] + \
               ([("TOTAL", f"{total:,}.00")] if total != "" else [])

    main_bill = bill(f"LAK/{adm[:4]}/{c.id[-2:]}771", c.items, c.total, True)
    out = [_page(main_bill, dest / "0.jpg"),
           _page([(t, "") for t in ("Lakeside Hospital", "DISCHARGE SUMMARY", "Name: Meera Joshi", f"Age: {c.age} years", "Sex: F", f"Date of admission: {adm}",
                                    f"Date of discharge: {dis}", f"Diagnosis: {c.diagnosis}", f"Procedure: {c.procedure}", "Treating doctor: Dr. R. Sharma",
                                    "Course in hospital:", c.course)], dest / "1.jpg"),
           _page([(t, "") for t in ("STARR HEALTH INSURANCE", "Member ID card", "Member: Meera Joshi", f"Policy No: {POLICY}", f"Plan: {PLANS[c.plan]}",
                                    f"DOB: {born}-01-01", "Sum insured: Rs 5,00,000")], dest / "2.jpg")]
    if c.second_bill:
        out.append(_page(bill(f"LAK/{adm[:4]}/{c.id[-2:]}902", c.second_bill, None, False), dest / "3.jpg"))
    if c.repeat_bill:
        out.append(_page(main_bill, dest / "4.jpg"))
    return out


def run_case(c: Case, work: Path, pinned: str = "latest") -> dict:
    """One claim in its own database, so cases cannot look like duplicates of each other. Returns the stored result."""
    import app.pipeline as pl
    from app.config import Settings
    from app.llm import NoLLM
    from app.rules import Member
    from app.storage import DirCache

    adm = date.fromisoformat(c.stay[0])
    member = Member(plan=c.plan, sum_insured=Decimal(500000), dob=date(adm.year - c.age, 1, 1), first_policy_start=date.fromordinal(adm.toordinal() - c.cover_days), source="soap")
    home = work / f"{c.id}-{pinned}"
    s = Settings(data_dir=home, scratch_dir=home / "s", blob_dir=home / "b", database_url="", blob_backend="local", run_worker=False, soap_url="",
                 rules_dir=ROOT / "rules", rules_version=pinned, rules_selection="admission_date", ocr_engine="tesseract")
    s.ensure_dirs()
    ctx = pl.build_context(s, llm=NoLLM())
    ctx.ocr_cache = DirCache(work / "ocr")
    files, real = papers(c, work / "papers" / c.id), pl.resolve_member
    pl.resolve_member = lambda *_: member
    try:
        ctx.repo.enqueue(c.id, POLICY, files, "eval", c.network)
        ctx.repo.lease_next()
        pl.process_claim(ctx, c.id)
    finally:
        pl.resolve_member = real
    return json.loads(ctx.repo.get_claim(c.id)["result"])


def score(c: Case, r: dict) -> dict:
    """The rules version is judged apart from the answer: the "before" run is pinned on purpose."""
    want, f = c.want, r["fields"]
    answer = {"decision": r["decision"] == want[0], "payable": want[1] is None or r["payable_amount"] == want[1], "claim_type": r["care"] == want[2],
              "flags": tuple(r["fraud_flags"]) == c.flags, "asked": r["missing_facts"] == ([c.ask] if c.ask else []),
              "billed": c.billed is None or f["total_billed"] == c.billed, "dates": (f["admission_date"], f["discharge_date"]) == c.stay}
    return {"id": c.id, "about": c.about, "group": c.group, "expected": {"decision": want[0], "payable": want[1], "claim_type": want[2], "rules_version": want[3]},
            "got": {"decision": r["decision"], "payable": r["payable_amount"], "claim_type": r["care"], "rules_version": r["rules_version"], "missing": r["missing_facts"],
                    "flags": r["fraud_flags"]}, "ok": all(answer.values()), "wrong": [k for k, v in answer.items() if not v], "reason": r["reason"]}


WORK: Path | None = None


def _both(n: int) -> tuple[dict | None, dict]:
    c = CASES[n]
    after = score(c, run_case(c, WORK))
    if after["got"]["rules_version"] != c.want[3]:
        after.update(ok=False, wrong=after["wrong"] + ["rules_version"])
    return (score(c, run_case(c, WORK, OLD)) if c.group == CR else None), after


def total(rows: list[dict]) -> dict:
    paid = [abs(r["got"]["payable"] - r["expected"]["payable"]) for r in rows if r["expected"]["payable"] is not None]
    return {"cases": len(rows), "passed": sum(r["ok"] for r in rows), "decisions_right": sum("decision" not in r["wrong"] for r in rows),
            "amounts_right": sum(x == 0 for x in paid), "amounts_compared": len(paid), "mean_error_inr": round(sum(paid) / len(paid), 2) if paid else None}


def main() -> int:
    global WORK
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=ROOT / "evals" / "reports")
    a = ap.parse_args()
    WORK = Path(tempfile.mkdtemp(prefix="starr-cr-"))
    with ProcessPoolExecutor(min(4, os.cpu_count() or 1), multiprocessing.get_context("fork")) as ex:
        done = list(ex.map(_both, range(len(CASES))))
    before, after = [b for b, _ in done if b], [r for _, r in done]
    rep = {"before": {"rules": "v2026.1 for every date", **total(before)}, "after": {"rules": "by admission date", **total([r for r in after if r["group"] == CR])},
           "books": total([r for r in after if r["group"] == BOOKS]), "results": after, "results_before": before}
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "change_request.json").write_text(json.dumps(rep, indent=1))
    for r in after:
        print("PASS" if r["ok"] else "FAIL", r["id"], r["about"], r["got"], "" if r["ok"] else (r["wrong"], r["expected"], r["reason"]))
    for k in ("before", "after", "books"):
        print(k, rep[k])
    shutil.rmtree(WORK, ignore_errors=True)
    return 0 if all(r["ok"] for r in after) else 1


if __name__ == "__main__":
    raise SystemExit(main())
