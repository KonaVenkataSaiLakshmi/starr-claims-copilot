#!/usr/bin/env python3
"""Load a curated set of claims into a running server through the normal upload API, so a reviewer sees every lane.

  python scripts/seed_demo.py --pack /path/to/starr_claims_v1 [--url http://localhost:8000]

CLM004 clean approve · CLM018 cataract partial (sub-limit) · CLM010 room-rent proportionate deduction
CLM008 tampered total · CLM032 duplicate of CLM004 · CLM016 impossible dates · CLM023 name/age mismatch
"""
import argparse
import json
from pathlib import Path

import httpx

DEMO = ["CLM004", "CLM018", "CLM008", "CLM032", "CLM016", "CLM023"]      # CLM010 is uploaded by hand in the recording

ap = argparse.ArgumentParser()
ap.add_argument("--pack", required=True, type=Path)
ap.add_argument("--url", default="http://localhost:8000")
a = ap.parse_args()
index = {c["claim_id"]: c for c in json.load(open(a.pack / "claims_index.json"))}
with httpx.Client(timeout=60) as c:
    for cid in DEMO:
        files = [("files", (f, (a.pack / "claims" / cid / f).read_bytes())) for f in index[cid]["files"]]
        r = c.post(f"{a.url}/api/claims", data={"claim_id": cid, "policy_number": index[cid]["policy_number"]}, files=files)
        print(cid, r.status_code, r.json())
