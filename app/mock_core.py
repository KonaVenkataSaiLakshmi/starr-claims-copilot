"""A local mock of Starr's SOAP core for tests and offline demos: expiring sessions, 2-6 s latency (configurable),
fault injection (SYSTEM_BUSY / dropped responses) and idempotent decision writes keyed by RequestId.
Run: uvicorn app.mock_core:app --port 8090   (MOCK_LATENCY=0 for fast tests)"""
from __future__ import annotations

import json
import os
import random
import re
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, Request, Response

app = FastAPI(title="Mock Starr core")
STATE = {
    "sessions": {}, "claims": {}, "requests": {}, "calls": 0,
    "ttl": float(os.getenv("MOCK_SESSION_TTL", "300")),
    "latency": os.getenv("MOCK_LATENCY", "0"),
    "busy_every": int(os.getenv("MOCK_BUSY_EVERY", "0")),
    "drop_next_submit_response": False,
    "members": json.loads(Path(os.getenv("MOCK_MEMBERS", "data/mock_members.json")).read_text())
    if Path(os.getenv("MOCK_MEMBERS", "data/mock_members.json")).exists() else {},
}


def tag(xml: str, name: str) -> str:
    m = re.search(rf"<(?:\w+:)?{name}>([\s\S]*?)</(?:\w+:)?{name}>", xml)
    return m.group(1).strip() if m else ""


def env(op: str, inner: str) -> Response:
    body = f'<?xml version="1.0"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><core:{op}Response xmlns:core="http://starrhealth.example/core/v1">{inner}</core:{op}Response></soap:Body></soap:Envelope>'
    return Response(body, media_type="text/xml")


def fault(code: str, msg: str = "", status: int = 500) -> Response:
    return Response(f'<?xml version="1.0"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><soap:Fault><faultcode>{code}</faultcode><faultstring>{msg or code}</faultstring></soap:Fault></soap:Body></soap:Envelope>',
                    status_code=status, media_type="text/xml")


@app.post("/")
@app.post("/core")
async def core(request: Request):
    xml = (await request.body()).decode()
    op = request.headers.get("SOAPAction", "").strip('"') or re.search(r"<core:(\w+)", xml).group(1)
    STATE["calls"] += 1
    lat = STATE["latency"]
    if lat and lat != "0":
        lo, hi = (float(x) for x in (lat.split("-") if "-" in lat else (lat, lat)))
        time.sleep(random.uniform(lo, hi))
    if STATE["busy_every"] and STATE["calls"] % STATE["busy_every"] == 0:
        return fault("SYSTEM_BUSY", "try again", 503)
    if op == "Login":
        want = os.getenv("MOCK_USER", "")                     # unset: any non-empty username is accepted (no credentials live in the repo)
        if not tag(xml, "Username") or (want and tag(xml, "Username") != want):
            return fault("LOGIN_FAILED", "bad credentials", 401)
        tok = uuid.uuid4().hex
        STATE["sessions"][tok] = time.time() + STATE["ttl"]
        return env("Login", f"<core:SessionToken>{tok}</core:SessionToken>")
    tok = tag(xml, "SessionToken")
    if STATE["sessions"].get(tok, 0) < time.time():
        return fault("SESSION_EXPIRED", "session expired", 401)
    if op == "GetPolicy":
        pn = tag(xml, "PolicyNumber")
        m = STATE["members"].get(pn)
        if not m:
            return fault("POLICY_NOT_FOUND", pn, 404)
        return env("GetPolicy", "".join(f"<core:{k}>{v}</core:{k}>" for k, v in
                                        {"PolicyNumber": pn, **m}.items()))
    if op == "SubmitClaimDecision":
        rid = tag(xml, "RequestId")
        if rid in STATE["requests"]:                       # idempotent replay
            ref = STATE["requests"][rid]
        else:
            ref = "REF-" + uuid.uuid4().hex[:8].upper()
            STATE["requests"][rid] = ref
            STATE["claims"][tag(xml, "ClaimId")] = {"decision": tag(xml, "Decision"), "payable": tag(xml, "PayableAmount"), "ref": ref}
        if STATE["drop_next_submit_response"]:
            STATE["drop_next_submit_response"] = False
            return fault("TIMEOUT", "lost response", 504)      # applied, but the caller never learns it
        return env("SubmitClaimDecision", f"<core:ReferenceNumber>{ref}</core:ReferenceNumber><core:Status>ACCEPTED</core:Status>")
    if op == "GetClaimStatus":
        c = STATE["claims"].get(tag(xml, "ClaimId"))
        if not c:
            return fault("CLAIM_NOT_FOUND", "", 404)
        return env("GetClaimStatus", f"<core:Status>RECORDED</core:Status><core:ReferenceNumber>{c['ref']}</core:ReferenceNumber><core:Decision>{c['decision']}</core:Decision><core:PayableAmount>{c['payable']}</core:PayableAmount>")
    return fault("INVALID_REQUEST", op, 400)


@app.post("/_admin")
async def admin(request: Request):
    body = await request.json()
    STATE.update({k: v for k, v in body.items() if k in {"ttl", "latency", "busy_every", "drop_next_submit_response"}})
    return {"ok": True}
