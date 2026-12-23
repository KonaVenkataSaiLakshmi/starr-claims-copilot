#!/usr/bin/env python3
"""Load test through HTTP: uploads claims from the pack the way the workbench does, keeps opening screens like officers do, and
reports how many claims an hour were finished and how fast the screens answered.

  python scripts/load_http.py --url http://localhost:8000 --pack <claims pack> --claims 60

40,000 claims a month is about 230 an hour over 22 working days of 8 hours. Never point this at a site with real claims."""
import argparse
import json
import statistics
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx

ap = argparse.ArgumentParser()
ap.add_argument("--url", required=True)
ap.add_argument("--pack", required=True, type=Path)
ap.add_argument("--claims", type=int, default=60)
ap.add_argument("--officers", type=int, default=5)
ap.add_argument("--timeout", type=float, default=900)
a = ap.parse_args()
index = json.loads((a.pack / "claims_index.json").read_text())
index = index if isinstance(index, list) else index["claims"]
run, stop, screens, errors = uuid.uuid4().hex[:6].upper(), threading.Event(), {}, []
http = httpx.Client(base_url=a.url, timeout=60, headers={"X-Officer": "Load test"})


def officer() -> None:
    while not stop.is_set():
        for path in ("/api/queue?view=all", "/api/live", "/api/metrics"):
            t = time.time()
            try:
                r = http.get(path)
                screens.setdefault(path, []).append(time.time() - t)
                if r.status_code != 200:
                    errors.append(f"{path} {r.status_code}")
            except httpx.HTTPError as e:
                errors.append(f"{path} {type(e).__name__}")
        stop.wait(3)


threads = [threading.Thread(target=officer, daemon=True) for _ in range(a.officers)]
[t.start() for t in threads]
t0, up, ids = time.time(), [], []
for i in range(a.claims):
    c = index[i % len(index)]
    cid = f"LOAD-{run}-{i:04d}"
    files = [("files", (p.name, p.read_bytes())) for p in sorted((a.pack / "claims" / c["claim_id"]).iterdir()) if p.is_file()]
    t = time.time()
    r = http.post("/api/claims", data={"policy_number": c["policy_number"], "claim_id": cid}, files=files)
    up.append(time.time() - t)
    ids.append(cid) if r.status_code == 200 else errors.append(f"upload {cid}: {r.status_code} {r.text[:80]}")
sent = time.time() - t0
left, failed = set(ids), 0
while left and time.time() - t0 < a.timeout:
    rows = {r["claim_id"]: r["status"] for off in range(0, len(ids) + 500, 500) for r in http.get(f"/api/claims?view=all&limit=500&offset={off}").json()}
    done = {i for i in left if rows.get(i) in ("ready", "failed")}
    failed += sum(rows[i] == "failed" for i in done)
    left -= done
    time.sleep(1)
took = time.time() - t0
stop.set()
[t.join(70) for t in threads]
p95 = lambda xs: sorted(xs)[int(.95 * (len(xs) - 1))]
print(json.dumps({"claims": len(ids), "failed": failed, "unfinished": len(left), "seconds": round(took), "claims_per_hour": round(3600 * (len(ids) - len(left)) / took),
                  "all_uploaded_after_s": round(sent, 1), "upload_s": {"p50": round(statistics.median(up), 3), "p95": round(p95(up), 3)},
                  "screens_s": {k: {"n": len(v), "p50": round(statistics.median(v), 3), "p95": round(p95(v), 3)} for k, v in screens.items()},
                  "errors": errors[:5], "error_count": len(errors)}, indent=1))
sys.exit(bool(left or errors))
