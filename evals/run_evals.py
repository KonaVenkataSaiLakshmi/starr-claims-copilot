#!/usr/bin/env python3
"""Reproducible evals (G1). Runs the REAL pipeline (queue -> OCR -> extract -> fraud -> rules) over the pack and
scores it against the gold set. Deterministic: OCR is cached by content hash, no network, no LLM required.

  python evals/run_evals.py --pack /path/to/starr_claims_v1 [--all] [--fresh]

Metrics
  field F1          per claim, over the 5 contract fields; a field is a true positive when it equals gold (names
                    case/space-insensitive, amounts to the rupee). Micro-F1 over all fields, plus per-field accuracy.
  payable error     mean/median absolute error in INR, exact-match rate, within-INR-1 rate.
  decision accuracy exact match on approve | partial | reject | query, with a confusion matrix.
  fraud flags       precision/recall of flagged-vs-clean claims (gold flags are derived from the gold reasons).
  cost / latency    INR per claim (local OCR compute + any LLM tokens) and seconds per step (mean / p95).

CORE_FALLBACK=assume_eligible is used here because the gold set has no waiting-period cases and the SOAP sandbox
supplies first_policy_start; with the real core configured (SOAP_URL) waiting periods are enforced.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CORE_FALLBACK", "assume_eligible")

from app.config import get_settings  # noqa: E402
from app.pipeline import Worker, build_context  # noqa: E402

FIELDS = ["patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"]


def norm(field: str, v):
    if v is None:
        return None
    if field == "total_billed":
        return round(float(v))
    return " ".join(str(v).lower().split())


def gold_flags(g: dict) -> set[str]:
    r = g.get("reason", "").lower()
    out = set()
    if "total does not match" in r:
        out.add("total_mismatch")
    if "date before admission" in r or "impossible" in r:
        out.add("impossible_dates")
    if "duplicate" in r:
        out.add("duplicate_bill")
    if "name" in r and "mismatch" in r or "age" in r and "mismatch" in r:
        out.add("name_age_mismatch")
    return out


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))] if xs else 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", required=True, type=Path)
    ap.add_argument("--all", action="store_true", help="also run the 40 un-gold claims and print their predictions")
    ap.add_argument("--fresh", action="store_true", help="ignore the OCR cache (slow; proves reproducibility)")
    ap.add_argument("--out", type=Path, default=ROOT / "evals" / "reports")
    ap.add_argument("--only", nargs="*")
    a = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="starr-eval-"))
    os.environ["DATA_DIR"] = str(tmp)
    if not a.fresh and (ROOT / "data" / "ocr_cache").exists():
        shutil.copytree(ROOT / "data" / "ocr_cache", tmp / "ocr_cache", dirs_exist_ok=True)
    ctx = build_context(get_settings())
    worker = Worker(ctx, threads=2)
    worker.start()

    gold = {g["claim_id"]: g for g in json.load(open(a.pack / "gold_set_20.json"))}
    index = json.load(open(a.pack / "claims_index.json"))
    todo = [c for c in index if (a.all or c["claim_id"] in gold) and (not a.only or c["claim_id"] in a.only)]
    t0 = time.time()
    for c in todo:                     # enqueue in claim order: duplicate detection treats the earlier claim as the original
        files = [str(a.pack / "claims" / c["claim_id"] / f) for f in c["files"]]
        ctx.repo.enqueue(c["claim_id"], c["policy_number"], files, "eval")
        worker.drain(900)              # sequential, like the hidden test harness
    wall = time.time() - t0
    worker.stop()

    rows, tp, fp, fn = [], Counter(), Counter(), Counter()
    conf = defaultdict(Counter)
    errs, exact, within1, steps, costs = [], 0, 0, defaultdict(list), []
    flag_tp = flag_fp = flag_fn = 0
    failures = []
    for c in todo:
        cid = c["claim_id"]
        row = ctx.repo.get_claim(cid)
        if row["status"] != "ready":
            failures.append((cid, row["status"], row["error"]))
            continue
        res = json.loads(row["result"])
        tim = json.loads(row["timings"])
        for k, v in tim.items():
            if k.endswith("_s"):
                steps[k].append(v)
        costs.append(tim["cost"]["total_inr"])
        rec = {"claim_id": cid, "decision": res["decision"], "payable": res["payable_amount"], "flags": res["fraud_flags"],
               "lane": res.get("lane"), "reason": res["reason"]}
        g = gold.get(cid)
        if g:
            for f in FIELDS:
                got, exp = norm(f, res["fields"][f]), norm(f, g[f])
                if got == exp:
                    tp[f] += 1
                else:
                    fp[f] += 1
                    fn[f] += 1
                    rec.setdefault("field_errors", []).append({f: [res["fields"][f], g[f]]})
            e = abs(res["payable_amount"] - g["payable_amount"])
            errs.append(e)
            exact += e == 0
            within1 += e <= 1
            conf[g["decision"]][res["decision"]] += 1
            gf, pf = gold_flags(g), set(res["fraud_flags"])
            flag_tp += len(gf & pf)
            flag_fp += len(pf - gf)
            flag_fn += len(gf - pf)
            rec.update(gold_decision=g["decision"], gold_payable=g["payable_amount"], payable_error=e,
                       ok=(res["decision"] == g["decision"] and e <= 1 and not rec.get("field_errors") and pf == gf))
        rows.append(rec)

    n = len(errs)
    micro_tp, micro_fp, micro_fn = sum(tp.values()), sum(fp.values()), sum(fn.values())
    p = micro_tp / (micro_tp + micro_fp) if micro_tp + micro_fp else 0.0
    r = micro_tp / (micro_tp + micro_fn) if micro_tp + micro_fn else 0.0
    report = {
        "claims_scored": n,
        "field_f1_micro": round(2 * p * r / (p + r), 4) if p + r else 0.0,
        "field_accuracy": {f: round(tp[f] / n, 3) for f in FIELDS} if n else {},
        "payable_abs_error_inr": {"mean": round(statistics.mean(errs), 2) if errs else None,
                                  "median": statistics.median(errs) if errs else None, "max": max(errs) if errs else None,
                                  "exact_rate": round(exact / n, 3) if n else None, "within_1_rate": round(within1 / n, 3) if n else None},
        "decision_accuracy": round(sum(conf[g][g] for g in conf) / n, 3) if n else None,
        "decision_confusion": {g: dict(v) for g, v in conf.items()},
        "fraud_flags": {"tp": flag_tp, "fp": flag_fp, "fn": flag_fn,
                        "precision": round(flag_tp / (flag_tp + flag_fp), 3) if flag_tp + flag_fp else None,
                        "recall": round(flag_tp / (flag_tp + flag_fn), 3) if flag_tp + flag_fn else None},
        "fully_correct": f"{sum(1 for x in rows if x.get('ok'))}/{n}",
        "cost_inr_per_claim": {"mean": round(statistics.mean(costs), 4) if costs else None, "max": max(costs) if costs else None},
        "latency_s_per_step": {k: {"mean": round(statistics.mean(v), 3), "p95": round(pct(v, 95), 3)} for k, v in sorted(steps.items())},
        "wall_clock_s": round(wall, 1), "rules_version": ctx.cfg["version"], "failures": failures,
        "cache": "cold (--fresh)" if a.fresh else "warm OCR cache",
    }
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "latest.json").write_text(json.dumps({"summary": report, "claims": rows}, indent=1))
    print(json.dumps(report, indent=1))
    bad = [x for x in rows if "ok" in x and not x["ok"]]
    for x in bad:
        print("MISS", {k: x.get(k) for k in ("claim_id", "decision", "gold_decision", "payable", "gold_payable", "flags", "field_errors")})
    if a.all:
        print("\nPredictions for claims without gold:")
        for x in rows:
            if "ok" not in x:
                print(f"  {x['claim_id']}: {x['decision']:8s} payable={x['payable']:>7} flags={x['flags']} lane={x['lane']}")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
