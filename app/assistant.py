"""Officer assistant: scoped retrieval + conversation memory (the way a coding copilot scopes context to what you are on).

Retrieval is optimistic and narrow: the question is resolved to an entity first (a claim id or a patient name), then ONLY
that entity's evidence pack is loaded, lazily, by the skill that answers. "naveen's reports" never reads anyone else's
claim; the reply says exactly what was loaded. Follow-ups ("and his fraud flags?") reuse the focus held in memory.

Memory is small and bounded: the current focus (<= 5 claims), the last 8 turns (truncated), and a compact list of claims
discussed. Nothing from earlier turns is replayed to a model, so an hour-long session costs the same as its last question.
A question no skill covers is answered from the focused claim's documents (skill `ask_documents`) or with "I don't know". Sessions belong to one officer.
"""
from __future__ import annotations

import re
import secrets
import time

from pydantic import BaseModel, Field

from . import skills as sk
from . import skills_builtin  # noqa: F401  (registers the built-ins)

MAX_FOCUS, MAX_TURNS, MAX_DISCUSSED, MAX_LOG = 5, 8, 12, 100
CLAIM_ID = re.compile(r"(?<![\w-])(?=[\w-]*\d)[A-Za-z][\w-]{1,39}(?![\w-])")      # any id with a digit: CLM031, CLM-20261223-2856C3, WEB-…, MINE-1
STOP = set("""a an the and or of for on in at to is are was were be been about show me give get find pull open see tell what whats which who whom how why when
where does do did has have had his her their him them she he it its this that these those same also again another rejection rejected reject denial denied deny approval approved approve refused refusal declined decision decided reason reasons why partial query queried
admitted admission discharged discharge diagnosis treatment treated hospital hospitals doctor stay days amount amounts payment paid pay payable room rent bill bills
covered coverage eligible outcome verdict recommendation officer agent please can could would should
report reports audit audits receipt receipts document documents file files claim claims fraud flag flags signal signals confidence policy clause
calculation calculations payable deduction deductions summary status history trail details detail patient patients member latest recent oldest newest
last first second third next previous one ones all any only just more less ok okay yes no thanks thank mr mrs ms shri smt dr and's
if suppose hypothetical network outside inside inpatient daycare day care per icu smart senior age aged type books balance balances reconcile reconciled numbers total totals add adds up""".split())
PRON = re.compile(r"\b(he|she|him|her|his|hers|they|them|their|this|that|same|it|its|the claim|this claim|that one|there)\b", re.I)
ORD = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "latest": 0, "newest": 0, "recent": 0, "oldest": -1, "last": -1}


class Turn(BaseModel):
    q: str
    a: str
    skill: str | None = None
    focus: list[str] = Field(default_factory=list)


class Entry(BaseModel):
    """One exchange as the officer saw it, for reopening an old chat. Never used to answer."""
    q: str
    a: str
    ts: float


class Memory(BaseModel):
    session_id: str
    officer: str
    focus: list[str] = Field(default_factory=list)
    discussed: list[str] = Field(default_factory=list)
    turns: list[Turn] = Field(default_factory=list)
    log: list[Entry] = Field(default_factory=list)
    pending: list[str] | None = None                    # claim ids offered when a name was ambiguous
    created: float = Field(default_factory=time.time)
    updated: float = Field(default_factory=time.time)


class Reply(BaseModel):
    session_id: str
    answer: str
    skill: str | None
    focus: list[dict]
    sources: list[dict] = Field(default_factory=list)
    followups: list[str] = Field(default_factory=list)
    retrieved: dict
    context: dict
    data: dict | None = None


def _names_a_number(text: str) -> bool:
    """"what is 650?" is a question about the claim. The digits of claim ids and policy numbers (CLM001, clm 001, STH2400074) are not amounts."""
    from .retrieval import POLICY
    rest = re.sub(r"(?i)\b(rs|inr)\.?\s*(?=\d)", " ", text)
    rest = re.sub(r"(?i)\b(clm|web|hid|sth|claim|policy)(\s+(id|no|number))?[\s:#-]*\d[\w-]*", " ", CLAIM_ID.sub(" ", POLICY.sub(" ", rest)))
    return re.search(r"(?<![\w-])\d", rest) is not None


def _strong_names(text: str) -> list[str]:
    """Names the user clearly meant: a possessive ("naveen's"), a name after for/of/about/patient, or a message that is just a name."""
    out = []
    for m in re.finditer(r"\b([A-Za-z][A-Za-z.-]{2,})'s\b", text):
        if m[1].lower() not in STOP:
            out.append(m[1])
    for m in re.finditer(r"\b(?:for|of|about|patient|named|claimant)\s+(?:mr|mrs|ms|shri|smt)?\.?\s*([A-Za-z][A-Za-z.' -]{2,30})", text, re.I):
        w = [x for x in re.split(r"[?,;:!]|\b(?:and|with|from|please|her|his|their)\b", m[1], flags=re.I)[0].split() if x.lower() not in STOP]
        if w:
            out.append(" ".join(w))
    bare = text.strip(" ?.!")
    if re.fullmatch(r"[A-Za-z][A-Za-z.'-]+(?:\s+[A-Za-z][A-Za-z.'-]+){0,2}", bare) and not sk.choose(bare) and not any(w.lower() in STOP for w in bare.split()):
        out.append(bare)
    return out


def _candidates(text: str) -> list[str]:
    """Possible patient names in a question, best first: possessives, words after for/of/about, then capitalised runs."""
    out: list[str] = []

    def add(p: str) -> None:
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z.'-]*", p) if w.lower().strip(".'") not in STOP]
        for n in range(len(words), 0, -1):
            cand = " ".join(words[:n])
            if len(cand) >= 3 and cand.lower() not in out:
                out.append(cand.lower())
    for m in re.finditer(r"\b([A-Za-z][A-Za-z.-]+)'s\b", text):
        add(m[1])
    for m in re.finditer(r"\b(?:for|of|about|on|patient|named|claimant|mr|mrs|ms|shri|smt)\.?\s+([A-Za-z][A-Za-z.' -]{1,40})", text, re.I):
        add(re.split(r"[?,;:!]|\b(?:and|with|from|please)\b", m[1], flags=re.I)[0])
    for m in re.finditer(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})\b", text):
        add(m[1])
    run: list[str] = []                                                     # lower-case runs: "show anita das reports" -> "anita das"
    for w in re.findall(r"[a-z][a-z.'-]*", text.lower()) + [""]:
        if w and w.strip(".'") not in STOP:
            run.append(w)
            continue
        for n in range(min(len(run), 3), 1, -1):
            c = " ".join(run[:n])
            if len(c) >= 5 and c not in out:
                out.append(c)
        run = []
    for m in re.finditer(r"\b([a-z]{3,})\b", text.lower()):                 # lower-case single names ("naveen report")
        if m[1] not in STOP and m[1] not in out:
            out.append(m[1])
    return out[:8]


class SkillContext:
    def __init__(self, ctx, text: str, claim_id: str | None, claims: list[str], who: str):
        self.ctx, self.text, self.claim_id, self.claims, self.who = ctx, text, claim_id, claims, who
        self.loaded: dict[str, dict] = {}                # what was actually retrieved, for the transparency line
        self._rep: dict[str, dict] = {}
        self._live = None

    def report(self, cid: str) -> dict:
        from .report import build_report
        if cid not in self._rep:
            self._rep[cid] = build_report(self.ctx, cid)
            self.loaded[cid] = {"sections": ["report"]}
        return self._rep[cid]

    def documents(self, cid: str) -> list[dict]:
        row = self.ctx.repo.get_claim(cid)
        import json
        from pathlib import Path
        out = []
        for i, ref in enumerate(json.loads(row["files"]) if row and row["files"] else []):
            key = ref[5:] if ref.startswith("blob:") else None
            out.append({"name": f"file {i + 1}{Path(key or ref).suffix}", "available": bool(key) and self.ctx.blobs.exists(key) and row["purged_at"] is None, "url": f"/api/claims/{cid}/documents/{i}"})
        self.loaded.setdefault(cid, {"sections": []})["sections"].append("documents")
        return out

    def live(self) -> dict:
        self._live = self._live or self.ctx.repo.live()
        self.loaded["queue"] = {"sections": ["live"]}
        return self._live


class Assistant:
    def __init__(self, ctx, skills_dir=None):
        self.ctx = ctx
        self.loaded = sk.load_dir(skills_dir)

    # ------------------------------------------------------------- memory
    def _key(self, sid: str) -> str:
        return f"asst:{sid}"

    def _load(self, sid: str | None, officer: str) -> Memory:
        if sid:
            raw = self.ctx.repo.intake_get(self._key(sid), self.ctx.settings.chat_history_days)
            if raw:
                m = Memory.model_validate_json(raw)
                if m.officer != officer:
                    raise PermissionError("this conversation belongs to another officer")
                return m
        return Memory(session_id=sid or secrets.token_urlsafe(12), officer=officer)

    def _save(self, m: Memory) -> None:
        m.updated = time.time()
        self.ctx.repo.intake_put(self._key(m.session_id), "assistant", m.model_dump_json())

    def history(self, sid: str, officer: str) -> dict | None:
        """An old chat to show again, or None if there is none (never existed, deleted or expired)."""
        if self.ctx.repo.intake_get(self._key(sid), self.ctx.settings.chat_history_days) is None:
            return None
        m = self._load(sid, officer)
        log = m.log or [Entry(q=t.q, a=t.a, ts=m.updated) for t in m.turns]
        return {"session_id": sid, "messages": [e.model_dump() for e in log], "focus": self._focus_info(m), "updated": m.updated}

    def delete(self, sid: str, officer: str) -> None:
        self._load(sid, officer)                                         # only its owner may delete it
        self.ctx.repo.chat_delete(self._key(sid))

    def _focus_info(self, m: Memory) -> list[dict]:
        rows = [(cid, self.ctx.repo.get_claim(cid)) for cid in m.focus]
        return [{"claim_id": cid, "patient": r["patient"] if r else None, "decision": (r["final_decision"] or r["decision"]) if r else None} for cid, r in rows]

    def reset(self, sid: str, officer: str) -> None:
        m = self._load(sid, officer)
        m.focus, m.pending, m.turns, m.log = [], None, [], []
        self._save(m)

    # ------------------------------------------------------------- entity resolution
    def _resolve(self, text: str, m: Memory) -> tuple[list[str], str | None, list[dict] | None]:
        """-> (claim ids in focus, note, ambiguity options). Index lookups only; never scans claim bodies."""
        repo = self.ctx.repo
        if m.pending:                                                    # answering "which one did you mean?"
            pick = re.search(r"\b(\d)\b", text)
            ids = [c.upper() for c in CLAIM_ID.findall(text)]
            for i in ids:
                if i in m.pending:
                    return [i], None, None
            if pick and 1 <= int(pick[1]) <= len(m.pending):
                return [m.pending[int(pick[1]) - 1]], None, None
            low = text.lower()
            for w, i in ORD.items():
                if re.search(rf"\b{w}\b", low) and abs(i) < len(m.pending):
                    return [m.pending[i]], None, None
        ids = []
        named = CLAIM_ID.findall(text)[:MAX_FOCUS]
        for c in named:
            known = next((x for x in dict.fromkeys((c.upper(), c)) if repo.get_claim(x)), None)
            if known and known not in ids:
                ids.append(known)
        if ids:
            return ids[:MAX_FOCUS], None, None
        from .retrieval import fuzzy_names, policies_in
        for pol in policies_in(text):                                     # "claims on policy STH2400074"
            rows = repo.find_by_policy(pol)
            if rows:
                patients = {(r["patient"] or "").lower() for r in rows}
                if (len(patients) > 1 or len(rows) > MAX_FOCUS) and not re.search(r"(?i)\b(all|every|each)\b", text):
                    return [], f"{len(rows)} claims are filed under policy {pol}. Which one?", [dict(r) for r in rows[:8]]
                return [r["claim_id"] for r in rows][:MAX_FOCUS], None, None
            return [], f"No claim is filed under policy {pol}. Check the number, or give the claim id or the patient's name.", None
        lost = next((c for c in named if re.match(r"(?i)(clm|web)[-_]?\d", c)), None)
        if lost:                                                          # say so, rather than answer about the previous claim
            return [], f"I couldn't find claim {lost.upper()}. Check the id, or give the patient's name or policy number.", None
        cands = _candidates(text)

        def fuzzy_pick(cs):
            for cand in cs:
                best = fuzzy_names(repo, cand)
                if best:
                    top = [n for n, sc in best if sc >= best[0][1] - 3]
                    rows = [r for n in top for r in repo.find_by_patient(n, limit=4)]
                    names = {r["patient"].lower() for r in rows if r["patient"]}
                    if len(names) > 1:
                        return [], f"I couldn't find “{cand}” exactly. Did you mean one of these?", [dict(r) for r in rows[:8]]
                    if rows:
                        return [r["claim_id"] for r in rows][:MAX_FOCUS], f"Showing the closest match to “{cand}”: {rows[0]['patient']}.", None
            return None
        multi = [c for c in cands if " " in c]
        if multi and not any(repo.find_by_patient(c, limit=1) for c in multi):    # a full name with a typo beats a bare first name
            hit = fuzzy_pick(multi[:2])
            if hit:
                return hit
        for cand in cands:
            rows = repo.find_by_patient(cand, limit=8)
            if not rows:
                continue
            names = {r["patient"].lower() for r in rows if r["patient"]}
            if len(names) > 1 and not any(n == cand for n in names):
                return [], f"More than one patient matches “{cand}”. Which one?", [dict(r) for r in rows]
            rows = [r for r in rows if r["patient"] and (r["patient"].lower() == cand or len(names) == 1 or r["patient"].lower().startswith(cand))]
            ordered = [r["claim_id"] for r in rows]
            low = text.lower()
            for w, i in ORD.items():
                if re.search(rf"\b{w}\b", low) and ordered:
                    return [ordered[i] if abs(i) < len(ordered) else ordered[0]], None, None
            return ordered[:MAX_FOCUS], None, None
        for cand in cands[:4]:                                           # typo-tolerant fallback: "lalita bhat" -> Lalitha Bhatt
            best = fuzzy_names(repo, cand)
            if best:
                top = [n for n, sc in best if sc >= best[0][1] - 3]
                rows = [r for n in top for r in repo.find_by_patient(n, limit=4)]
                names = {r["patient"].lower() for r in rows if r["patient"]}
                if len(names) > 1:
                    return [], f"I couldn't find “{cand}” exactly. Did you mean one of these?", [dict(r) for r in rows[:8]]
                if rows:
                    return [r["claim_id"] for r in rows][:MAX_FOCUS], f"Showing the closest match to “{cand}”: {rows[0]['patient']}.", None
        strong = _strong_names(text)
        if strong:                                                       # a name was given and nothing matched: say so, don't reuse the old focus
            return [], f"I couldn't find a patient or claim matching “{strong[0]}”. Check the spelling, or give the claim id or policy number.", None
        if m.focus:                                                      # a follow-up: no new entity named, keep the focus
            low = text.lower()
            for w, i in ORD.items():
                if re.search(rf"\b{w}\b", low) and len(m.focus) > 1:
                    return [m.focus[i] if abs(i) < len(m.focus) else m.focus[0]], None, None
            return m.focus, None, None
        return [], None, None

    def _asks_more(self, text: str, focus: list[str]) -> bool:
        """Is there a question left once the claim ids, policy numbers and patient names are taken out?"""
        from rapidfuzz import fuzz

        from .grounding import words
        from .retrieval import POLICY
        rest = POLICY.sub(" ", CLAIM_ID.sub(" ", text))
        rows = [self.ctx.repo.get_claim(c) for c in focus]
        names = words(" ".join((r["patient"] or "") for r in rows if r))
        return any(w not in ORD and all(fuzz.ratio(w, n) < 70 for n in names) for w in words(rest.replace("'s", " ")))

    # ------------------------------------------------------------- one turn
    def ask(self, sid: str | None, officer: str, text: str) -> Reply:
        text = (text or "").strip()[:600]
        m = self._load(sid, officer)
        repo = self.ctx.repo
        s = sk.choose(text)
        focus, note, options = self._resolve(text, m)
        if options:
            m.pending = [o["claim_id"] for o in options]
            lines = "\n".join(f"{i + 1}. {o['claim_id']} · {o['patient']} · {o['status']}" for i, o in enumerate(options))
            return self._finish(m, text, note + "\n" + lines, None, [], [], {"claims": [], "sections": []}, officer, [])
        m.pending = None
        if note and not focus:
            return self._finish(m, text, note, None, [], ["help"], {"claims": [], "sections": []}, officer, m.focus)
        if s is None and focus:                                          # just a name or id: the case file. A real question: the documents
            s = sk.REGISTRY["ask_documents" if self._asks_more(text, focus) or _names_a_number(text) else "claim_summary"]
        if s is None:
            return self._finish(m, text, "I don't know what you want to see. Which patient or claim is it about? Give a name, a claim id or a policy number, or type “help”.", None, [], ["help"], {"claims": [], "sections": []}, officer, focus)
        if s.scope == "claim" and not focus:
            return self._finish(m, text, "Which claim or patient? Name a claim id (e.g. CLM004) or a patient.", s.name, [], [], {"claims": [], "sections": []}, officer, [])
        if focus:
            m.focus = focus
            m.discussed = ([c for c in focus if c not in m.discussed] + m.discussed)[:MAX_DISCUSSED]
        answers, sources, follow, loaded = [], [], [], {}
        targets = focus if (s.scope == "claim") else [None]
        for cid in targets[:MAX_FOCUS]:
            sc = SkillContext(self.ctx, text, cid, focus, officer)
            try:
                res = s.handler(sc)
            except Exception as e:                                       # a broken skill must not take the assistant down
                res = sk.SkillResult(f"The “{s.name}” skill failed ({type(e).__name__}). Nothing was changed.")
            answers.append(res.answer)
            sources += res.sources
            follow = follow or res.followups
            loaded.update(sc.loaded)
            if cid:
                repo.audit(cid, officer, "assistant.view", {"skill": s.name})   # every claim the assistant opens is attributable
        return self._finish(m, text, (note + "\n\n" if note else "") + "\n\n".join(answers), s.name, sources, follow, {"claims": [k for k in loaded if k != "queue"], "sections": sorted({x for v in loaded.values() for x in v["sections"]})}, officer, focus, res.data if len(answers) == 1 else None)

    def _finish(self, m: Memory, q: str, a: str, skill: str | None, sources, follow, retrieved, officer, focus, data=None) -> Reply:
        m.turns = (m.turns + [Turn(q=q[:200], a=a[:300], skill=skill, focus=list(focus))])[-MAX_TURNS:]
        m.log = (m.log + [Entry(q=q, a=a[:6000], ts=time.time())])[-MAX_LOG:]
        self._save(m)
        info = self._focus_info(m)
        ctx_chars = sum(len(t.q) + len(t.a) for t in m.turns)
        return Reply(session_id=m.session_id, answer=a, skill=skill, focus=info, sources=sources[:80], followups=follow[:4],
                     retrieved={**retrieved, "scanned": "index lookup by patient/claim id; no other claim was read"},
                     context={"turns_kept": len(m.turns), "focus": len(m.focus), "discussed": len(m.discussed), "approx_tokens": ctx_chars // 4,
                              "policy": f"last {MAX_TURNS} turns + focus ≤ {MAX_FOCUS} claims; earlier turns are never replayed to a model"},
                     data=data)
