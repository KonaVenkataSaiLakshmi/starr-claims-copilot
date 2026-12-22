#!/usr/bin/env python3
"""Database scale benchmark (PostgreSQL). Loads N synthetic processed claims plus their registry/analytics rows with
set-based SQL, then times the queries the product runs on every screen and every worker poll.

  DATABASE_URL=postgresql://user@host/db python scripts/bench_db.py --claims 1000000

Rows are lean (small JSON), so absolute disk use is understated; the queries measured never read the JSON columns.
"""
import argparse
import os
import statistics
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.db import Repo  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--claims", type=int, default=1_000_000)
ap.add_argument("--audit", type=int, default=2_000_000)
ap.add_argument("--keep", action="store_true")
a = ap.parse_args()
url = os.environ["DATABASE_URL"]
schema = "bench"
import psycopg  # noqa: E402

with psycopg.connect(url, autocommit=True) as c:
    c.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    c.execute(f"CREATE SCHEMA {schema}")
target = f"{url}{'&' if '?' in url else '?'}options=-csearch_path%3D{schema}"
repo = Repo(target)
N = a.claims
t0 = time.time()
with psycopg.connect(target, autocommit=True) as c:
    c.execute(f"""
    INSERT INTO claims(claim_id, policy_number, status, step, progress, attempts, source, files, received_at, finished_at, next_run, lease_until, day,
       result, analysis_key, member, rules_version, timings, decision, payable, billed, cost_inr, lane, lane_rank, patient,
       final_decision, final_payable, officer, decided_at, legal_hold)
    SELECT 'B'||g, 'P'||(g%50000), 'ready','ready','{{}}',1,'bench','[]', ts, ts+1+random()*8, 0, 0, to_char(to_timestamp(ts),'YYYY-MM-DD'),
       '{{"x":1}}', 'analysis/B'||g||'.json.gz', '{{}}', 'v1', '{{"ocr_s":1.1,"extract_s":0.3,"fraud_s":0.03}}', dec, bill*0.8, bill, 0.004,
       lane, rank, 'Patient '||(g%1000),
       CASE WHEN g%10<9 THEN dec END, CASE WHEN g%10<9 THEN bill*0.8 END, CASE WHEN g%10<9 THEN 'officer'||(g%5) END,
       CASE WHEN g%10<9 THEN ts+30+random()*600 END, 0
    FROM (SELECT g, extract(epoch from now())-(g::float8/{N})*30*86400 AS ts, (20000+(g%80)*1000)::float8 AS bill,
                 (ARRAY['approve','partial','partial','query','reject'])[1+g%5] AS dec,
                 (ARRAY['fast_track','standard','standard','investigate','reject_review'])[1+g%5] AS lane,
                 (ARRAY[3,2,2,0,1])[1+g%5] AS rank FROM generate_series(1,{N}) g) s""")
    c.execute(f"""INSERT INTO claim_flags SELECT 'B'||g, (ARRAY['duplicate_bill','total_mismatch','name_age_mismatch','impossible_dates'])[1+g%4], received_at
                  FROM generate_series(1,{N}/25) g JOIN claims ON claim_id='B'||g""")
    c.execute(f"""INSERT INTO claim_deductions SELECT claim_id, cl, 500+(g%40)*100, 1+g%3, received_at
                  FROM (SELECT claim_id, received_at, row_number() OVER () AS g FROM claims WHERE lane_rank IN (2,3)) x,
                       (VALUES ('4.1'),('5.1'),('4.2'),('6.1')) v(cl) WHERE (g+length(cl)) % 3 = 0""")
    c.execute(f"""INSERT INTO bills SELECT claim_id, 'BN'||md5(claim_id), 'Hospital '||(substr(md5(claim_id),1,2)), patient, billed::text,
                  to_char(to_timestamp(received_at),'YYYY-MM-DD'), to_char(to_timestamp(received_at+86400*3),'YYYY-MM-DD'), '[]', received_at FROM claims""")
    c.execute("INSERT INTO bill_pages SELECT md5(claim_id||p), claim_id FROM claims, (VALUES ('a'),('b')) v(p)")
    c.execute(f"""INSERT INTO audit(ts, claim_id, actor, action, detail, prev_hash, hash)
                  SELECT extract(epoch from now())-g, 'B'||(g%{N}+1), 'system', 'evt', '{{}}', 'x', md5(g::text) FROM generate_series(1,{a.audit}) g""")
    for t in ("claims", "claim_flags", "claim_deductions", "bills", "bill_pages", "audit"):
        c.execute(f"ANALYZE {t}")
    # a live queue next to the history
    c.execute("INSERT INTO claims(claim_id, policy_number, status, step, progress, attempts, source, files, received_at, next_run, lease_until, day) "
              "SELECT 'Q'||g, 'P', 'queued','queued','{}',0,'bench','[]', extract(epoch from now())-g*0.001, 0, 0, '2026-12-22' FROM generate_series(1,2000) g")
print(f"loaded {N:,} claims, {a.audit:,} audit events, {N*2:,} registry pages in {time.time()-t0:.0f}s")


def timed(name, fn, runs=15, budget_ms=None):
    xs = []
    for _ in range(runs):
        t = time.perf_counter()
        fn()
        xs.append((time.perf_counter() - t) * 1000)
    xs.sort()
    p50, p95 = xs[len(xs) // 2], xs[min(len(xs) - 1, int(len(xs) * 0.95))]
    print(f"{name:58s} p50 {p50:8.1f} ms   p95 {p95:8.1f} ms")
    return p50


since = time.time() - 30 * 86400
timed("queue page (work order, 100 rows)", lambda: repo.list_claims(None, 100, 0, None, "work"))
timed("queue page 50 of 'investigate' lane", lambda: repo.list_claims("ready", 100, 5000, "investigate", "work"))
timed("flags for the 100 rows on screen", lambda: repo.flags_for([f"B{i}" for i in range(1000, 1100)]))
timed("count of queued+processing (queue depth)", repo.queue_depth)
timed("claim detail by id", lambda: repo.get_claim("B424242"))
timed("audit trail of one claim", lambda: repo.audit_for("B424242"))
timed("duplicate check: bill-number lookup", lambda: repo.other_bills("NEW", 1e18, sig={"bill_no": "BN" + "0" * 32}))
timed("duplicate check: page-hash lookup (8 pages)", lambda: repo.other_bills("NEW", 1e18, page_hashes=[f"h{i}" for i in range(8)]))
timed("duplicate check: (dates, total) lookup", lambda: repo.other_bills("NEW", 1e18, sig={"admission": "2026-12-01", "discharge": "2026-12-04", "total": "12345", "bill_no": ""}))
timed("analytics, 30-day window", lambda: repo.analytics(since), runs=5)
timed("analytics, 1-day window", lambda: repo.analytics(time.time() - 86400), runs=5)
timed("metrics (percentile inputs), 30-day window", lambda: repo.metrics(since), runs=3)
timed("audit append (chain, advisory lock)", lambda: repo.audit("B1", "bench", "evt", {"k": 1}), runs=50)


def lease_all(n_threads):
    got, lock = [], threading.Lock()

    def w():
        while (r := repo.lease_next()):
            with lock:
                got.append(r["claim_id"])
    ts = [threading.Thread(target=w) for _ in range(n_threads)]
    t = time.perf_counter()
    [x.start() for x in ts]
    [x.join() for x in ts]
    dt = time.perf_counter() - t
    assert len(got) == len(set(got)) == 2000, (len(got), len(set(got)))
    return dt


dt = lease_all(8)
print(f"{'lease 2000 jobs with 8 concurrent workers (no duplicates)':58s} {dt:6.2f} s  = {2000/dt:,.0f} leases/s with {N:,} historical rows present")
with psycopg.connect(target) as c:
    sizes = c.execute("SELECT relname, pg_size_pretty(pg_total_relation_size(c.oid)) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                      "WHERE n.nspname=%s AND relkind='r' ORDER BY pg_total_relation_size(c.oid) DESC LIMIT 6", (schema,)).fetchall()
print("table sizes:", ", ".join(f"{k} {v}" for k, v in sizes))
repo.close()
if not a.keep:
    with psycopg.connect(url, autocommit=True) as c:
        c.execute(f"DROP SCHEMA {schema} CASCADE")
