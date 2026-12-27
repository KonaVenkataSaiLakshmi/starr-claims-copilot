"""Claimant intake chatbot: text, photos, PDFs and Word/ODT/RTF/TXT documents -> one validated claim.

Design rule: no free-form generation. The bot is a small state machine; every sentence it says is a template filled
from validated data (app/schemas.py). Typed values are `Declared` (self-reported; shown to the officer beside what
the documents say, never used to compute money). Document facts come only from the OCR/extraction pipeline.

About a filed claim the claimant is told its status and nothing else (`ClaimStatusOut`): no amount, reason, date, signal
or recommendation. Anything more goes to a person: the claimant raises a support ticket, which carries the claim id and
what they expect, and the support team answers it in the workbench.
"""
from __future__ import annotations

import re
import secrets
import shutil
import subprocess
import tempfile
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pydantic import ValidationError

from .ocr import ocr_image, render_pages
from .schemas import (POLICY_RE, Checklist, Chip, ClaimStatusOut, Declared, DeclaredItem, IntakeReply, IntakeState, Message, Progress,
                      Stage, Status, StoredDoc, TicketIn, TicketRef)
from .injection import clean, scan
from .rules import AUTO_OFFICER
from .storage import ingest_original

MAX_DOCS = 40
MAX_PAGES_PER_DOC = 60
MAX_BYTES = 25 * 1024 * 1024
MAX_MESSAGES = 300
PREVIEW_PAGES = 3                                        # pages classified at upload time; the full set is read after submit
OFFICE = {".docx", ".doc", ".odt", ".rtf", ".txt", ".xlsx", ".xls", ".ods"}
IMAGES = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp"}

_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), "ymd"),
    (re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\b"), "dmy"),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MON},?\s+(\d{{4}})\b", re.I), "d_mon_y"),
    (re.compile(rf"\b{_MON}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.I), "mon_d_y"),
]
_STOP = r"(?:\s+(?:admitted|admission|discharged|discharge|diagnos\w*|policy|on|from|with|for|total|amount|bill)\b|[,;.\n]|$)"


# ============================================================================== free-text understanding
def _find_dates(text: str) -> list[tuple[int, int, date]]:
    out: list[tuple[int, int, date]] = []
    for pat, kind in _DATE_PATTERNS:
        for m in pat.finditer(text):
            try:
                if kind == "ymd":
                    d = date(int(m[1]), int(m[2]), int(m[3]))
                elif kind == "dmy":
                    y = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
                    d = date(y, int(m[2]), int(m[1]))                      # Indian order: day first
                elif kind == "d_mon_y":
                    d = date(int(m[3]), _MONTHS[m[2][:3].lower()], int(m[1]))
                else:
                    d = date(int(m[3]), _MONTHS[m[1][:3].lower()], int(m[2]))
            except (ValueError, KeyError):
                continue
            if not any(s < m.end() and m.start() < e for s, e, _ in out):     # keep the first pattern that claimed the span
                out.append((m.start(), m.end(), d))
    out.sort()
    return out


def _money(s: str) -> Decimal | None:
    try:
        return Decimal(s.replace(",", "").strip())
    except InvalidOperation:
        return None


class Parsed:
    def __init__(self) -> None:
        self.policy: str | None = None
        self.claim: str | None = None
        self.name: str | None = None
        self.admission: date | None = None
        self.discharge: date | None = None
        self.unlabelled: list[date] = []
        self.diagnosis: str | None = None
        self.claimed: Decimal | None = None
        self.items: list[tuple[str, Decimal]] = []
        self.intent: str | None = None
        self.leftover: str = ""
        self.asks_name: bool = False


_NOT_NAMES = {"yes", "no", "ok", "okay", "thanks", "thank", "thankyou", "you", "please", "sure", "fine", "hmm", "none", "nothing", "na", "n/a", "later",
              "bill", "discharge", "summary", "report", "reports", "receipt", "receipts", "documents", "document", "files", "file", "claim", "policy",
              "amount", "total", "hospital", "dengue", "fever", "cancel", "stop", "wait", "what", "why", "how", "who", "where", "when", "can", "do",
              "is", "are", "my", "stable", "critical", "better", "recovering", "admitted", "discharged", "ill", "sick", "unwell", "home", "icu", "i", "me", "it", "this", "that", "not", "now", "nope", "yep", "yeah", "cool", "good", "great", "bye"}

_INTENTS = [
    ("reset", r"\b(start over|new claim|reset|cancel this)\b"),
    ("ticket", r"\b(support|help ?desk)\b.{0,20}\b(ticket|request|team)\b|\b(raise|open|create|log|submit)\b.{0,20}\b(ticket|complaint|grievance)\b"
               r"|\b(talk|speak) (to|with) (a |an |some)?(person|human|one|agent|officer|support)|^\s*(ticket|support)[\s.!?]*$"),
    ("submit", r"^\s*(yes|y|ok|okay|confirm|submit|send|file it|go ahead|done|that'?s all|submit claim)[\s.!]*$|\bsubmit (it|my claim|claim)\b"),
    ("status", r"\b(status|where is|update|progress|any news|what happened)\b"),
    ("docs", r"\b(what|which) (documents?|papers?|files?)|\bwhat (do|should) i (upload|send|attach)|\bdocuments? (needed|required)\b"),
    ("how_long", r"\b(how long|when will|turnaround|how soon)\b"),
    ("privacy", r"\b(privacy|safe|secure|where (is|are) my data|data (stay|reside|stored))\b"),
    ("cover", r"\b(is|are|do|does|will|what|which|am)\b.{0,80}\b(covered|covers?|coverage)\b"),
    ("why", r"\bwhy\b|\bexplain\b|\bdisagree\b|\bappeal\b|\bunfair\b"),
    ("help", r"^\s*(help|hi|hello|hey|namaste|namaskar|hlo|start)[\s.!?]*$|\bhelp\b"),
]


CLAIM_REF = re.compile(r"\b(?:CLM|WEB)(?:[-\s]?\d[\w-]*)", re.I)         # CLM031, CLM-20261223-2856C3, WEB-20261223-D5C068


def parse_message(text: str) -> Parsed:
    p = Parsed()
    t = text or ""
    low = t.lower()
    for name, rx in _INTENTS:
        if re.search(rx, low):
            p.intent = name
            break

    m = re.search(r"\b([A-Za-z]{3})[\s-]?(\d{7})\b", t)                    # STH2400074, "sth 2400074", "STH-2400074"
    if m and POLICY_RE.match((m[1] + m[2]).upper()):
        p.policy = (m[1] + m[2]).upper()

    m = CLAIM_REF.search(t)
    if m:
        p.claim = re.sub(r"\s", "", m[0]).upper()
        t = CLAIM_REF.sub(" ", t)                                          # "CLM031" is a claim, not a line item of ₹31
        low = t.lower()

    for rx in (r"(?:patient(?:'s)?\s+name|patient|name)\s*(?:is|:|=|-)\s*([A-Za-z][A-Za-z .'-]{1,60}?)" + _STOP,
               r"patient(?:'s)?\s+name\s+([A-Za-z][A-Za-z .'-]{1,60}?)" + _STOP,
               r"(?i:patient)(?:'s)?\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3})\b",
               r"(?:admitted|admission)\s+(?:of|for)\s+(?:my\s+\w+\s+)?([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3})"):
        m = re.search(rx, t, re.I if rx.startswith(("(?:patient", "patient")) else 0)
        if m:
            name = re.sub(r"\s+", " ", m[1]).strip(" .'-")
            if 2 <= len(name) <= 60 and not re.search(r"\b(is|was|the|my|policy|claim)\b", name, re.I) \
                    and not set(name.lower().split()) & _NOT_NAMES:
                p.name = name.title()
                break

    if not p.name:
        m = re.search(r"\b(?:my name is|patient is|the patient is|this claim is for|claim is for|i am|i'm)\s+([A-Za-z][A-Za-z .'-]{1,50}?)" + _STOP, t, re.I)
        if m and not re.search(r"(?i)\b(sick|ill|here|filing|trying|writing|not|unwell|calling|looking|a|an|the)\b", m[1]) \
                and not set(m[1].lower().split()) & _NOT_NAMES:
            p.name = re.sub(r"\s+", " ", m[1]).strip(" .'-").title()
    if re.fullmatch(r"(?i)\s*(the\s+)?(patient'?s?\s+)?name\??\s*", t):
        p.asks_name = True
    elif not p.name and not p.intent:
        rest = re.sub(r"\b[A-Za-z]{3}[\s-]?\d{7}\b", " ", t).strip(" ,;:-.\n\t")
        rest = re.sub(r"(?i)^(policy( number| no\.?)?|patient|name)\s*[:=-]?\s*", "", rest).strip(" ,;:-.")
        if re.fullmatch(r"[A-Za-z][A-Za-z.'-]*(?:\s+[A-Za-z][A-Za-z.'-]*){0,3}", rest) and 2 <= len(rest) <= 50 \
                and not set(rest.lower().split()) & _NOT_NAMES:
            p.name = rest.title()                                             # a bare name, alone or beside a policy number

    m = re.search(r"(?:diagnos(?:is|ed)(?:\s+(?:with|as))?|suffering from)\s*(?:is|:|=|-)?\s*([A-Za-z][A-Za-z ()/-]{2,80}?)" + _STOP, t, re.I)
    if m:
        p.diagnosis = re.sub(r"\s+", " ", m[1]).strip(" -")

    dates = _find_dates(t)
    prev_end = 0
    for (st_, en_, d) in dates:
        seg = low[max(prev_end, st_ - 40):st_]                    # only the words between the previous date and this one
        prev_end = en_
        adm = re.search(r"admi(?:t|tted|ssion)|hospitali[sz]ed|checked in|\bfrom\b", seg)
        dis = re.search(r"discharg\w*|\bleft\b|released|went home|came home|\buntil\b|\btill\b|\bto\b", seg)
        if dis and (not adm or dis.start() > adm.start()) and (p.admission or re.search(r"discharg", seg)):
            p.discharge = p.discharge or d
        elif adm:
            p.admission = p.admission or d
        else:
            p.unlabelled.append(d)

    t_items = re.sub(r"(?i)\b(?:policy(?:\s+(?:number|no\.?))?\s*[:=-]?\s*)?[A-Za-z]{3}[\s-]?\d{7}\b", " ", t)   # never read a policy number as an amount
    lines = [ln.strip() for ln in re.split(r"[\n;]+|,\s+(?=[A-Za-z])", t_items) if ln.strip()]
    item_rx = re.compile(r"^[-•*\d.)\s]*([A-Za-z][A-Za-z0-9 /&().'-]{1,60}?)\s*[:=\-–]?\s*(?:rs\.?|₹|inr)?\s*(\d[\d,]*(?:\.\d{1,2})?)\s*(?:/-|only)?\s*$", re.I)
    total_rx = re.compile(r"\b(?:total|claim(?:ing|ed)?(?:\s+amount)?|bill(?:\s+amount)?|amount)\b\D{0,20}?(?:rs\.?|₹|inr)?\s*(\d[\d,]*(?:\.\d{1,2})?)", re.I)
    rest: list[str] = []
    total_line = re.compile(r"(?i)^\W*(grand\s+)?total\b|\bclaim(?:ed|ing)?\s+amount\b|\btotal\s+(?:claim|bill)|\bbill\s+amount\b|\bamount\s+claimed\b")
    for ln in lines:
        mt = total_rx.search(ln)
        if mt and total_line.search(ln):
            v = _money(mt[1])
            if v is not None and p.claimed is None:
                p.claimed = v
            continue
        mi = item_rx.match(ln)
        if mi and not re.search(r"(?i)\b(policy|phone|mobile|pin|age|year|yrs?)\b", mi[1]) and not _find_dates(ln):
            v = _money(mi[2])
            if v is not None:
                p.items.append((mi[1], v))
                continue
        rest.append(ln)
    p.leftover = " ".join(rest)[:300]
    return p


# ============================================================================== documents
def _soffice_to_pdf(src: Path, outdir: Path) -> Path:
    """Convert a Word/ODT/RTF/TXT/sheet to PDF with a throw-away LibreOffice profile (no macros run in headless convert)."""
    if not shutil.which("soffice"):
        from .office import to_pdf
        return to_pdf(src, outdir / (src.stem + ".pdf"))
    prof = Path(tempfile.mkdtemp(prefix="lo-", dir=outdir))
    try:
        subprocess.run(["soffice", f"-env:UserInstallation=file://{prof}", "--headless", "--norestore", "--convert-to", "pdf",
                        "--outdir", str(outdir), str(src)], check=True, capture_output=True, timeout=90)
    finally:
        shutil.rmtree(prof, ignore_errors=True)
    out = outdir / (src.stem + ".pdf")
    if not out.exists():
        raise RuntimeError("conversion produced no file")
    return out


def _pdf_pages(path: Path) -> int:
    if not shutil.which("pdfinfo"):                                   # no poppler (e.g. Vercel): pypdfium2 reads the page count
        import pypdfium2 as pdfium
        try:
            doc = pdfium.PdfDocument(str(path))
        except Exception:
            raise ValueError("unreadable or password-protected PDF") from None
        try:
            return len(doc)
        finally:
            doc.close()
    r = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise ValueError("unreadable or password-protected PDF")
    m = re.search(r"^Pages:\s+(\d+)", r.stdout, re.M)
    if not m:
        raise ValueError("unreadable PDF")
    return int(m[1])


def _sniff(path: Path) -> str:
    head = path.read_bytes()[:12]
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"\xff\xd8"):
        return ".jpg"
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return ".tif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:2] == b"BM":
        return ".bmp"
    if head.startswith(b"PK"):
        return ".zipish"                                   # docx / xlsx / odt are zip containers
    if head.startswith(b"{\\rtf"):
        return ".rtf"
    if head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return ".doc"
    return ""


# ============================================================================== the engine
GREETING = ("Hello! I'll help you file a health insurance claim. Send me your policy number and your documents "
            "(hospital bill, discharge summary, prescriptions, lab reports). You can upload photos, PDFs or Word files, "
            "and type details too. I only record what I can read from your documents or what you tell me.")

TYPE_LABEL = {"bill": "hospital bill", "discharge": "discharge summary", "prescription": "prescription",
              "id": "member ID card", "other": "an unrecognised document"}


ONLY_STATUS = ("I can share the status of a claim here, not the reasons or amounts. To ask for more, raise a support ticket: "
               "a person will answer it.")
TICKET_NEEDS_CLAIM = "To raise a support ticket I need the claim it is about. Please send its policy number with the patient's name or the claim id."
EXPECTATIONS = ["Please explain the decision on my claim", "Please have a person review my claim again", "Please tell me when my claim will be decided"]
_WORD = {"approve": "approved", "partial": "approved_in_part", "reject": "not_payable", "query": "returned_with_questions"}


def claim_state(row: dict) -> ClaimStatusOut:
    if row["final_decision"]:
        state = _WORD[row["final_decision"]]
    else:                                                                    # a claim that failed is with a person too
        state = {"queued": "received", "processing": "reading"}.get(row["status"], "in_review")
    return ClaimStatusOut(claim_id=row["claim_id"], state=state, automatic=bool(row["final_decision"]) and row["officer"] == AUTO_OFFICER)


class Said(list):
    """The sentences of one reply, with the claim statuses and the ticket they speak of."""
    def __init__(self, lines=(), claims=(), ticket: TicketRef | None = None):
        super().__init__(lines)
        self.claims, self.ticket = list(claims), ticket

    def __iadd__(self, more):
        if isinstance(more, Said):
            self.claims, self.ticket = self.claims + more.claims, more.ticket or self.ticket
        return super().__iadd__(more)


class IntakeEngine:
    def __init__(self, ctx):
        self.ctx = ctx
        self.repo = ctx.repo
        self.s = ctx.settings

    # ----------------------------------------------------------------- state
    def _save(self, st: IntakeState) -> None:
        st.updated = time.time()
        self.repo.intake_put(st.session_id, st.claim_id, st.model_dump_json())

    def load(self, session_id: str) -> IntakeState | None:
        raw = self.repo.intake_get(session_id, self.ctx.settings.chat_history_days)
        return IntakeState.model_validate_json(raw) if raw else None

    def start(self) -> IntakeReply:
        now = time.time()
        st = IntakeState(session_id=secrets.token_urlsafe(16), claim_id=f"WEB-{time.strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}",
                         created=now, updated=now)
        self._say(st, [GREETING, "To start, what is your policy number? (for example STH2400074)"], [])
        self._save(st)
        return self._reply(st, [GREETING, "To start, what is your policy number? (for example STH2400074)"])

    @staticmethod
    def _say(st: IntakeState, texts: list[str], _unused) -> None:
        now = time.time()
        for t in texts:
            st.messages.append(Message(role="bot", text=t[:4000], ts=now))

    # ----------------------------------------------------------------- reply assembly
    def _checklist(self, st: IntakeState) -> list[Checklist]:
        seen = self._types_seen(st)
        d = st.declared
        rows = [Checklist(item="Policy number", state="done" if d.policy_number else "needed", detail=d.policy_number or "")]
        for key, label, need in (("bill", "Final hospital bill", "needed"), ("discharge", "Discharge summary", "needed"),
                                 ("prescription", "Prescriptions / lab reports", "optional"), ("id", "Member ID card", "optional")):
            rows.append(Checklist(item=label, state="done" if key in seen else need, detail=f"{seen[key]} page(s)" if key in seen else ""))
        return rows

    def _types_seen(self, st: IntakeState) -> dict[str, int]:
        return self._types_from_notes(st)

    def _types_from_notes(self, st: IntakeState) -> dict[str, int]:
        out: dict[str, int] = {}
        for n in st.declared.notes:
            m = re.match(r"^\[doc\] .*? \| (\w+) x(\d+)$", n)
            if m:
                out[m[1]] = out.get(m[1], 0) + int(m[2])
        return out

    def _chips(self, st: IntakeState) -> list[Chip]:
        if st.ticket_for:
            return [*(Chip(label=x, send=x) for x in EXPECTATIONS), Chip(label="Cancel", send="cancel")]
        mine = self._mine(st)
        chips = [Chip(label="Raise a support ticket" + (f" for {c}" if len(mine) > 1 else ""), send=f"raise a support ticket for {c}") for c in mine[:3]]
        if st.stage is Stage.submitted:
            return [Chip(label="Check status", send="status"), *chips, Chip(label="Start a new claim", send="start over")]
        if not st.declared.policy_number:
            return [*chips, Chip(label="What documents do I need?", send="what documents do I need")]
        if st.docs:
            chips.append(Chip(label="Submit my claim", send="submit"))
        chips += [Chip(label="What documents do I need?", send="what documents do I need"), Chip(label="Is my data safe?", send="is my data safe")]
        return chips

    def _reply(self, st: IntakeState, msgs: list[str], claim_row=None) -> IntakeReply:
        row = claim_row if claim_row is not None else (self.repo.get_claim(st.claim_id) if st.stage is Stage.submitted else None)
        status, prog = None, None
        if row:
            status = Status(row["status"])
            if status in (Status.queued, Status.processing) and row["progress"]:
                prog = Progress.model_validate_json(row["progress"])
        return IntakeReply(claims=getattr(msgs, "claims", []), ticket=getattr(msgs, "ticket", None), session_id=st.session_id, claim_id=st.claim_id, stage=st.stage, messages=msgs, chips=self._chips(st),
                           checklist=self._checklist(st), declared=st.declared, docs=st.docs, claim_status=status, progress=prog)

    # ----------------------------------------------------------------- incoming message
    def message(self, session_id: str, text: str, files: list[tuple[str, Path]]) -> IntakeReply:
        st = self.load(session_id)
        if st is None:
            raise KeyError(session_id)
        if len(st.messages) > MAX_MESSAGES:
            return self._reply(st, ["This conversation is long; please start a new one."])
        out = Said()
        text = (text or "").strip()
        if text:
            st.messages.append(Message(role="user", text=text[:4000], ts=time.time()))
            if not files and (answer := self._ticket(st, text)) is not None:
                self._say(st, answer, None)
                self._save(st)
                return self._reply(st, answer)
        if st.stage is Stage.submitted:
            p = parse_message(text) if text else None
            if p and p.intent == "reset":
                return self.start()
            found = self._lookup(st, p.name, p.policy, p.claim) if p and not files else []
            if found:
                out += found
            elif files or (p and (p.policy or p.items or p.claimed or p.admission or p.discharge)):
                out.append("This claim is already submitted. To add documents, start a new message with 'start over', or ask your "
                           "claims officer; I won't change a claim that is under review.")
            else:
                out += self._status_lines(st)
                if p and p.intent == "why":
                    out.append(ONLY_STATUS)
            self._say(st, out, None)
            self._save(st)
            return self._reply(st, out)

        if text and (orders := scan(text)):                                 # typed orders to the software: recorded, never acted on
            if not any(n.startswith("[instructions]") for n in st.declared.notes):
                st.declared.notes.append(f"[instructions] {orders[0]['quote'][:180]}")
            out.append("I only take claim details and documents. Nothing written here can change how a claim is checked or decided.")
            text = clean(text)
        p = parse_message(text) if text else Parsed()
        if p.intent == "reset":
            return self.start()
        out += self._apply_text(st, p)
        for name, path in files:
            out += self._add_file(st, name, path)

        if p.intent == "docs":
            out.append("Usually: (1) the final hospital bill, (2) the discharge summary, (3) prescriptions and lab reports, and (4) your "
                       "member ID card if you have it. Photos, scans, PDFs and Word files all work; several files at once is fine.")
        elif p.intent == "how_long":
            out.append("Once you submit, the documents are read automatically and a claims officer reviews the claim. I can't promise "
                       "a decision time; ask me for 'status' any time and I'll tell you exactly where it is.")
        elif p.intent == "privacy":
            out.append(self.s.data_notice + " Every access and decision is logged. Originals are kept for the period the regulator requires.")
        elif p.intent == "cover":
            out.append("That depends on your plan, so I can't promise it here. When you file, your documents are checked against your own policy's wording, "
                       "and the answer names the clause behind every amount that is not paid. Your policy document lists what is covered.")
        elif p.intent == "status" and not (p.claim or p.policy or p.name):
            out.append("You haven't submitted a claim in this chat yet. To check on one you filed earlier, send its policy number with the "
                       "patient's name or the claim id. To file a new one, add your documents and say 'submit'.")
        elif p.intent == "help":
            out.append(GREETING)
        elif p.intent == "why":
            out.append(ONLY_STATUS if st.verified else TICKET_NEEDS_CLAIM)

        ready = bool(st.declared.policy_number) and bool(st.docs)
        if p.intent == "submit":
            if not st.declared.policy_number:
                out.append("I need your policy number first (3 letters + 7 digits, e.g. STH2400074).")
            elif not st.docs:
                out.append("I don't have any documents yet. Please upload at least the hospital bill.")
            else:
                return self._submit(st, out)
        informational = p.intent in ("docs", "how_long", "privacy", "status", "help", "why", "cover")
        d = st.declared
        looked_up = self._existing_claim_lines(st, p)
        out += looked_up
        if p.asks_name and not out:
            out.append("Who is the patient? Please type the full name as it appears on the hospital bill.")
        known_again = [f"{w} ({cur})" for w, v, cur in (("the patient's name", p.name, d.patient_name), ("the policy number", p.policy, d.policy_number)) if v and v == cur]
        if known_again and not out:
            out.append("I already have " + " and ".join(known_again) + ".")
        recognised = bool(out) or p.intent or files
        if not recognised:
            out.append("I didn't catch that. You can type for example 'policy STH2400074, patient Anita Joshi, admitted 17 Nov 2026, "
                       "discharged 23 Nov 2026', or attach files.")
            if p.leftover:
                st.declared.notes.append(f"[note] {p.leftover[:200]}")
        # one coherent next step, never two competing questions
        if looked_up and not st.docs:                                      # asking about a filed claim: do not push a new one
            pass
        elif not informational:
            if ready:
                missing = [c.item for c in self._checklist(st) if c.state == "needed"]
                out.append(("Still useful before you submit: " + ", ".join(missing) + ". You can submit anyway if you don't have them.") if missing
                           else "That's everything I need. Say 'submit' (or tap Submit my claim) to send it for review.")
                st.stage = Stage.ready
            else:
                need = []
                if not d.policy_number:
                    need.append("your policy number (3 letters + 7 digits, e.g. STH2400074)")
                if not st.docs:
                    need.append("your documents (hospital bill first)")
                if need:
                    hint = " To check on a claim you already filed, send its policy number with the patient's name or the claim id." if not any("[hint]" in n for n in d.notes) else ""
                    if hint:
                        d.notes.append("[hint]")
                    out.append("Next I need " + " and ".join(need) + "." + hint)
        self._say(st, out, None)
        self._save(st)
        return self._reply(st, out)

    def _existing_claim_lines(self, st: IntakeState, p: Parsed) -> list[str]:
        """Status of claims already filed, once per name and policy unless asked again."""
        d = st.declared
        if not (p.name or p.policy or p.claim or p.intent == "status"):
            return []
        asked = next((n[8:] for n in d.notes if n.startswith("[claim] ")), None)      # the claim id came first, the policy number follows
        if p.claim and not d.policy_number:
            d.notes = [n for n in d.notes if not n.startswith("[claim] ")] + [f"[claim] {p.claim}"]
        elif asked and p.policy and not p.claim:
            p.claim = asked
        key = f"[lookup] {(d.patient_name or '').lower()}|{d.policy_number}"
        if key in d.notes and not p.claim and p.intent != "status":
            return []
        out = self._lookup(st, d.patient_name, d.policy_number, p.claim)
        if out and key not in d.notes and not p.claim:
            d.notes.append(key)
        return out

    def _lookup(self, st: IntakeState, name: str | None, policy: str | None, claim: str | None) -> list[str]:
        """What a claimant may see of a filed claim. The policy number must match, together with the patient's name or the claim id.
        One of these alone gets the same reply whether or not such a claim exists."""
        if claim and not policy:
            return [f"To show claim {claim} I also need the policy number it was filed under (3 letters + 7 digits, e.g. STH2400074)."]
        if not policy or not (name or claim):
            return []
        if claim:
            row = self.repo.get_claim(claim)
            rows = [row] if row and (row["policy_number"] or "").upper() == policy else []
            if not rows:
                return [f"I can't find claim {claim} under policy {policy}. Please check both."]
        else:
            rows = [r for r in self.repo.find_by_patient_policy(name, policy) if r["claim_id"] != st.claim_id]
        if not rows:
            return []
        states = [claim_state(r) for r in rows]
        st.verified = list(dict.fromkeys([x.claim_id for x in states] + st.verified))[:10]
        return Said(["\n".join(line for x in states for line in self._status_text(x))
                     + "\nNeed more than the status? Raise a support ticket. To file another claim, attach its documents here."], states)

    def _status_text(self, c: ClaimStatusOut) -> list[str]:
        """Everything a claimant is told about a claim: its status and that of their latest ticket."""
        out = [c.text]
        if c.automatic:
            out[0] += " This was decided automatically." + (" If you disagree, raise a support ticket and a person will look at it." if c.state == "not_payable" else "")
        if t := self.repo.ticket_latest(c.claim_id):
            out.append(f"Support ticket {t['ticket_id']}: " + ("open, waiting for the support team." if t["status"] == "open" else f"answered. {t['answer']}"))
        return out

    # ----------------------------------------------------------------- support tickets
    def _mine(self, st: IntakeState) -> list[str]:
        """The claims this chat may raise a ticket for: the one filed here, and those whose policy number and name or id were given."""
        return list(dict.fromkeys(([st.claim_id] if st.stage is Stage.submitted else []) + st.verified))

    def _ticket(self, st: IntakeState, text: str) -> Said | None:
        """The ticket conversation: which claim, what is expected, done. None: the message is not about a ticket."""
        p = parse_message(text)
        if st.ticket_for:
            if re.fullmatch(r"(?i)\s*(cancel|never ?mind|no|stop|back)[\s.!]*", text):
                st.ticket_for = None
                return Said(["No ticket was raised."])
            if p.intent in ("reset", "status") and len(text) < 25:              # moved on without writing a request
                st.ticket_for = None
                return None
            return self._ticket_raise(st, text)
        if p.intent != "ticket":
            return None
        claims: list[ClaimStatusOut] = []
        mine = self._mine(st)
        named = [c for c in mine if re.search(rf"(?<![\w-]){re.escape(c)}(?![\w-])", text, re.I)]
        if not named and (p.policy or p.name or p.claim):                        # "raise a ticket for CLM031, policy STH2401665"
            found = self._lookup(st, p.name or st.declared.patient_name, p.policy or st.declared.policy_number, p.claim)
            if not isinstance(found, Said):
                return Said(found or [TICKET_NEEDS_CLAIM])
            claims = found.claims
            named = [c.claim_id for c in claims]
        about = named or mine
        if not about:
            return Said([TICKET_NEEDS_CLAIM])
        if len(about) > 1:
            return Said(["Which claim is it about? " + ", ".join(about) + "."], claims)
        st.ticket_for = about[0]
        return Said([f"What do you expect from the support team about claim {st.ticket_for}? Choose below or write it in your own words."], claims)

    def _ticket_raise(self, st: IntakeState, text: str) -> Said:
        orders = scan(text)                                                      # the same rule as everywhere: orders to the software are dropped
        try:
            req = TicketIn(claim_id=st.ticket_for, expectation=clean(text) if orders else text)
        except ValidationError:
            return Said(["Please write in a sentence or two (10 to 1,000 characters) what you expect from the support team, or say 'cancel'."])
        t = self.repo.ticket_raise(req.claim_id, req.expectation)
        self.repo.audit(req.claim_id, "claimant", "ticket.updated" if t["added"] else "ticket.raised", {"ticket": t["ticket_id"]})
        if orders:
            self.repo.audit(req.claim_id, "claimant", "security.instructions_in_chat", {"found": [orders[0]["quote"][:180]]})
        st.ticket_for = None
        done = f"Added to your open support ticket {t['ticket_id']}" if t["added"] else f"Support ticket {t['ticket_id']} is raised"
        return Said([f"{done} for claim {req.claim_id}. You asked: “{req.expectation}” The support team's answer will appear here when you check the claim's status."],
                    ticket=TicketRef(ticket_id=t["ticket_id"], claim_id=t["claim_id"], status=t["status"]))

    # ----------------------------------------------------------------- applying typed details
    def _apply_text(self, st: IntakeState, p: Parsed) -> list[str]:
        out: list[str] = []
        d = st.declared
        upd: dict = {}
        if p.policy:
            upd["policy_number"] = p.policy
        if p.name:
            upd["patient_name"] = p.name
        if p.diagnosis:
            from .extract import snap_diagnosis
            upd["diagnosis"] = snap_diagnosis(p.diagnosis)
        if p.admission:
            upd["admission_date"] = p.admission
        if p.discharge:
            upd["discharge_date"] = p.discharge
        if p.claimed is not None:
            upd["claimed_amount"] = p.claimed
        trial = d.model_dump()
        trial.update(upd)
        if p.items:
            trial["items"] = [*(i for i in d.items), *[{"description": a, "amount": b} for a, b in p.items]][:60]
        try:
            new = Declared.model_validate(trial)
        except ValidationError as e:
            msg = "; ".join(x["msg"].replace("Value error, ", "") for x in e.errors())
            out.append(f"I couldn't use that: {msg}. Please check and send it again.")
            return out
        got: list[str] = []
        if upd.get("policy_number") and upd["policy_number"] != d.policy_number:
            got.append(f"policy {new.policy_number}")
        if upd.get("patient_name") and upd["patient_name"] != d.patient_name:
            got.append(f"patient {new.patient_name}")
        if upd.get("admission_date") and upd["admission_date"] != d.admission_date:
            got.append(f"admitted {new.admission_date:%d %b %Y}")
        if upd.get("discharge_date") and upd["discharge_date"] != d.discharge_date:
            got.append(f"discharged {new.discharge_date:%d %b %Y}")
        if upd.get("diagnosis") and upd["diagnosis"] != d.diagnosis:
            got.append(f"diagnosis {new.diagnosis}")
        if upd.get("claimed_amount") is not None and upd["claimed_amount"] != d.claimed_amount:
            got.append(f"total claimed ₹{new.claimed_amount:,.2f}")
        if p.items:
            got.append(f"{len(p.items)} line item(s) (₹{sum(v for _, v in p.items):,.2f})")
        st.declared = new
        if got:
            out.append("Noted (as you told me, not yet checked against your documents): " + "; ".join(got) + ".")
        if p.unlabelled:
            out.append("I saw the date " + ", ".join(f"{x:%d %b %Y}" for x in p.unlabelled) +
                       " but can't tell whether it's the admission or the discharge. Please say 'admitted on …' or 'discharged on …'.")
        if (p.items or p.claimed is not None) and st.declared.items and st.declared.claimed_amount is not None:
            diff = st.declared.claimed_amount - st.declared.items_total()
            if diff != 0:
                out.append(f"Heads-up: your line items add up to ₹{st.declared.items_total():,.2f}, but the total you gave is "
                           f"₹{st.declared.claimed_amount:,.2f} (difference ₹{abs(diff):,.2f}). Please correct whichever is wrong.")
        return out

    # ----------------------------------------------------------------- applying files
    def _add_file(self, st: IntakeState, name: str, path: Path) -> list[str]:
        name = re.sub(r"[^\w .()-]", "_", name or "file")[:120]
        if len(st.docs) >= MAX_DOCS:
            return [f"{name}: you've reached the limit of {MAX_DOCS} files for one claim."]
        try:
            size = path.stat().st_size
            if size == 0:
                return [f"{name}: the file is empty."]
            if size > MAX_BYTES:
                return [f"{name}: larger than {MAX_BYTES // 1048576} MB; please send a smaller scan."]
            kind_ext = _sniff(path) or path.suffix.lower()
            work = Path(tempfile.mkdtemp(prefix="intake-", dir=self.s.scratch_dir))
            try:
                if kind_ext == ".zipish":
                    kind_ext = path.suffix.lower() if path.suffix.lower() in OFFICE else ".docx"
                src, kind = path, "image"
                if kind_ext == ".pdf":
                    kind, pages = "pdf", _pdf_pages(path)
                elif kind_ext in IMAGES:
                    from PIL import Image
                    try:
                        with Image.open(path) as im:
                            im.verify()
                    except Exception:
                        return [f"{name}: I couldn't open this image. Try a JPEG or PNG."]
                    pages = 1
                elif kind_ext in OFFICE or path.suffix.lower() in OFFICE:
                    renamed = work / ("doc" + (kind_ext if kind_ext in OFFICE else path.suffix.lower()))
                    shutil.copyfile(path, renamed)
                    src = _soffice_to_pdf(renamed, work)
                    kind, pages = "converted", _pdf_pages(src)
                else:
                    return [f"{name}: I can read PDF, JPEG/PNG/TIFF photos and Word/ODT/RTF/TXT/Excel files, not this type."]
                if pages > MAX_PAGES_PER_DOC:
                    return [f"{name}: {pages} pages is more than the {MAX_PAGES_PER_DOC}-page limit; please split it."]
                ext = ".pdf" if kind in ("pdf", "converted") else (".jpg" if kind_ext in (".jpg", ".jpeg") else kind_ext)
                stored = work / f"up{ext}"
                shutil.copyfile(src, stored)
                ref = ingest_original(self.ctx.blobs, stored)
                if any(d.ref == ref for d in st.docs):
                    return [f"{name}: you already sent this file; I kept one copy."]
                types, weak = self._preview(stored, work)
                st.docs.append(StoredDoc(ref=ref, name=name, kind=kind, pages=pages, bytes=size))
                for t, n in types.items():
                    st.declared.notes.append(f"[doc] {name} | {t} x{n}")
                msg = f"Received {name} ({pages} page{'s' if pages != 1 else ''}"
                if kind == "converted":
                    msg += ", converted to PDF"
                msg += ")."
                if types:
                    msg += " Looks like: " + ", ".join(f"{TYPE_LABEL.get(t, t)}" for t in types) + "."
                if weak:
                    msg += f" Page(s) {', '.join(str(i + 1) for i in weak)} are hard to read; a clearer photo or scan would help."
                return [msg]
            finally:
                shutil.rmtree(work, ignore_errors=True)
        except subprocess.TimeoutExpired:
            return [f"{name}: took too long to open; please try a PDF or photo."]
        except ValueError as e:
            return [f"{name}: {e}."]
        except Exception as e:                                        # never leak internals to the claimant
            self.repo.audit(st.claim_id, "intake", "intake.file_error", {"file": name, "error": f"{type(e).__name__}: {e}"[:200]})
            return [f"{name}: I couldn't read this file. Please try again or send it as a PDF or photo."]

    def _preview(self, stored: Path, work: Path) -> tuple[dict[str, int], list[int]]:
        """Classify the first pages now (OCR is cached by content hash, so the real run later is free)."""
        from .extract import classify
        types: dict[str, int] = {}
        weak: list[int] = []
        try:
            imgs = render_pages(stored, work / "pages", 200)[:PREVIEW_PAGES]
            for i, im in enumerate(imgs):
                pg = ocr_image(im, self.s.ocr_langs, self.ctx.ocr_cache)
                conf = sum(ln.conf for ln in pg.lines) / max(1, len(pg.lines))
                if len(pg.lines) < 3 or conf < 55:
                    weak.append(i)
                    continue
                t, _ = classify(pg)
                types[t] = types.get(t, 0) + 1
        except Exception:
            pass
        return types, weak

    # ----------------------------------------------------------------- submit / status
    def _submit(self, st: IntakeState, out: list[str]) -> IntakeReply:
        d = st.declared
        self.repo.enqueue(st.claim_id, d.policy_number, [x.ref for x in st.docs], "chat")
        if any(n.startswith("[instructions]") for n in d.notes):
            self.repo.audit(st.claim_id, "claimant", "security.instructions_in_chat", {"found": [n[15:] for n in d.notes if n.startswith("[instructions]")]})
        self.repo.audit(st.claim_id, "claimant", "intake.submitted",
                        {"docs": len(st.docs), "declared": sorted(k for k, v in d.model_dump(exclude={"notes", "items"}).items() if v),
                         "declared_items": len(d.items)})
        st.stage, st.submitted_at, st.last_reported = Stage.submitted, time.time(), None
        out.append(f"Submitted. Your claim reference is {st.claim_id}. I'm reading your {len(st.docs)} file(s) now; "
                   "say 'status' any time to see progress.")
        self._say(st, out, None)
        self._save(st)
        return self._reply(st, out)

    def status(self, session_id: str) -> IntakeReply:
        st = self.load(session_id)
        if st is None:
            raise KeyError(session_id)
        if st.stage is not Stage.submitted:
            return self._reply(st, [])
        row = self.repo.get_claim(st.claim_id)
        out = Said()
        now = ("decided" if row["final_decision"] else row["status"]) if row else None
        if now in ("ready", "failed", "decided") and now != st.last_reported:     # said once per change
            out = self._status_lines(st)
            st.last_reported = now
            self._say(st, out, None)
            self._save(st)
        return self._reply(st, out, row)

    def _status_lines(self, st: IntakeState) -> Said:
        row = self.repo.get_claim(st.claim_id)
        if not row:
            return Said(["I can't find that claim right now; please try again shortly."])
        c = claim_state(row)
        return Said(["\n".join(self._status_text(c))], [c])
