#!/usr/bin/env python3
"""Check this adapter against the REAL policy core, using credentials from the environment (never from the repo).

  SOAP_URL=... SOAP_USER=... SOAP_PASSWORD=... python scripts/probe_core.py [--policies STH2400222 STH2400074 ...] [--raw]

What it does (read-only unless --submit):
  1. Login, then GetPolicy for each policy number; prints what the adapter understood (plan, sum insured, DOB,
     first policy start, member name, age) and which fields came back empty.
  2. --raw also prints the raw GetPolicy XML of the first policy, to compare against the field names in app/soap.py.
  3. A POLICY_NOT_FOUND probe: confirms the fault is recognised.
  4. --submit CLAIM_ID  sends ONE QUERY decision twice with the same RequestId and checks the core returns the same
     ReferenceNumber (idempotency), then reads it back with GetClaimStatus. This creates a submission in the core.
Exit code 0 only if every check passed. Paste the output when something differs.
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import Settings  # noqa: E402  (also loads .env)
from app.soap import CoreClient, CoreError, decision_request_id  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--policies", nargs="*")
    ap.add_argument("--raw", action="store_true")
    ap.add_argument("--submit", metavar="CLAIM_ID")
    a = ap.parse_args()
    st = Settings()
    if not (st.soap_url and st.soap_user and st.soap_password):
        print("set SOAP_URL, SOAP_USER and SOAP_PASSWORD (in the environment or .env)")
        return 2
    policies = a.policies
    if not policies:
        reg = Path(__file__).resolve().parent.parent / "data" / "policy_register.json"
        policies = sorted(json.loads(reg.read_text())["policies"])[:3] if reg.exists() else []
    core = CoreClient(st.soap_url, st.soap_user, st.soap_password, st.soap_timeout)
    ok = True
    try:
        core.session()
        print(f"OK   login at {st.soap_url}{core._path}")
    except CoreError as e:
        print(f"FAIL login: {e.code} {e}  (check SOAP_URL / SOAP_USER / SOAP_PASSWORD)")
        return 1
    for pn in policies:
        try:
            m = core.get_member(pn)
            empty = [f for f in ("plan", "sum_insured", "dob", "first_policy_start", "name", "age") if getattr(m, f) in (None, "")]
            print(f"OK   {pn}: plan={m.plan} sum_insured={m.sum_insured} dob={m.dob} first_policy_start={m.first_policy_start} "
                  f"name={m.name!r} age={m.age}" + (f"   EMPTY: {', '.join(empty)}" if empty else ""))
            ok &= "first_policy_start" not in empty and "plan" not in empty
        except CoreError as e:
            ok = False
            print(f"FAIL {pn}: {e.code} {e}")
        if a.raw and pn == policies[0]:
            p = core.c.prefix
            print("--- raw GetPolicy response ---")
            print(core.call("policy", f"<{p}:PolicyNumber>{pn}</{p}:PolicyNumber>")[:3000])
    try:
        core.get_member("ZZZ0000000")
        print("FAIL unknown policy did not fault")
        ok = False
    except CoreError as e:
        print(f"OK   unknown policy -> {e.code}")
        ok &= e.code in ("POLICY_NOT_FOUND", "INVALID_REQUEST")
    print(f"endpoint used: {st.soap_url}{core._path}   calls={core.stats['calls']} logins={core.stats['logins']}")
    if a.submit:
        rid = decision_request_id(a.submit, "query", 0, 1)
        r1 = core.submit_decision(a.submit, "query", 0, "probe_core idempotency check", rid)
        r2 = core.submit_decision(a.submit, "query", 0, "probe_core idempotency check", rid)
        same = r1["reference"] == r2["reference"] and bool(r1["reference"])
        print(f"{'OK  ' if same else 'FAIL'} submit twice with one RequestId -> {r1['reference']} / {r2['reference']}")
        print("status:", core.get_claim_status(a.submit))
        ok &= same
    print("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
