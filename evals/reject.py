#!/usr/bin/env python3
"""Rejection evals. The 20 labelled claims contain no rejection, so this measures it apart from them.

  python evals/reject.py --pack /path/to/starr_claims_v1

Real scanned claims go through the real pipeline (OCR, extraction, rules); only the policy start date that the core would return is
chosen, or one printed diagnosis is rewritten. The expected answer comes from the policy wording, not from this system:
  3.1  an illness within 30 days of the first policy start is not payable; accidents are exempt
  3.2  the listed treatments (cataract among them) are not payable before 24 months of cover
  5.2  cosmetic treatment is excluded
Half the cases sit just past a limit and must NOT be rejected: they must give the labelled answer. Writes evals/reports/reject.json.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "evals")]

# (group, claim, days of cover before admission or None for "long enough", printed diagnosis to write, expected clause or None = the labelled answer)
CASES = [
    ("Illness on day 10 of cover", "CLM001", 10, None, "3.1"), ("Illness on day 10 of cover", "CLM006", 10, None, "3.1"),
    ("Illness on day 29 of cover", "CLM002", 29, None, "3.1"), ("Illness on day 29 of cover", "CLM004", 29, None, "3.1"),
    ("Illness on day 40: past the limit", "CLM001", 40, None, None), ("Illness on day 40: past the limit", "CLM006", 40, None, None),
    ("Accident on day 10: exempt", "CLM009", 10, None, None), ("Accident on day 10: exempt", "CLM017", 10, None, None),
    ("Cataract after 12 months", "CLM012", 365, None, "3.2"), ("Cataract after 23 months", "CLM018", 700, None, "3.2"),
    ("Cataract after 25 months: past the limit", "CLM012", 762, None, None), ("Cataract after 25 months: past the limit", "CLM018", 762, None, None),
    ("Cosmetic treatment", "CLM007", None, "Cosmetic rhinoplasty", "5.2"), ("Cosmetic treatment", "CLM014", None, "Cosmetic liposuction", "5.2"),
]


RUN = None


def _run(n: int):
    return RUN(n)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=ROOT / "evals" / "reports")
    a = ap.parse_args()
    from stress import page_images, tamper_line

    import app.pipeline as pl
    from app.config import get_settings
    from app.ocr import ocr_image
    from app.storage import DirCache

    tmp, start = Path(tempfile.mkdtemp(prefix="starr-reject-")), {}
    if (ROOT / "data" / "ocr_cache").exists():
        shutil.copytree(ROOT / "data" / "ocr_cache", tmp / "ocr_cache")

    def member(_ctx, _policy, ca):                                       # the member as the core returns it, with the chosen start date
        m = pl.member_from_id_card(ca)
        m.first_policy_start, m.source, m.missing = start["d"], "soap", [x for x in m.missing if x != "first_policy_start"]
        return m

    pl.resolve_member = member
    gold = {g["claim_id"]: g for g in json.load(open(a.pack / "gold_set_20.json"))}
    index = {c["claim_id"]: c for c in json.load(open(a.pack / "claims_index.json"))}
    with ThreadPoolExecutor(4) as ex:                                    # read every page once, several at a time
        pages = page_images([a.pack / "claims" / src / f for src in {c[1] for c in CASES} for f in index[src]["files"]], tmp)
        list(ex.map(lambda p: ocr_image(p, "eng", tmp / "ocr_cache"), pages))

    def run(n: int) -> tuple[dict, str]:
        group, src, days, diagnosis, clause = CASES[n]
        g = gold[src]
        files = [str(a.pack / "claims" / src / f) for f in index[src]["files"]]
        if diagnosis:
            pages = page_images([Path(f) for f in files], tmp)
            files = tamper_line(pages, tmp / "v" / str(n), tmp, "(?:Final )?Diagnosis", lambda _o, _l: diagnosis) or []
        start["d"] = date.fromisoformat(g["admission_date"]) - timedelta(days=days or 3650)
        os.environ["DATA_DIR"] = str(tmp / f"c{n}")                      # a fresh database each time: the same claim twice would be a duplicate
        ctx = pl.build_context(get_settings())
        ctx.ocr_cache = DirCache(tmp / "ocr_cache")
        ctx.repo.enqueue(src, index[src]["policy_number"], files, "eval")
        ctx.repo.lease_next()
        res = pl.process_claim(ctx, src)
        want = ("reject", 0) if clause else (g["decision"], g["payable_amount"])
        got, cited = (res["decision"], res["payable_amount"]), [c["clause"] for c in res["citations"]]
        ok = got[0] == want[0] and abs(got[1] - want[1]) <= 1 and (clause is None or f"clause {clause}" in res["reason"])
        row = {"claim_id": src, "group": group, "days_of_cover": days, "clause": clause, "expected": want[0], "decision": got[0], "expected_payable": want[1],
               "payable": got[1], "ok": bool(ok), "reason": res["reason"]}
        print("PASS" if ok else "FAIL", group, src, got, "" if ok else (want, cited, res["reason"], res["fields"]), flush=True)
        return row, ctx.cfg["version"]

    global RUN
    RUN = run
    with ProcessPoolExecutor(4, multiprocessing.get_context("fork")) as ex:
        done = list(ex.map(_run, range(len(CASES))))
    rows, version, groups, conf = [r for r, _ in done], done[0][1], defaultdict(lambda: [0, 0]), defaultdict(Counter)
    for r in rows:
        conf[r["expected"]][r["decision"]] += 1
        groups[r["group"]][0] += r["ok"]
        groups[r["group"]][1] += 1
    rep = {"cases": len(rows), "passed": sum(r["ok"] for r in rows), "confusion": {k: dict(v) for k, v in conf.items()}, "groups": groups, "results": rows, "rules_version": version}
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "reject.json").write_text(json.dumps(rep, indent=1))
    print(f"\nreject: {rep['passed']}/{rep['cases']}  confusion={rep['confusion']}")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if rep["passed"] == rep["cases"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
