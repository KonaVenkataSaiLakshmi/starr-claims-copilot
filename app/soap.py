"""SOAP adapter for Starr's legacy core.

Properties the brief asks for, and how they are met:
  * Sessions expire      -> Login once, reuse the token, renew proactively before the TTL and reactively on a
                            session fault; renewal is single-flight (one caller logs in, the others reuse it).
  * 2-6 s, flaky         -> bounded retries with exponential backoff + jitter for transport errors, 5xx and BUSY.
  * Writes must be safe  -> every decision carries a deterministic RequestId (claim + decision + amount + revision).
                            After an *ambiguous* failure (request sent, no answer) we reconcile with GetClaimStatus
                            before sending again, so a timeout can never create a second payment instruction.
  * Contract unknown/changes -> operation names, namespace and field names live in `Contract` (env-overridable);
                            `discover()` reads the WSDL when the service publishes one and maps operations by name.
The defaults below match the contract the sandbox documents at GET / (operations, namespace, fields, faults, RequestId idempotency).
The exact SOAPAction value and live response shapes are unconfirmed: check them with `scripts/probe_core.py`.
"""
from __future__ import annotations

import base64
import hashlib
import html
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Callable

import httpx
from lxml import etree

from .rules import Member, parse_iso

TRANSIENT_CODES = {"SYSTEM_BUSY", "TIMEOUT", "TRANSPORT", "SERVICE_UNAVAILABLE"}
SESSION_CODES = {"SESSION_EXPIRED", "SESSION_INVALID", "INVALID_SESSION", "UNAUTHENTICATED"}


class CoreError(RuntimeError):
    def __init__(self, code: str, message: str = "", retryable: bool = False, sent: bool = False):
        super().__init__(f"{code}: {message}" if message else code)
        self.code, self.retryable, self.sent = code, retryable, sent   # sent: request may have reached the core


@dataclass
class Contract:
    ns: str = "http://starrhealth.example/core/v1"
    prefix: str = "core"
    paths: tuple[str, ...] = ("/core", "/soap", "/service", "")      # "/core" is the sandbox's documented endpoint (GET / prints its help page)
    ops: dict[str, str] = field(default_factory=lambda: {
        "login": "Login", "policy": "GetPolicy", "submit": "SubmitClaimDecision", "status": "GetClaimStatus"})
    session_tag: str = "SessionToken"
    session_ttl_s: float = 270.0                                   # sandbox: sessions last 5 minutes
    session_max_calls: int = 24                                    # ... or 25 calls; renew one early


def local_value(xml: str, tag: str) -> str:
    """Text of the first element whose local name matches `tag` (namespace/prefix agnostic)."""
    try:
        root = etree.fromstring(xml.encode() if isinstance(xml, str) else xml, etree.XMLParser(recover=True))
    except Exception:
        root = None
    if root is not None:
        hit = root.xpath(f"//*[translate(local-name(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')='{tag.lower()}']")
        if hit and hit[0].text:
            return hit[0].text.strip()
    m = re.search(rf"<(?:[\w.-]+:)?{re.escape(tag)}(?:\s[^>]*)?>([\s\S]*?)</(?:[\w.-]+:)?{re.escape(tag)}>", xml, re.I)
    return html.unescape(m.group(1)).strip() if m else ""


def read_fault(xml: str, status: int) -> CoreError | None:
    is_fault = bool(re.search(r"<(?:[\w.-]+:)?Fault[\s>]", xml))
    if status < 400 and not is_fault:
        return None
    text = local_value(xml, "faultstring") or local_value(xml, "Reason") or local_value(xml, "Text")
    code = local_value(xml, "faultcode") or local_value(xml, "Code")
    blob = f"{code} {text} {xml[:600]}".upper()
    for known in ("SESSION_EXPIRED", "SESSION_INVALID", "SYSTEM_BUSY", "POLICY_NOT_FOUND", "CLAIM_NOT_FOUND", "INVALID_REQUEST"):
        if known in blob:
            return CoreError(known, text, retryable=known in TRANSIENT_CODES)
    if re.search(r"SESSION|EXPIRED|UNAUTHORI[SZ]ED", blob) or status == 401:
        return CoreError("SESSION_EXPIRED", text or f"HTTP {status}")
    return CoreError(code or f"HTTP_{status}", text, retryable=status >= 500 or status in (408, 429) or "<" not in xml)


class CoreClient:
    def __init__(self, url: str, username: str, password: str, timeout: float = 20.0, max_attempts: int = 4,
                 contract: Contract | None = None, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.url = url.rstrip("/")
        self.username, self.password = username, password
        self.c = contract or Contract()
        self.max_attempts = max_attempts
        self.http = httpx.Client(timeout=httpx.Timeout(timeout, connect=10), transport=transport)
        self.sleep, self.clock = sleep, clock
        self.token, self.expires = "", 0.0
        self._lock = threading.Lock()
        self._path: str | None = None
        self.stats = {"calls": 0, "retries": 0, "logins": 0}

    # ------------------------------------------------------------------ wire
    def _envelope(self, op: str, body: str) -> str:
        p, ns = self.c.prefix, self.c.ns
        return ('<?xml version="1.0" encoding="utf-8"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" '
                f'xmlns:{p}="{ns}"><soap:Body><{p}:{op}>{body}</{p}:{op}></soap:Body></soap:Envelope>')

    def _post_once(self, op: str, body: str) -> str:
        paths = [self._path] if self._path is not None else list(self.c.paths)
        auth = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        last: CoreError | None = None
        for path in paths:
            try:
                r = self.http.post(f"{self.url}{path}", content=self._envelope(op, body).encode(),
                                   headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": op,
                                            "Authorization": f"Basic {auth}"})
            except httpx.TransportError as e:
                raise CoreError("TRANSPORT", f"{op}: {type(e).__name__}", retryable=True, sent=True) from e
            if r.status_code in (404, 405) and self._path is None and path != paths[-1]:
                last = CoreError(f"HTTP_{r.status_code}", f"{op} at {path or '/'}")
                continue                                   # endpoint discovery: try the next path
            fault = read_fault(r.text, r.status_code)
            if fault:
                fault.sent = True
                raise fault
            if "Envelope" not in r.text and self._path is None and path != paths[-1]:
                last = CoreError("NOT_SOAP", f"{op} at {path or '/'}")
                continue                                   # a plain-text help page, not the SOAP endpoint
            self._path = path
            return r.text
        raise last or CoreError("NO_ENDPOINT", op)

    def _post(self, op: str, body: str) -> str:
        """One operation with bounded retries for transient failures."""
        err: CoreError | None = None
        for attempt in range(self.max_attempts):
            if attempt:
                self.stats["retries"] += 1
                self.sleep(min(6.0, 0.5 * 2 ** attempt) + random.random() * 0.25)
            self.stats["calls"] += 1
            try:
                return self._post_once(op, body)
            except CoreError as e:
                if not e.retryable:
                    raise
                err = e
        assert err is not None
        raise err

    # --------------------------------------------------------------- session
    def _login(self) -> str:
        self.stats["logins"] += 1
        xml = self._post(self.c.ops["login"], f"<{self.c.prefix}:Username>{html.escape(self.username)}</{self.c.prefix}:Username>"
                                              f"<{self.c.prefix}:Password>{html.escape(self.password)}</{self.c.prefix}:Password>")
        tok = local_value(xml, self.c.session_tag) or local_value(xml, "Token") or local_value(xml, "SessionId")
        if not tok:
            raise CoreError("LOGIN_FAILED", "no session token in login response")
        self.token, self.expires, self._used = tok, self.clock() + self.c.session_ttl_s, 0
        return tok

    def session(self, stale: str = "") -> str:
        with self._lock:                                   # single flight: one login, everyone reuses it
            if self.token and self.clock() < self.expires and self.token != stale and getattr(self, "_used", 0) < self.c.session_max_calls:
                self._used = getattr(self, "_used", 0) + 1
                return self.token
            tok = self._login()
            self._used = 1
            return tok

    def call(self, key: str, fields: str) -> str:
        p, op = self.c.prefix, self.c.ops[key]
        tok = self.session()
        for renewal in range(3):
            try:
                return self._post(op, f"<{p}:{self.c.session_tag}>{html.escape(tok)}</{p}:{self.c.session_tag}>{fields}")
            except CoreError as e:
                if e.code not in SESSION_CODES or renewal == 2:
                    raise
                tok = self.session(stale=tok)
        raise CoreError("SESSION_EXPIRED", "could not renew session")

    # ------------------------------------------------------------------ ops
    def get_member(self, policy_number: str) -> Member:
        p = self.c.prefix
        xml = self.call("policy", f"<{p}:PolicyNumber>{html.escape(policy_number)}</{p}:PolicyNumber>")
        plan = local_value(xml, "Plan") or local_value(xml, "PlanName")
        if not plan:
            raise CoreError("POLICY_INCOMPLETE", f"no plan returned for {policy_number}")
        si = re.sub(r"[^\d.]", "", local_value(xml, "SumInsured"))
        m = Member(plan=plan, sum_insured=Decimal(si) if si else None,
                   dob=parse_iso(local_value(xml, "DateOfBirth")[:10]),
                   first_policy_start=parse_iso(local_value(xml, "FirstPolicyStartDate")[:10] or local_value(xml, "PolicyStartDate")[:10]),
                   status=local_value(xml, "Status") or None, source="soap",
                   name=local_value(xml, "MemberName") or None,
                   age=int(re.sub(r"\D", "", local_value(xml, "Age")) or 0) or None)
        if m.sum_insured is None:
            m.missing.append("sum_insured")
        if m.first_policy_start is None:
            m.missing.append("first_policy_start")
        return m

    def get_claim_status(self, claim_id: str) -> dict:
        p = self.c.prefix
        xml = self.call("status", f"<{p}:ClaimId>{html.escape(claim_id)}</{p}:ClaimId>")
        return {"status": local_value(xml, "Status"), "reference": local_value(xml, "ReferenceNumber"),
                "decision": local_value(xml, "Decision").lower(),
                "payable": int(float(re.sub(r"[^\d.]", "", local_value(xml, "PayableAmount")) or 0))}

    def submit_decision(self, claim_id: str, decision: str, amount: int, remarks: str, request_id: str) -> dict:
        p = self.c.prefix
        xml = self.call("submit", f"<{p}:ClaimId>{html.escape(claim_id)}</{p}:ClaimId><{p}:Decision>{html.escape(decision.upper())}</{p}:Decision>"
                                  f"<{p}:PayableAmount>{amount}</{p}:PayableAmount><{p}:Remarks>{html.escape(remarks[:1500])}</{p}:Remarks>"
                                  f"<{p}:RequestId>{html.escape(request_id)}</{p}:RequestId>")
        return {"reference": local_value(xml, "ReferenceNumber"), "status": local_value(xml, "Status")}

    def discover(self) -> dict[str, str]:
        """Best effort: read the WSDL (if published) and map our operations onto the service's names."""
        try:
            r = self.http.get(f"{self.url}?wsdl")
            names = re.findall(r'<(?:\w+:)?operation\s+name="([^"]+)"', r.text) if r.status_code == 200 else []
        except httpx.HTTPError:
            names = []
        from rapidfuzz import fuzz, process

        mapped: dict[str, str] = {}
        for key, want in (("login", "Login"), ("policy", "GetPolicy"), ("submit", "SubmitClaimDecision"), ("status", "GetClaimStatus")):
            best = process.extractOne(want, sorted(set(names)), scorer=fuzz.ratio) if names else None
            if best and best[1] >= 60:
                mapped[key] = best[0]
        self.c.ops.update(mapped)
        return mapped


def decision_request_id(claim_id: str, decision: str, amount: int, revision: int = 0) -> str:
    """Same decision -> same key. Remarks are excluded on purpose: rewording a note must not create a second
    payment instruction. `revision` increments on an officer override so a reversal is a new instruction."""
    return f"starr-{claim_id}-{hashlib.sha256(f'{claim_id}|{decision}|{amount}|{revision}'.encode()).hexdigest()[:20]}"


def push_decision(repo, core: CoreClient, claim_id: str, decision: str, amount: int, remarks: str, revision: int = 0) -> dict:
    """Outbox-backed, idempotent push. Safe to call repeatedly (retries, double clicks, restarts)."""
    rid = decision_request_id(claim_id, decision, amount, revision)
    repo.outbox_put(rid, claim_id, decision, amount)
    row = repo.outbox_get(rid)
    if row["state"] == "confirmed":
        return {"request_id": rid, "state": "confirmed", "reference": row["reference"], "replayed": True}
    try:
        if row["attempts"]:       # a previous attempt may have landed even though we never saw the answer
            st = core.get_claim_status(claim_id)
            if st["status"] and st["decision"] == decision.lower() and st["payable"] == amount:
                repo.outbox_update(rid, state="confirmed", reference=st["reference"])
                repo.audit(claim_id, "system", "core.reconciled", {"request_id": rid, "reference": st["reference"]})
                return {"request_id": rid, "state": "confirmed", "reference": st["reference"], "reconciled": True}
        repo.outbox_update(rid, attempts=row["attempts"] + 1, state="sending")
        out = core.submit_decision(claim_id, decision, amount, remarks, rid)
        repo.outbox_update(rid, state="confirmed", reference=out["reference"], last_error=None)
        repo.audit(claim_id, "system", "core.submitted", {"request_id": rid, "reference": out["reference"]})
        return {"request_id": rid, "state": "confirmed", "reference": out["reference"]}
    except CoreError as e:
        repo.outbox_update(rid, state="failed" if not e.retryable else "pending", last_error=str(e))
        repo.audit(claim_id, "system", "core.error", {"request_id": rid, "error": str(e)})
        raise


def core_differences(core: dict, decision: str, amount: int, reference: str | None = None) -> list[str]:
    """What the core's record of a claim says differently (empty = it has our decision). The sandbox reports status, reference and
    amount but not the decision itself, so the decision is compared only when the core sends one."""
    if core["status"].upper() in ("", "PENDING"):
        return ["the core has no decision for this claim yet"]
    out = [] if core["payable"] == amount else [f"payable: here {amount}, core {core['payable']}"]
    if core["decision"] and core["decision"] != decision.lower():
        out.append(f"decision: here {decision}, core {core['decision']}")
    if reference and core["reference"] and core["reference"] != reference:
        out.append(f"reference: here {reference}, core {core['reference']}")
    return out


def reconcile_pending(repo, core: CoreClient) -> list[dict]:
    """Settle outbox rows left in an uncertain state (crash, timeout) by asking the core what it has."""
    out = []
    for r in repo._q("SELECT * FROM outbox WHERE state IN ('pending','sending')"):
        try:
            st = core.get_claim_status(r["claim_id"])
            if not core_differences(st, r["decision"], r["amount"]):
                repo.outbox_update(r["request_id"], state="confirmed", reference=st["reference"])
                out.append({"request_id": r["request_id"], "state": "confirmed"})
            else:
                out.append({"request_id": r["request_id"], "state": r["state"], "core": st})
        except CoreError as e:
            out.append({"request_id": r["request_id"], "state": r["state"], "error": str(e)})
    return out
