"""The claim pipeline and its worker.

queue -> render/OCR -> classify -> extract -> member (SOAP, else ID card) -> fraud checks -> rules engine ->
decision -> persist + audit.  Officer actions and the SOAP push happen later, in the API.

Every step records its wall time (G1 latency per step) and the run records a cost estimate (G1 cost per claim).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import fraud as fraud_mod
from .claimdoc import ClaimAnalysis, analyze_files
from .events import Relay, make_sink
from .config import Settings
from .db import Repo
from .llm import LLM, NoLLM, Usage, cross_check_policy, make_llm
from .policy import Policy, load_policies, plan_key
from .rules import load_all_configs, Member, adjudicate, decide, load_config, parse_iso, pick_config
from .soap import CoreClient, CoreError

log = logging.getLogger("starr.pipeline")
COST_INR_PER_SEC = 0.003            # ~INR 11 per vCPU-hour of local OCR compute (override with COST_INR_PER_CPU_SEC)


def jsonable(o: Any) -> Any:
    if isinstance(o, Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    if isinstance(o, dict):
        return {k: jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(v) for v in o]
    if hasattr(o, "isoformat"):
        return o.isoformat()
    return o


@dataclass
class Context:
    settings: Settings
    repo: Repo
    policies: dict[str, Policy]
    cfg: dict
    llm: LLM
    core: CoreClient | None = None
    policy_warnings: list[str] = field(default_factory=list)
    claim_graph: Any = None
    copilot_graph: Any = None
    all_cfgs: list = field(default_factory=list)
    blobs: Any = None
    ocr_cache: Any = None


def build_context(settings: Settings, core: CoreClient | None = None, llm: LLM | None = None) -> Context:
    import os

    from .storage import BlobCache, DirCache, make_store

    from . import ocr as _ocr
    _ocr.configure(settings)
    blobs = make_store(settings)
    repo = Repo(settings.effective_database, blobs, settings.db_pool_size)
    if hasattr(blobs, "bind"):
        blobs.bind(repo)                                      # BLOB_BACKEND=db: objects live in the same database
    policies = load_policies(settings.policies_dir)
    all_cfgs = load_all_configs(settings.rules_dir)
    cfg = pick_config(all_cfgs, load_config(settings.rules_dir, settings.rules_version), None, settings.rule_mode)      # in force today
    llm = llm or make_llm(settings)
    if core is None and settings.soap_url:
        core = CoreClient(settings.soap_url, settings.soap_user, settings.soap_password, settings.soap_timeout,
                          max_attempts=settings.max_attempts)
    ocr_cache = BlobCache(blobs) if settings.use_blob_ocr_cache else DirCache(settings.data_dir / "ocr_cache")
    ctx = Context(settings, repo, policies, cfg, llm, core, all_cfgs=all_cfgs, blobs=blobs, ocr_cache=ocr_cache)
    for p in policies.values() if llm.startup_check else ():
        ctx.policy_warnings += [f"{p.plan}: {w}" for w in cross_check_policy(llm, p)]
    return ctx


# ------------------------------------------------------------------ member
def member_from_id_card(ca: ClaimAnalysis) -> Member:
    idc = (ca.by_type("id") or [None])[0]
    m = Member(source="id_card", missing=["first_policy_start"])
    if idc:
        f = idc.fields
        m.plan = str(f["plan"].value) if "plan" in f else None
        m.sum_insured = Decimal(f["sum_insured"].value) if "sum_insured" in f else None
        m.dob = parse_iso(f["dob"].value) if "dob" in f else None
    if not plan_key(m.plan):
        m.missing.append("plan")
    if m.sum_insured is None:
        m.missing.append("sum_insured")
    return m


def resolve_member(ctx: Context, policy_number: str, ca: ClaimAnalysis) -> Member:
    idm = member_from_id_card(ca)
    if ctx.core is not None:
        try:
            m = ctx.core.get_member(policy_number)
            m.dob = m.dob or idm.dob                       # the core is authoritative, the card fills gaps
            m.sum_insured = m.sum_insured or idm.sum_insured
            m.missing = [x for x in m.missing if x != "sum_insured" or m.sum_insured is None]
            return m
        except CoreError as e:
            ctx.repo.audit(ca.claim_id, "system", "core.member_unavailable", {"error": str(e)})
    if ctx.settings.core_fallback == "assume_eligible":       # evaluation / demo only; documented in README
        idm.missing = [x for x in idm.missing if x != "first_policy_start"]
        idm.assume_waiting_ok = True
        idm.source = "id_card(assumed_eligible)"
    return idm


# ----------------------------------------------------------------- pipeline
def _eyes(text: str) -> int:
    return 2 if re.search(r"bilateral|both eyes|\bboth\b|left and right|\bB/L\b", text, re.I) else 1


def process_claim(ctx: Context, claim_id: str) -> dict:
    """Run the claim workflow graph (app/graph.py). Routing inside it is deterministic code."""
    if ctx.repo.earlier_inflight(claim_id):                    # same-policy claims that arrived first finish first, so a resubmitted bill is always seen
        ctx.repo.defer(claim_id, 2.0)
        return {"deferred": True}
    if ctx.claim_graph is None:
        from .graph import build_claim_graph
        ctx.claim_graph = build_claim_graph(ctx)
    import shutil
    import tempfile
    from pathlib import Path

    ctx.settings.scratch_dir.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=f"{claim_id}-", dir=ctx.settings.scratch_dir))     # per-claim working set, always removed
    try:
        out = ctx.claim_graph.invoke({"claim_id": claim_id, "t0": time.perf_counter(), "scratch": str(scratch)})
        return out["result"]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _finish_review(ctx: Context) -> bool:
    from .graph import finish_review
    try:
        return finish_review(ctx)
    except Exception:                                          # its lease runs out and it is tried again
        log.exception("a clause review could not be finished")
        return False


class Worker:
    def __init__(self, ctx: Context, threads: int | None = None):
        self.ctx = ctx
        self.n = threads or ctx.settings.worker_threads
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def _housekeeping(self) -> None:
        """Every process that runs workers also keeps the rollups and audit checkpoints fresh (idempotent, cheap)."""
        last_cp = 0.0
        while not self._stop.wait(600):
            try:
                self.ctx.repo.refresh_recent_stats(7)
                if time.time() - last_cp > 3600:
                    last_cp = time.time()
                    self.ctx.repo.audit_checkpoint()
            except Exception:
                pass

    def start(self) -> None:
        threading.Thread(target=self._housekeeping, name="housekeeping", daemon=True).start()
        sink = make_sink(self.ctx.settings)
        if sink is not None:                                  # leased in the DB, so any number of processes may run this
            self.relay = Relay(self.ctx.repo, sink)
            self.relay.start()
        for i in range(self.n):
            t = threading.Thread(target=self._loop, name=f"worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        if getattr(self, "relay", None):
            self.relay.stop()

    def join(self, timeout: float = 60) -> None:
        end = time.time() + timeout
        for t in self._threads:
            t.join(max(0.1, end - time.time()))

    def _loop(self) -> None:
        repo, next_look = self.ctx.repo, 0.0
        while not self._stop.is_set():
            row = repo.lease_next()
            if not row:
                if time.time() >= next_look:                 # nothing new: finish clause reviews the model could not answer before
                    next_look = time.time() + (0 if _finish_review(self.ctx) else 5)
                time.sleep(0.4)
                continue
            cid = row["claim_id"]
            try:
                process_claim(self.ctx, cid)
            except Exception as e:                          # retry with backoff, then fail visibly
                outcome = repo.retry_or_fail(cid, f"{type(e).__name__}: {e}", self.ctx.settings.max_attempts)
                repo.audit(cid, "system", f"processing.{outcome}", {"error": f"{type(e).__name__}: {e}"[:300]})

    def drain(self, timeout: float = 600) -> None:
        """Block until the queue is empty (used by evals and tests)."""
        end = time.time() + timeout
        while time.time() < end:
            if self.ctx.repo.queue_depth() == 0:
                return
            time.sleep(0.3)
        raise TimeoutError("queue did not drain")


def drive(ctx: Context, budget_s: float, target: str | None = None) -> int:
    """Serverless stand-in for the worker threads: do queued work inside the calling request.
    Leases and runs jobs (oldest first) until `target` is finished, the queue is empty/backing off, or `budget_s` has passed.
    A job that has started always runs to completion; its lease outlives the function limit, so a killed request is retried."""
    repo, end, n = ctx.repo, time.time() + budget_s, 0
    while True:
        if target:
            row = repo.get_claim(target)
            if row and row["status"] in ("ready", "failed"):
                break
        if n and time.time() >= end:
            break
        job = repo.lease_next(lease_s=330)
        if not job:
            break
        cid = job["claim_id"]
        try:
            process_claim(ctx, cid)
        except Exception as e:
            outcome = repo.retry_or_fail(cid, f"{type(e).__name__}: {e}", ctx.settings.max_attempts)
            repo.audit(cid, "system", f"processing.{outcome}", {"error": f"{type(e).__name__}: {e}"[:300]})
        n += 1
    while not target and time.time() < end and not repo.queue_depth() and _finish_review(ctx):
        pass                                                   # nobody is waiting: finish clause reviews that are due
    return n
