"""Build the policy/claims register from the real claims pack (no invented values).

  python scripts/build_register.py --pack /path/to/starr_claims_v1

For every claim in claims_index.json the claim is read with the normal pipeline; the member's plan, sum insured and date of birth come
from the member ID card in that claim, the patient and dates from its bill/discharge pages. Nothing is made up: a value the documents
do not give (first policy start date) is left out, and the real SOAP core remains the authority for it.

Writes data/policy_register.json  {policy -> member facts + the claims filed under it}
       data/mock_members.json     members only, for the mock core used in Docker demos
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CORE_FALLBACK", "assume_eligible")

from app.config import get_settings  # noqa: E402
from app.pipeline import Worker, build_context  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--pack", required=True, type=Path)
a = ap.parse_args()
tmp = Path(tempfile.mkdtemp(prefix="starr-register-"))
os.environ["DATA_DIR"] = str(tmp)
if (ROOT / "data" / "ocr_cache").exists():
    shutil.copytree(ROOT / "data" / "ocr_cache", tmp / "ocr_cache", dirs_exist_ok=True)
ctx = build_context(get_settings())
worker = Worker(ctx, threads=2)
worker.start()
index = json.load(open(a.pack / "claims_index.json"))
for c in index:
    ctx.repo.enqueue(c["claim_id"], c["policy_number"], [str(a.pack / "claims" / c["claim_id"] / f) for f in c["files"]], "register")
    worker.drain(900)
worker.stop()

reg: dict[str, dict] = {}
for c in index:
    row = ctx.repo.get_claim(c["claim_id"])
    pol = reg.setdefault(c["policy_number"], {"policy_number": c["policy_number"], "claims": [], "patients": []})
    entry = {"claim_id": c["claim_id"], "status": row["status"], "files": len(c["files"])}
    if row["status"] == "ready":
        res = json.loads(row["result"])
        f = res["fields"]
        entry.update(patient=f["patient_name"], admission=f["admission_date"], discharge=f["discharge_date"], diagnosis=f["diagnosis"], billed=f["total_billed"])
        m = json.loads(row["member"] or "{}")
        for k_src, k in (("plan", "plan"), ("sum_insured", "sum_insured"), ("dob", "date_of_birth")):
            if m.get(k_src) and not pol.get(k):
                pol[k] = m[k_src]
        if f["patient_name"] and f["patient_name"] not in pol["patients"]:
            pol["patients"].append(f["patient_name"])
    pol["claims"].append(entry)
from app.policy import plan_key  # noqa: E402
TITLES = {"smart": "Starr Smart Health", "family": "Starr Family Floater", "senior": "Starr Senior Care"}
for pol in reg.values():
    if pol.get("plan") and plan_key(pol["plan"]):
        pol["plan"] = TITLES[plan_key(pol["plan"])]
    pol["source"] = "member ID card in the claims pack (first_policy_start is not on the card; the SOAP core supplies it)"
out = {"generated_from": str(a.pack.name), "policies": reg}
(ROOT / "data").mkdir(exist_ok=True)
(ROOT / "data" / "policy_register.json").write_text(json.dumps(out, indent=1, default=str))
members = {p: {k: v for k, v in {"Plan": r.get("plan"), "SumInsured": r.get("sum_insured"), "DateOfBirth": r.get("date_of_birth"),
                                  "MemberName": (r["patients"] or [None])[0]}.items() if v} for p, r in reg.items()}
(ROOT / "data" / "mock_members.json").write_text(json.dumps(members, indent=1, default=str))
print(f"{len(reg)} policies, {len(index)} claims -> data/policy_register.json, data/mock_members.json")
