"""HTTP API: the automated-test hook, the officer workbench API, metrics, copilot chat and the SOAP push."""
from __future__ import annotations

import hashlib
import ipaddress
import shutil
import threading
import json
import mimetypes
import socket
import statistics
import tempfile
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi import Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import ROOT, Settings, get_settings
from .assistant import Assistant
from .assistant import Reply as AssistantReply
from .outcome import label as outcome_label
from . import agents, needs
from .db import Repo
from .intake import IntakeEngine
from .rules import AUTO_OFFICER
from .report import build_report, render_html
from .storage import BlobNotFound, get_json_gz
from .pipeline import Context, Worker, build_context
from .schemas import CopilotReply, EvalStatus, IntakeReply, TicketClose, TicketList, TicketOut
from .pages import PageGone, page_jpeg
from .storage import ingest_original, materialize
from .soap import CoreError, core_differences, push_decision, reconcile_pending

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_FILES = 60
MAX_PIECES, MAX_PIECE_BYTES = 8, 4 * 1024 * 1024      # a large upload arrives in pieces
DECISIONS = ("approve", "partial", "reject", "query")


# ------------------------------------------------------------------------------ downloads
def _check_url(url: str, allow_private: bool) -> None:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise HTTPException(400, f"unsupported file URL: {url[:80]}")
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except socket.gaierror:
        raise HTTPException(400, f"cannot resolve host {u.hostname}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise HTTPException(400, "file URL resolves to a private address")      # SSRF guard


def _ext_for(head: bytes, ctype: str, url: str) -> str:
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"\xff\xd8"):
        return ".jpg"
    if head.startswith(b"\x89PNG"):
        return ".png"
    ext = mimetypes.guess_extension(ctype.split(";")[0].strip()) if ctype else None
    return ext or Path(urlparse(url).path).suffix or ".bin"


def download_files(urls: list[str], dest: Path, allow_private: bool = False) -> list[str]:
    dest.mkdir(parents=True, exist_ok=True)
    for u in urls:
        _check_url(u, allow_private)

    def one(i_url: tuple[int, str]) -> str:
        i, url = i_url
        last: Exception | None = None
        for attempt in range(3):                                    # transient network errors are retried
            try:
                with httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=True, max_redirects=3) as c:
                    r = c.get(url)
                    r.raise_for_status()
                    if len(r.content) > MAX_FILE_BYTES:
                        raise HTTPException(413, "file too large")
                    path = dest / f"{i:03d}{_ext_for(r.content[:8], r.headers.get('content-type', ''), url)}"
                    path.write_bytes(r.content)
                    return str(path)
            except HTTPException:
                raise
            except Exception as e:
                last = e
                time.sleep(0.5 * 2 ** attempt)
        raise HTTPException(502, f"could not download {url[:80]}: {type(last).__name__}")

    with ThreadPoolExecutor(max_workers=min(8, len(urls) or 1)) as ex:
        return list(ex.map(one, list(enumerate(urls))))


# --------------------------------------------------------------------------------- models
class NetworkIn(BaseModel):
    network: bool


class EvalClaim(BaseModel):
    claim_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    policy_number: str = Field(min_length=1, max_length=40)
    files: list[str] = Field(min_length=1, max_length=MAX_FILES)
    network: bool | None = None            # was the hospital a network hospital (policy clause 1.2)? It says nothing about where the files are


class DecisionIn(BaseModel):
    action: str = Field(pattern="^(approve|override)$")
    decision: str | None = None
    payable_amount: int | None = Field(default=None, ge=0)
    reason: str = ""


class AskIn(BaseModel):
    text: str = Field(min_length=1, max_length=600)
    session_id: str | None = Field(default=None, max_length=64)


class ChatIn(BaseModel):
    question: str = Field(min_length=2, max_length=1000)


def jload(s):
    return json.loads(s) if s else None


# ---------------------------------------------------------------------------------- app
def create_app(settings: Settings | None = None, ctx: Context | None = None, start_worker: bool = True) -> FastAPI:
    st = settings or get_settings()
    holder: dict = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        c = C()
        if start_worker and st.run_worker:
            holder["worker"] = Worker(c)
            holder["worker"].start()
            if c.core is not None:
                try:
                    reconcile_pending(c.repo, c.core)
                except Exception:
                    pass
        yield
        if "worker" in holder:
            holder["worker"].stop()

    app = FastAPI(title="Starr claims copilot", version="1.0.0", lifespan=lifespan)

    _build = threading.Lock()

    def C() -> Context:
        if "ctx" not in holder:                                  # serverless runtimes may not run the lifespan hook: build on first use
            with _build:
                if "ctx" not in holder:
                    holder["ctx"] = ctx or build_context(st)
        return holder["ctx"]

    def kick(wait_turn: bool = True) -> None:
        """Serverless: start /api/work in a request of its own and do not wait for it, so a claim runs even if nobody polls.
        If a claim is already running, its request goes on to the next one by itself (one at a time keeps within the model's limits)."""
        if not (st.drive_on_poll and st.kick_url) or (wait_turn and C().repo.running()):
            return
        try:
            httpx.post(st.kick_url + "/api/work", timeout=httpx.Timeout(3, read=0.5))
        except httpx.HTTPError:
            pass                                                        # the expected read timeout; otherwise the next poll runs it

    def nudge(claim_id: str | None = None) -> int:
        """No background worker on serverless hosts: a poll for status (or the queue) is what runs the queued claims."""
        if st.drive_on_poll:
            from .pipeline import drive
            try:
                return drive(C(), st.drive_budget_s, claim_id)
            except Exception:
                pass
        return 0

    def officer(x_officer: str | None = Header(default=None), authorization: str | None = Header(default=None)) -> str:
        if st.officer_token and authorization != f"Bearer {st.officer_token}":
            raise HTTPException(401, "officer token required")
        if not x_officer or len(x_officer.strip()) < 2:
            raise HTTPException(400, "X-Officer header (officer name) is required for decisions")
        if x_officer.strip().lower() == AUTO_OFFICER.lower():
            raise HTTPException(400, "that name belongs to the automatic officer; use your own")
        return x_officer.strip()[:80]

    def reader(x_officer: str | None = Header(default=None), authorization: str | None = Header(default=None)) -> str:
        """Looking things up needs the token (if one is set) but not a name; the audit log then records the actor as "guest".
        Decisions, holds and overrides still require a name through `officer`."""
        if st.officer_token and authorization != f"Bearer {st.officer_token}":
            raise HTTPException(401, "officer token required")
        return (x_officer or "").strip()[:80] if x_officer and len(x_officer.strip()) >= 2 else "guest"

    # ------------------------------------------------------------------ health / meta
    @app.get("/health")
    def health():
        c = C()
        return {"status": "ok", "version": st.app_version, "public_url": st.public_base_url or None, "chat_history_days": st.chat_history_days, "data_notice": st.data_notice, "rules_version": c.cfg["version"], "plans": sorted(c.policies), "llm": c.llm.name,
                "core": "configured" if c.core else "not configured",
                "secrets_set": {"llm_api_key": bool(st.llm_api_key), "soap_credentials": bool(st.soap_url and st.soap_user and st.soap_password),
                                "officer_token": bool(st.officer_token), "azure_ocr": st.azure_configured},          # booleans only, never values
                 "core_fallback": st.core_fallback, "eval_api": st.enable_eval_api,
                "policy_warnings": c.policy_warnings, "setup_warnings": _warnings(), "database": "postgresql" if c.repo.pg else "sqlite",
                "blobs": st.blob_backend, "ocr_engine": st.ocr_engine, "serverless": st.drive_on_poll, "queue_depth": c.repo.queue_depth(), "embedded_worker": "worker" in holder}

    def _warnings() -> list[str]:
        w = []
        if st.drive_on_poll and not st.database_url:
            w.append("serverless without DATABASE_URL: data lives in /tmp and is lost between instances")
        if st.ocr_engine == "azure" and not st.azure_configured:
            w.append("OCR_ENGINE=azure needs AZURE_DI_ENDPOINT and AZURE_DI_KEY")
        if st.drive_on_poll and st.ocr_engine == "tesseract":
            w.append("no OCR engine on serverless: set AZURE_DI_ENDPOINT and AZURE_DI_KEY")
        missing = [k for k, v in (("SOAP_URL", st.soap_url), ("SOAP_USER", st.soap_user), ("SOAP_PASSWORD", st.soap_password)) if not v]
        if missing:
            w.append(f"policy core not fully configured: set {', '.join(missing)} (member details cannot be verified without it)")
        if C().llm.name == "none":
            w.append("no language model: set LLM_PROVIDER, LLM_MODEL and LLM_API_KEY (clause review is a required step)")
        return w

    @app.get("/api/rules")
    def rules():
        c = C()
        return {"version": c.cfg["version"], "file": c.cfg.get("_file"), "summary": c.cfg.get("summary"),
                "claim_types": [t["id"] for t in c.cfg["claim_types"]], "decision": c.cfg["decision"], "model": c.cfg["model"],
                "policies": {k: {"title": p.title, "clauses": p.clauses} for k, p in c.policies.items()}}

    # ------------------------------------------------------- automated-test hook (exact contract)
    if st.enable_eval_api:
        @app.post("/api/eval/claims")
        def eval_submit(body: EvalClaim, request: Request):
            c = C()
            dest = st.data_dir / "uploads" / body.claim_id
            if all("://" in f for f in body.files):
                paths = download_files(body.files, dest, allow_private=bool(st.download_allow_hosts == "*"))
            else:                                                       # local files, only under the data dir
                root = (st.data_dir / "uploads").resolve()
                paths = []
                for f in body.files:
                    p = Path(f).resolve()
                    if root not in p.parents and p != root:
                        raise HTTPException(400, "local files must live under the uploads directory")
                    paths.append(str(p))
            refs = _ingest(c, paths, dest)
            c.repo.enqueue(body.claim_id, body.policy_number, refs, "eval", body.network)
            c.repo.audit(body.claim_id, "eval-hook", "received", {"files": len(refs), "network": body.network})
            kick()
            base = st.public_base_url or str(request.base_url).rstrip("/")
            return {"status_url": f"{base}/api/eval/claims/{body.claim_id}/status"}

        @app.get("/api/eval/claims/{claim_id}/status")
        def eval_status(claim_id: str):
            row = C().repo.get_claim(claim_id)
            if not row:
                raise HTTPException(404, "unknown claim")
            if row["status"] in ("queued", "processing"):
                nudge(claim_id)
                row = C().repo.get_claim(claim_id) or row
            out = {"status": row["status"]}
            if row["status"] == "ready":
                r = jload(row["result"])
                out["result"] = {"decision": r["decision"], "payable_amount": r["payable_amount"], "fields": r["fields"],
                                 "fraud_flags": r["fraud_flags"], "reason": r["reason"], "citations": r["citations"],
                                 "ledger": r["ledger"], "rules_version": r["rules_version"], "claim_type": _claim_type(r)}
                try:                                                    # the contract is enforced, not assumed
                    EvalStatus.model_validate(out)
                except Exception as e:
                    return {"status": "failed", "error": f"result failed contract validation: {str(e)[:200]}"}
            elif row["status"] == "failed":
                out["error"] = row["error"]
            else:
                out["progress"] = jload(row["progress"])
            return out

    def _claim_type(r: dict) -> str:
        """inpatient | daycare. Claims processed before this was recorded are told apart by their dates."""
        f = r["fields"]
        return r.get("care") or ("daycare" if f.get("admission_date") and f["admission_date"] == f.get("discharge_date") else "inpatient")

    def _scratch() -> Path:
        st.scratch_dir.mkdir(parents=True, exist_ok=True)
        return st.scratch_dir

    # ---------------------------------------------------------------- workbench: intake + queue
    def _ingest(c: Context, paths: list[str], staging: Path) -> list[str]:
        """Move received files into the object store (content-addressed) and drop the staging copy."""
        try:
            return [ingest_original(c.blobs, Path(p)) for p in paths]
        finally:
            if staging.exists() and (st.data_dir / "uploads").resolve() in staging.resolve().parents:
                shutil.rmtree(staging, ignore_errors=True)

    @app.put("/api/uploads/{uid}/{n}")
    async def upload_piece(uid: str, n: int, request: Request):
        """One piece of a large file (Vercel refuses requests over 4.5 MB). The claim or chat message that follows names the pieces in `big`."""
        _limit(request, 300)
        if not re.fullmatch(r"[0-9a-f]{32}", uid) or not 0 <= n < MAX_PIECES:
            raise HTTPException(400, "bad upload id")
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > MAX_PIECE_BYTES:
                raise HTTPException(413, "piece too large")
        await run_in_threadpool(C().blobs.put_bytes, f"parts/{uid}/{n}", bytes(data))
        return {"received": len(data)}

    def _join_pieces(big: str, dest: Path) -> list[tuple[str, Path]]:
        """Put the files that came in pieces back together: [(name, path)]."""
        try:
            items = [(str(x["id"]), int(x["parts"]), str(x["name"])[:200]) for x in json.loads(big or "[]")]
        except (ValueError, TypeError, KeyError):
            raise HTTPException(400, "bad list of uploaded files")
        if len(items) > MAX_FILES or any(not re.fullmatch(r"[0-9a-f]{32}", i) or not 1 <= p <= MAX_PIECES for i, p, _ in items):
            raise HTTPException(400, "bad list of uploaded files")
        out, blobs = [], C().blobs
        for uid, parts, name in items:
            path = dest / f"big-{uid}"
            try:
                with open(path, "wb") as fh:
                    for n in range(parts):
                        fh.write(blobs.get_bytes(f"parts/{uid}/{n}"))
            except BlobNotFound:
                raise HTTPException(400, f"{name} did not arrive completely; please send it again")
            if path.stat().st_size > MAX_FILE_BYTES:
                raise HTTPException(413, f"{name} too large")
            for n in range(parts):
                blobs.delete(f"parts/{uid}/{n}")
            out.append((name, path))
        return out

    def _file_response(data: bytes, ctype: str, headers: dict) -> Response:
        """Sent in chunks when large: Vercel also limits an unstreamed answer to 4.5 MB."""
        if len(data) <= MAX_PIECE_BYTES:
            return Response(data, media_type=ctype, headers=headers)
        return StreamingResponse((data[i:i + (1 << 20)] for i in range(0, len(data), 1 << 20)), media_type=ctype, headers=headers)

    @app.post("/api/claims")
    def upload_claim(policy_number: str = Form(...), claim_id: str = Form(""), files: list[UploadFile] = File(default=[]), big: str = Form(""),
                     network: bool | None = Form(None)):
        """Policy number is mandatory; the claim id is optional and generated when left blank. `network`: was it a network hospital? Leave it out when not known."""
        c = C()
        if len(files) > MAX_FILES or not (files or big):
            raise HTTPException(400, f"1 to {MAX_FILES} files")
        policy_number = re.sub(r"[\s-]+", "", policy_number or "").upper()
        if not policy_number:
            raise HTTPException(400, "policy number is required")
        if not re.fullmatch(r"[A-Z0-9]{4,40}", policy_number):
            raise HTTPException(400, "policy number looks wrong: letters and digits only, e.g. STH2400074")
        claim_id = (claim_id or "").strip() or f"CLM-{time.strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
        if c.repo.get_claim(claim_id):
            raise HTTPException(409, f"claim id {claim_id} already exists; leave it blank to get a new one")
        if not claim_id.replace("-", "").replace("_", "").replace(".", "").isalnum():
            raise HTTPException(400, "invalid claim id")
        dest = st.data_dir / "uploads" / claim_id
        dest.mkdir(parents=True, exist_ok=True)
        paths = []
        for i, f in enumerate(files):
            head = f.file.read(8)
            f.file.seek(0)
            p = dest / f"{i:03d}{_ext_for(head, f.content_type or '', f.filename or '')}"
            size = 0
            with open(p, "wb") as out:                              # streamed to disk: memory use does not grow with file size
                while chunk := f.file.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        shutil.rmtree(dest, ignore_errors=True)
                        raise HTTPException(413, f"{f.filename} too large")
                    out.write(chunk)
            paths.append(str(p))
        for name, p in _join_pieces(big, dest):
            with open(p, "rb") as fh:
                q = p.with_name(f"{len(paths):03d}{_ext_for(fh.read(8), '', name)}")
            p.rename(q)
            paths.append(str(q))
        refs = _ingest(c, paths, dest)
        c.repo.enqueue(claim_id, policy_number, refs, "workbench", network)
        c.repo.audit(claim_id, "workbench", "received", {"files": len(refs), "network": network})
        kick()
        return {"claim_id": claim_id, "status": "queued"}

    def summary(r, flags: dict | None = None) -> dict:
        fin = r["finished_at"]
        return {"claim_id": r["claim_id"], "policy_number": r["policy_number"], "status": r["status"], "step": r["step"],
                "progress": jload(r["progress"]), "decision": r["decision"], "payable": r["payable"], "lane": r["lane"],
                "outcome": (outcome_label(r["billed"], r["payable"]) if r["status"] == "ready" and r["payable"] is not None else None),
                "flags": sorted((flags or {}).get(r["claim_id"], [])), "patient": r["patient"], "billed": r["billed"],
                "received_at": r["received_at"], "finished_at": fin,
                "processing_s": round(fin - r["received_at"], 2) if fin else None,
                "final_decision": r["final_decision"], "final_payable": r["final_payable"], "officer": r["officer"],
                "decided_at": r["decided_at"], "push_state": r["push_state"], "error": r["error"],
                "network": None if r["network"] is None else bool(r["network"]), "care": r["care"], "legal_hold": bool(r["legal_hold"]), "purged": r["purged_at"] is not None}

    @app.api_route("/api/work", methods=["GET", "POST"])           # GET as well: that is what Vercel Cron sends
    def work(user_agent: str = Header(default="")):
        """Serverless only: run waiting claims inside this request. Open screens send it on the side, so the screens themselves
        answer at once and can show the progress. Does nothing where a worker is running."""
        done, c = nudge(), C()
        depth = c.repo.queue_depth()
        if done and depth:
            kick(wait_turn=False)                                       # time is up but claims are left: carry on in a new request
        if user_agent.startswith("vercel-cron"):                        # once a day: pieces of uploads that were never finished
            for key, created, _ in list(c.blobs.iter("parts/")):
                if created < time.time() - 86400:
                    c.blobs.delete(key)
        waiting, due = c.repo.reviews_waiting()
        if st.drive_on_poll and not depth and due is not None and 0 < due - time.time() < 60:
            time.sleep(due - time.time())                               # the model's limit clears within the minute: finish the review here
            nudge()
        return {"queue_depth": depth, "reviews_waiting": waiting}

    @app.get("/api/claims")
    def list_claims(response: Response, view: str = "work", status: str | None = None, lane: str | None = None,
                    limit: int = 100, offset: int = 0, q: str = ""):
        """q: part of a claim ID, patient name or policy number.  view=work (default): the open queue, in-flight and failed first, then undecided by lane priority and age.
        view=attention: failed, or a person must check something.  view=processing: queued or being read.
        view=ready: calculated with no open question.  view=decided: recent decisions.  view=all: newest first (optionally status / lane).  Total in X-Total-Count."""
        limit, offset = max(1, min(limit, 500)), max(0, offset)
        if view not in (*Repo.VIEWS, "all"):
            raise HTTPException(400, "view must be one of: " + ", ".join((*Repo.VIEWS, "all")))
        repo = C().repo
        v = None if view == "all" else view
        if q.strip():
            rows, total = repo.search_claims(q.strip()[:80], v, limit, offset)
            response.headers["X-Total-Count"] = str(total)
            flags = repo.flags_for([r["claim_id"] for r in rows])
            return [summary(r, flags) for r in rows]
        rows = repo.list_claims(status, limit, offset, lane, view=v)
        flags = repo.flags_for([r["claim_id"] for r in rows])
        response.headers["X-Total-Count"] = str(repo.count_view(v, status))
        return [summary(r, flags) for r in rows]

    @app.get("/api/queue")
    def queue_page(view: str = "all", limit: int = 50, offset: int = 0, q: str = ""):
        """What the queue screen draws, in one call: the count of every filter, one page of claims and the total in the chosen filter."""
        page, counts = Response(), C().repo.view_counts()
        rows = list_claims(page, view=view, limit=limit, offset=offset, q=q)
        due = C().repo.reviews_waiting()[1]
        return {"counts": counts, "review_due": due is not None and due <= time.time() + 60, "rows": rows, "total": int(page.headers["X-Total-Count"])}

    @app.get("/api/queue/counts")
    def queue_counts():
        """How many claims each queue filter holds."""
        return C().repo.view_counts()

    @app.get("/api/claims/{claim_id}/agents")
    def claim_agents(claim_id: str):
        """The claim's journey as messages between the pipeline's agents, built from its stored record."""
        out = agents.build(C().repo, claim_id)
        if out is None:
            raise HTTPException(404, "unknown claim")
        return out

    @app.get("/api/claims/{claim_id}")
    def get_claim(claim_id: str, wait: bool = True):
        """On serverless hosts a waiting claim is run before the answer is sent, unless wait=false."""
        c = C()
        r = c.repo.get_claim(claim_id)
        if not r:
            raise HTTPException(404, "unknown claim")
        if wait and r["status"] in ("queued", "processing"):
            nudge(claim_id)
            r = c.repo.get_claim(claim_id) or r
        out = summary(r, c.repo.flags_for([claim_id]))
        out.update(result=jload(r["result"]), member=jload(r["member"]), timings=jload(r["timings"]),
                   audit=c.repo.audit_for(claim_id), rules_version=r["rules_version"])
        an = get_json_gz(c.blobs, r["analysis_key"]) if r["analysis_key"] else None
        if an:                                       # page text is large; the viewer fetches what it needs
            for p in an["pages"]:
                p.pop("text", None)
        out["analysis"] = an
        res = out["result"] or {}
        out["needs"] = needs.questions(res.get("missing_facts") or [], res.get("fraud_flags") or []) if r["decision"] == "query" else []
        out["outbox"] = [dict(o) for o in c.repo._q("SELECT * FROM outbox WHERE claim_id=?", (claim_id,))]
        out["prescriptions"] = [{k: v for k, v in x.items() if k not in ("patient_lc", "text")} for x in c.repo.kb_for_claim(claim_id)]
        raw = c.repo.intake_for_claim(claim_id)
        if raw:                                                   # what the claimant typed, kept apart from what the documents say
            out["declared"] = jload(raw)["declared"]
        return out

    @app.get("/api/claims/{claim_id}/pages/{idx}/image")
    def page_image(claim_id: str, idx: int):
        try:
            data = page_jpeg(C(), claim_id, idx)
        except KeyError:
            raise HTTPException(404, "page not found")
        except PageGone:
            raise HTTPException(410, "the original was purged under the retention policy")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/claims/{claim_id}/report")
    def claim_report(claim_id: str, format: str = "json", who: str = Depends(reader)):
        """Evidence pack: fields with confidence + source page, documents, calculation with clauses, signals, audit."""
        c = C()
        r = build_report(c, claim_id)
        if r is None:
            raise HTTPException(404, "unknown claim")
        c.repo.audit(claim_id, who, "officer.report_viewed", {"format": format})
        if format == "html":
            return Response(render_html(r), media_type="text/html; charset=utf-8", headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
        return r

    @app.get("/api/claims/{claim_id}/documents")
    def claim_documents(claim_id: str):
        c = C()
        row = c.repo.get_claim(claim_id)
        if not row:
            raise HTTPException(404, "unknown claim")
        out = []
        for i, ref in enumerate(jload(row["files"]) or []):
            key = ref[5:] if ref.startswith("blob:") else None
            out.append({"index": i, "name": Path(key or ref).name, "available": bool(key) and c.blobs.exists(key) and row["purged_at"] is None,
                        "url": f"/api/claims/{claim_id}/documents/{i}"})
        return out

    @app.get("/api/claims/{claim_id}/documents/{i}")
    def claim_document(claim_id: str, i: int, who: str = Depends(reader)):
        """The original receipt/document exactly as received (content-addressed, immutable). Every download is audited."""
        c = C()
        row = c.repo.get_claim(claim_id)
        refs = (jload(row["files"]) if row else None) or []
        if not row or not (0 <= i < len(refs)) or not refs[i].startswith("blob:"):
            raise HTTPException(404, "no such document")
        key = refs[i][5:]
        try:
            data = c.blobs.get_bytes(key)
        except BlobNotFound:
            raise HTTPException(410, "the original was purged under the retention policy")
        c.repo.audit(claim_id, who, "officer.document_downloaded", {"index": i, "key": key})
        ctype = mimetypes.guess_type(key)[0] or "application/octet-stream"
        return _file_response(data, ctype, {"Content-Disposition": f'inline; filename="{claim_id}-{i + 1}{Path(key).suffix}"', "X-Content-Type-Options": "nosniff"})

    @app.post("/api/claims/{claim_id}/hold")
    def legal_hold(claim_id: str, on: bool = True, who: str = Depends(officer)):
        """A legal hold exempts the claim's originals from the retention purge."""
        c = C()
        if not c.repo.get_claim(claim_id):
            raise HTTPException(404, "unknown claim")
        c.repo.update(claim_id, legal_hold=1 if on else 0)
        c.repo.audit(claim_id, who, "officer.hold" if on else "officer.hold_released", {})
        return {"claim_id": claim_id, "legal_hold": on}

    @app.post("/api/claims/{claim_id}/decision")
    def decide_claim(claim_id: str, body: DecisionIn, who: str = Depends(officer)):
        c = C()
        r = c.repo.get_claim(claim_id)
        if not r or r["status"] != "ready":
            raise HTTPException(409, "claim is not ready for a decision")
        rec, rec_pay = r["decision"], int(r["payable"])
        prior = r["final_decision"]
        if body.action == "approve":
            if rec == "query" and len(body.reason.strip()) < 10:      # confirming a query sends the claim back with questions: say what is open
                raise HTTPException(400, "confirming a query needs a written note of what is still open (at least 10 characters)")
            if (jload(r["result"]).get("clause_review") or {}).get("status") == "pending" and len(body.reason.strip()) < 10:
                raise HTTPException(400, "the AI model has not reviewed the policy clauses yet: wait for it, or write a note saying you checked them (at least 10 characters)")
            decision, pay, reason = rec, rec_pay, body.reason.strip()
        else:
            if body.decision not in DECISIONS or body.payable_amount is None:
                raise HTTPException(400, "override needs decision and payable_amount")
            if len(body.reason.strip()) < 10:
                raise HTTPException(400, "override needs a written reason (at least 10 characters)")
            billed = (jload(r["result"])["fields"]["total_billed"]) or 0
            if billed and body.payable_amount > billed * 1.0 + 0.5 and body.decision != "query":     # a total nobody could read is no limit: the officer read the bill
                raise HTTPException(400, "payable amount cannot exceed the billed total")
            if body.decision == "reject" and body.payable_amount != 0:
                raise HTTPException(400, "a rejected claim pays nothing")
            decision, pay, reason = body.decision, body.payable_amount, body.reason.strip()
        trail = c.repo.audit_for(claim_id)
        overridden = (decision, pay) != (rec, rec_pay)
        last = next((a for a in reversed(trail) if a["action"] in ("officer.approved", "officer.overridden")), None)
        if last and (prior, r["final_payable"], r["officer"]) == (decision, pay, who) and last["detail"].get("reason") == reason:       # pressed twice
            return {"claim_id": claim_id, "final_decision": decision, "final_payable": pay, "overridden": overridden, "repeated": True}
        revision = len([a for a in trail if a["action"].startswith("officer.")])
        c.repo.update(claim_id, final_decision=decision, final_payable=pay, officer=who, decided_at=time.time())
        c.repo.audit(claim_id, who, "officer.overridden" if overridden else "officer.approved",
                     {"recommended": {"decision": rec, "payable": rec_pay}, "final": {"decision": decision, "payable": pay},
                      "reason": reason, "previous_final": prior, "previous_officer": r["officer"], "revision": revision})
        out = {"claim_id": claim_id, "final_decision": decision, "final_payable": pay, "overridden": overridden}
        if c.core is not None and st.soap_push_decisions:
            out["core"] = _push(c, claim_id, decision, pay, reason or r["decision"], revision)
        return out

    def _push(c: Context, claim_id: str, decision: str, pay: int, remarks: str, revision: int) -> dict:
        try:
            res = push_decision(c.repo, c.core, claim_id, decision, pay, remarks, revision)
            c.repo.update(claim_id, push_state=res["state"])
            return res
        except CoreError as e:
            c.repo.update(claim_id, push_state="failed")
            return {"state": "failed", "error": str(e), "retryable": e.retryable}

    @app.post("/api/claims/{claim_id}/push")
    def push_claim(claim_id: str, who: str = Depends(officer)):
        c = C()
        r = c.repo.get_claim(claim_id)
        if c.core is None:
            raise HTTPException(409, "SOAP core is not configured")
        if not r or not r["final_decision"]:
            raise HTTPException(409, "an officer decision is required before pushing to the core")
        revision = len([a for a in c.repo.audit_for(claim_id) if a["action"].startswith("officer.")]) - 1
        return _push(c, claim_id, r["final_decision"], int(r["final_payable"]), "Officer decision", max(revision, 0))

    @app.post("/api/claims/{claim_id}/reconcile")
    def reconcile_claim(claim_id: str, who: str = Depends(officer)):
        """Read the claim back from the core and compare it with the decision recorded here."""
        c = C()
        r = c.repo.get_claim(claim_id)
        if c.core is None:
            raise HTTPException(409, "SOAP core is not configured")
        if not r or not r["final_decision"]:
            raise HTTPException(409, "no decision to check yet")
        try:
            core = c.core.get_claim_status(claim_id)
        except CoreError as e:
            raise HTTPException(502, f"the core did not answer: {e}")
        sent = c.repo._q("SELECT reference FROM outbox WHERE claim_id=? AND state='confirmed' ORDER BY updated DESC LIMIT 1", (claim_id,))
        diff = core_differences(core, r["final_decision"], int(r["final_payable"] or 0), sent[0]["reference"] if sent else None)
        c.repo.audit(claim_id, who, "core.checked", {"matched": not diff, "core": core, "differences": diff})
        return {"matched": not diff, "differences": diff, "core": core}

    @app.post("/api/core/reconcile")
    def core_reconcile(who: str = Depends(officer)):
        c = C()
        if c.core is None:
            raise HTTPException(409, "SOAP core is not configured")
        return reconcile_pending(c.repo, c.core)

    # ------------------------------------------------------------------------ copilot chat
    @app.post("/api/claims/{claim_id}/chat", response_model=CopilotReply, response_model_exclude_unset=True)
    def chat(claim_id: str, body: ChatIn, who: str = Depends(officer)):
        c = C()
        if c.copilot_graph is None:
            from .graph import build_copilot_graph
            c.copilot_graph = build_copilot_graph(c)
        try:
            out = c.copilot_graph.invoke({"claim_id": claim_id, "question": body.question})
        except KeyError as e:
            raise HTTPException(409, str(e))
        c.repo.audit(claim_id, who, "officer.asked", {"question": body.question[:300], "intent": out["intent"], "route": out["route_mode"]})
        return {"answer": out["answer"], "intent": out["intent"], "router": out["route_mode"], "citations": out.get("citations", []),
                "cost_inr": round(out.get("cost_inr", 0.0), 5), "detail": out.get("detail", {})}

    # -------------------------------------------------------------------------- metrics (SQL aggregates over a window)
    def _since(days: int) -> float:
        return time.time() - max(1, min(days, 400)) * 86400

    @app.get("/api/metrics")
    def metrics(days: int = 30):
        m = C().repo.metrics(_since(days))
        proc, t_dec = m["times"], m["decision_times"]

        def p(xs, q):
            xs = sorted(xs)
            return round(xs[min(len(xs) - 1, int(q / 100 * (len(xs) - 1) + 0.5))], 2) if xs else None
        return {"window_days": days, "claims": m["claims"], "by_status": m["by_status"], "by_decision": m["by_decision"],
                "by_lane": m["by_lane"], "queue_depth": m["queue_depth"],
                "machine_turnaround_s": {"mean": round(statistics.mean(proc), 2) if proc else None, "p50": p(proc, 50), "p95": p(proc, 95)},
                "officer_decision_s": {"mean": round(statistics.mean(t_dec), 2) if t_dec else None, "p50": p(t_dec, 50), "p95": p(t_dec, 95)},
                "officer_decided": m["decided"], "auto_decided": m["auto_decided"], "overrides": m["overrides"],
                "override_rate": round(m["overrides"] / m["decided"], 3) if m["decided"] else None,
                "baseline_turnaround_days": 4}

    @app.get("/api/analytics")
    def analytics(days: int = 30):
        """Live statistics over a time window, aggregated in the database (no JSON parsing, no full scans)."""
        a = C().repo.analytics(_since(days))
        t, n = a["totals"], int(a["totals"]["n"])
        steps: dict[str, list[float]] = {}
        for tim in a["timings_sample"]:
            for k, v in tim.items():
                if k.endswith("_s") and isinstance(v, (int, float)):
                    steps.setdefault(k[:-2], []).append(v)
        billed, payable = float(t["billed"]), float(t["payable"])
        return {"window_days": days, "claims": n, "billed": round(billed), "payable": round(payable), "deducted": round(billed - payable),
                "payable_ratio": round(payable / billed, 4) if billed else None,
                "decisions": a["decisions"], "lanes": a["lanes"], "flags": a["flags"], "deductions_by_clause": a["clauses"],
                "time_hist": a["time_hist"],
                "step_latency_s": {k: {"mean": round(statistics.mean(v), 3), "max": round(max(v), 3)} for k, v in sorted(steps.items())},
                "cost_inr": {"total": round(float(t["cost"]), 3), "per_claim": round(float(t["cost"]) / n, 4) if n else 0},
                "daily": a["daily"]}

    live_cache: dict = {}

    @app.get("/api/live")
    def live():
        """Control-tower snapshot (cached 1 s so many open dashboards cost one query set)."""
        c = C()
        now = time.time()
        if live_cache.get("t", 0) > now - 1:
            return live_cache["v"]
        v = c.repo.live(now)
        if now - live_cache.get("sys_t", 0) > 20:                       # slower-moving facts, refreshed every 20 s
            ok, bad = c.repo.verify_audit(full=False)
            live_cache["sys"] = {"audit_intact": ok, "audit_first_broken": bad, "audit_head": c.repo.relay_stats("audit")["head"],
                                 "queue_depth": c.repo.queue_depth()}
            live_cache["sys_t"] = now
        sink = st.event_sink
        v["system"] = {**live_cache["sys"], "database": "postgresql" if c.repo.pg else "sqlite", "blobs": st.blob_backend,
                       "llm": c.llm.name, "rules_version": c.cfg.get("version") if isinstance(c.cfg, dict) else None,
                       "rules_selection": st.rules_selection, "rule_files": len(c.all_cfgs),
                       "event_sink": sink, "relay": c.repo.relay_stats(sink) if sink != "none" else None,
                       "embedded_worker": bool(st.run_worker), "core": ("configured" if st.soap_url else "not configured"), "core_fallback": st.core_fallback}
        reports = ROOT / "evals" / "reports"
        v["evals"] = {}
        for nm, fn in (("gold", "latest.json"), ("stress", "stress.json")):
            f = reports / fn
            if f.exists():
                try:
                    d = json.loads(f.read_text())
                    v["evals"][nm] = d.get("summary") or {k: d.get(k) for k in ("claims", "passed", "groups", "fraudByFlag", "rulesVersion")}
                except Exception:
                    pass
        live_cache.update(t=now, v=v)
        return v

    @app.get("/api/evals")
    def evals():
        out = {}
        for key, name in (("gold", "latest.json"), ("stress", "stress.json"), ("reject", "reject.json"), ("change_request", "change_request.json")):
            f = ROOT / "evals" / "reports" / name
            out[key] = json.loads(f.read_text()) if f.exists() else None
        return out

    @app.post("/api/claims/{claim_id}/retry")
    def retry_claim(claim_id: str, who: str = Depends(officer)):
        return _run_again(claim_id, who)

    @app.post("/api/claims/{claim_id}/network")
    def set_network(claim_id: str, body: NetworkIn, who: str = Depends(officer)):
        """An officer says whether the hospital is in the network (clause 1.2). The claim is calculated again; its pages are not read again."""
        return _run_again(claim_id, who, body.network)

    def _run_again(claim_id: str, who: str, network: bool | None = None):
        c = C()
        r = c.repo.get_claim(claim_id)
        if not r:
            raise HTTPException(404, "unknown claim")
        if r["status"] not in ("failed", "ready"):
            raise HTTPException(409, "claim is still being processed")
        if r["final_decision"] and r["officer"] != AUTO_OFFICER:
            raise HTTPException(409, "an officer has already decided this claim")
        c.repo.enqueue(claim_id, r["policy_number"], json.loads(r["files"]), "retry", network if network is not None else None if r["network"] is None else bool(r["network"]))
        if network is None:
            c.repo.audit(claim_id, who, "officer.retried", {"previous_status": r["status"]})
        else:
            c.repo.audit(claim_id, who, "officer.network_set", {"network": network, "before": None if r["network"] is None else bool(r["network"]),
                                                                "previous": {"decision": r["decision"], "payable": r["payable"]}})
        return {"claim_id": claim_id, "status": "queued"}

    @app.get("/api/audit/verify")
    def audit_verify(full: bool = False):
        """Incremental by default (from the last checkpoint, constant memory); `?full=true` re-walks the whole chain."""
        ok, bad = C().repo.verify_audit(full=full)
        return {"intact": ok, "first_broken_seq": bad, "scope": "full" if full else "since last checkpoint"}

    # ------------------------------------------------------------------------- officer assistant (skills + scoped memory)
    def _assistant() -> Assistant:
        if "assistant" not in holder:
            holder["assistant"] = Assistant(C(), st.skills_dir)
        return holder["assistant"]

    @app.post("/api/assistant", response_model=AssistantReply)
    def assistant_ask(body: AskIn, who: str = Depends(reader)):
        try:
            return _assistant().ask(body.session_id, who, body.text)
        except PermissionError as e:
            raise HTTPException(403, str(e))

    @app.get("/api/assistant/{sid}/history")
    def assistant_history(sid: str, who: str = Depends(reader)):
        """An old chat, for the officer it belongs to, until CHAT_HISTORY_DAYS after its last message."""
        try:
            out = _assistant().history(sid, who)
        except PermissionError as e:
            raise HTTPException(403, str(e))
        if out is None:
            raise HTTPException(404, "this chat has expired or was deleted")
        return out

    @app.delete("/api/assistant/{sid}")
    def assistant_reset(sid: str, forget: bool = False, who: str = Depends(reader)):
        """Clear the conversation's memory; with forget=true delete the chat."""
        try:
            (_assistant().delete if forget else _assistant().reset)(sid, who)
        except PermissionError as e:
            raise HTTPException(403, str(e))
        return {"ok": True}

    @app.get("/api/assistant/skills")
    def assistant_skills():
        from . import skills as _sk
        _assistant()
        return [{"name": k.name, "description": k.description, "scope": k.scope} for k in sorted(_sk.REGISTRY.values(), key=lambda x: x.name)]

    # ------------------------------------------------------------------------- support tickets (raised in the claimant chatbot)
    @app.get("/api/tickets", response_model=TicketList)
    def tickets(status: str | None = None, limit: int = 100, who: str = Depends(reader)):
        if status not in (None, "open", "closed"):
            raise HTTPException(422, "status is open or closed")
        repo = C().repo
        return {"open": repo.tickets_open(), "rows": repo.tickets(status, max(1, min(limit, 500)))}

    @app.post("/api/tickets/{ticket_id}/close", response_model=TicketOut)
    def ticket_close(ticket_id: str, body: TicketClose, who: str = Depends(officer)):
        """Answer a ticket and close it. The claimant sees the answer when they check the claim's status."""
        t = C().repo.ticket_close(ticket_id, who, body.answer)
        if t is None:
            raise HTTPException(404, "no open ticket with this number")
        C().repo.audit(t["claim_id"], who, "ticket.closed", {"ticket": ticket_id})
        return t

    # ------------------------------------------------------------------------- claimant intake chatbot
    buckets: dict[str, list[float]] = {}

    def _limit(request: Request, per_min: int = 60) -> None:
        ip = f"{request.client.host if request.client else '?'}|{per_min}"      # messages do not use up the allowance for new chats
        now = time.time()
        q = [t for t in buckets.get(ip, []) if now - t < 60]
        if len(q) >= per_min:
            raise HTTPException(429, "too many requests; slow down")
        q.append(now)
        buckets[ip] = q
        if len(buckets) > 5000:
            buckets.clear()

    def _engine() -> IntakeEngine:
        c = C()
        if "intake" not in holder:
            holder["intake"] = IntakeEngine(c)
        return holder["intake"]

    def _expire_chats() -> None:
        """At most once an hour per process: hosts without a scheduler still delete old chats."""
        if time.time() - holder.get("chats_purged", 0) > 3600:
            holder["chats_purged"] = time.time()
            try:
                C().repo.chats_purge(st.chat_history_days)
            except Exception:
                pass

    @app.delete("/api/intake/{sid}")
    def intake_delete(sid: str, request: Request):
        """Delete a chat. One that was submitted stays with its claim as part of the record."""
        _limit(request)
        s = _engine().load(sid)
        kept = s is not None and C().repo.get_claim(s.claim_id) is not None
        if s is not None and not kept:
            C().repo.chat_delete(sid)
        return {"deleted": s is not None and not kept, "kept_with_claim": s.claim_id if kept else None}

    @app.post("/api/intake/start", response_model=IntakeReply)
    def intake_start(request: Request):
        _limit(request, 20)
        _expire_chats()
        return _engine().start()

    @app.post("/api/intake/{sid}/message", response_model=IntakeReply)
    def intake_message(sid: str, request: Request, text: str = Form(""), files: list[UploadFile] = File(default=[]), big: str = Form("")):
        _limit(request)
        if len(text) > 4000:
            raise HTTPException(413, "message too long")
        tmp = Path(tempfile.mkdtemp(prefix="up-", dir=_scratch()))
        try:
            saved: list[tuple[str, Path]] = []
            for i, f in enumerate(files[:10]):
                p = tmp / f"{i:02d}.bin"
                size = 0
                with open(p, "wb") as out:
                    while chunk := f.file.read(1 << 20):
                        size += len(chunk)
                        if size > MAX_FILE_BYTES:
                            break
                        out.write(chunk)
                if size > MAX_FILE_BYTES:
                    p.unlink(missing_ok=True)
                    p.write_bytes(b"")                                    # engine reports it as empty/oversized uniformly
                    saved.append((f.filename or "file", p))
                    continue
                suffix = Path(f.filename or "").suffix.lower()
                q = tmp / f"{i:02d}{suffix if suffix.isalnum() or suffix.startswith('.') and suffix[1:].isalnum() else ''}"
                p.rename(q)
                saved.append((f.filename or "file", q))
            for name, p in _join_pieces(big, tmp)[:10]:
                suffix = Path(name).suffix.lower()
                saved.append((name, p.rename(p.with_name(p.name + (suffix if re.fullmatch(r"\.[a-z0-9]{1,5}", suffix) else "")))))
            try:
                reply = _engine().message(sid, text, saved)
                if reply.stage == "submitted":
                    kick()
                return reply
            except KeyError:
                raise HTTPException(404, "unknown conversation; start a new one")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    @app.get("/api/intake/{sid}", response_model=IntakeReply)
    def intake_status(sid: str, request: Request):
        _limit(request, 120)
        try:
            return _engine().status(sid)
        except KeyError:
            raise HTTPException(404, "unknown conversation")

    def _own_doc(sid: str, i: int):
        st_ = _engine().load(sid)
        if st_ is None or not (0 <= i < len(st_.docs)):
            raise HTTPException(404, "no such document")
        return st_, st_.docs[i]

    @app.get("/api/intake/{sid}/docs/{i}")
    def intake_doc(sid: str, i: int, request: Request, download: int = 0):
        """The claimant's own upload, as sent (Word/Excel files are the converted PDF). Only the holder of the session id can fetch it."""
        _limit(request, 120)
        st_, d = _own_doc(sid, i)
        try:
            data = C().blobs.get_bytes(d.ref[5:] if d.ref.startswith("blob:") else d.ref)
        except BlobNotFound:
            raise HTTPException(410, "this file is no longer stored")
        ctype = "application/pdf" if data[:4] == b"%PDF" else (mimetypes.guess_type(d.name)[0] or "image/jpeg")
        base = re.sub(r"[^\w .()-]", "_", d.name)
        if d.kind == "converted" and not base.lower().endswith(".pdf"):
            base = base.rsplit(".", 1)[0] + ".pdf"
        disp = "attachment" if download else "inline"
        return _file_response(data, ctype, {"Content-Disposition": f'{disp}; filename="{base}"', "X-Content-Type-Options": "nosniff",
                                                         "Cache-Control": "private, max-age=300"})   # no CSP sandbox: Chrome refuses to show PDFs under it

    @app.get("/api/intake/{sid}/docs/{i}/thumb")
    def intake_doc_thumb(sid: str, i: int, request: Request):
        """First-page JPEG thumbnail (about 360 px wide) so the claimant can see what was received."""
        _limit(request, 240)
        st_, d = _own_doc(sid, i)
        key = d.ref[5:] if d.ref.startswith("blob:") else d.ref
        tkey = f"thumbs/{key.split('/')[-1]}.jpg"
        c = C()
        try:
            return Response(c.blobs.get_bytes(tkey), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
        except BlobNotFound:
            pass
        tmp = Path(tempfile.mkdtemp(prefix="thumb-", dir=_scratch()))
        try:
            src = materialize(c.blobs, d.ref, tmp)
            from .ocr import render_pages
            from PIL import Image
            img = render_pages(src, tmp / "p", 90)[:1]
            if not img:
                raise HTTPException(404, "no preview")
            import io as _io
            with Image.open(img[0]) as im:
                im = im.convert("RGB")
                im = im.resize((360, max(1, int(im.height * 360 / im.width))))
                out = _io.BytesIO()
                im.save(out, "JPEG", quality=70)
            data = out.getvalue()
            c.blobs.put_bytes(tkey, data, "image/jpeg")
            return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})
        except BlobNotFound:
            raise HTTPException(410, "this file is no longer stored")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    @app.get("/api/intake/{sid}/history")
    def intake_history(sid: str):
        st = _engine().load(sid)
        if st is None:
            raise HTTPException(404, "unknown conversation")
        return [m.model_dump() for m in st.messages]

    # ------------------------------------------------------------------------- workbench UI
    static = ROOT / "static"
    if static.exists():
        # Pages link their scripts and styles as /static/x.js?v=<hash of all static files>, so browsers can keep them for good.
        stamp = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(static.iterdir()) if p.is_file())).hexdigest()[:12]

        class Stamped(StaticFiles):
            async def get_response(self, path, scope):
                r = await super().get_response(path, scope)
                if r.status_code == 200 and scope.get("query_string") == f"v={stamp}".encode():
                    r.headers["Cache-Control"] = "public, max-age=31536000, s-maxage=31536000, immutable"
                return r

        def page(name: str) -> Response:
            html = re.sub(r'"(/static/[\w.-]+\.(?:js|css|svg|png))"', rf'"\1?v={stamp}"', (static / name).read_text(encoding="utf-8"))
            return Response(html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})

        app.mount("/static", Stamped(directory=static), name="static")

        # Asked for by name, whatever the page links to: Safari does this, and FastAPI's own /docs page links elsewhere.
        def picture(name: str, kind: str) -> Response:
            return Response((static / name).read_bytes(), media_type=kind, headers={"Cache-Control": "public, max-age=86400"})

        @app.get("/favicon.ico", include_in_schema=False)
        def favicon():
            return picture("favicon.ico", "image/x-icon")

        @app.get("/apple-touch-icon.png", include_in_schema=False)
        @app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
        def touch_icon():
            return picture("apple-touch-icon.png", "image/png")

        @app.get("/")
        def index():
            return page("index.html")

        @app.get("/chat")
        def chat_page():
            return page("chat.html")

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception):
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)

    return app


_instance: FastAPI | None = None


def get_app() -> FastAPI:                  # uvicorn app.main:get_app --factory
    return create_app()


async def app(scope, receive, send):       # uvicorn app.main:app also works (built on first call)
    global _instance
    if _instance is None:
        _instance = create_app()
    await _instance(scope, receive, send)
