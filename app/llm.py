"""Provider-agnostic LLM layer. The LLM never decides a number or a decision (see ARCHITECTURE.md).

Allowed jobs, each fenced:
  1. explain_line        - plain-language reason for a line whose amount is already fixed; every quoted
                           phrase must appear verbatim in the cited clause, otherwise the quote is dropped.
  2. cross_check_policy  - independently re-reads clause text into the same schema the regex parser filled;
                           disagreements are surfaced at load time (a policy-parse regression detector).
  3. answer              - officer chat grounded on ONE claim's documents; every citation must be a page of
                           that claim. Without a model it falls back to extractive retrieval (still grounded).
Residency: point LLM_BASE_URL at an India-region endpoint (Bedrock Mumbai, Azure OpenAI Central India, or a
self-hosted model). With LLM_PROVIDER=none nothing leaves the machine and the system still works end to end.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Protocol

import httpx
from rapidfuzz import fuzz


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def cost_inr(self, in_per_mtok: float, out_per_mtok: float) -> float:
        return self.input_tokens / 1e6 * in_per_mtok + self.output_tokens / 1e6 * out_per_mtok


class LLM(Protocol):
    name: str

    def complete(self, system: str, user: str, max_tokens: int = 600) -> tuple[str, Usage]: ...


class NoLLM:
    name = "none"

    def complete(self, system: str, user: str, max_tokens: int = 600) -> tuple[str, Usage]:
        raise RuntimeError("LLM not configured")


class AnthropicLLM:
    """Messages API. Works against api.anthropic.com or any compatible gateway in an India region."""

    name = "anthropic"

    def __init__(self, model: str, api_key: str, base_url: str = "https://api.anthropic.com", timeout: float = 30.0):
        self.model, self.key, self.url = model, api_key, base_url.rstrip("/")
        self.http = httpx.Client(timeout=timeout)

    def complete(self, system: str, user: str, max_tokens: int = 600) -> tuple[str, Usage]:
        r = self.http.post(f"{self.url}/v1/messages", headers={"x-api-key": self.key, "anthropic-version": "2023-06-01"},
                           json={"model": self.model, "max_tokens": max_tokens, "system": system,
                                 "messages": [{"role": "user", "content": user}]})
        r.raise_for_status()
        d = r.json()
        text = "".join(b.get("text", "") for b in d.get("content", []))
        u = d.get("usage", {})
        return text, Usage(u.get("input_tokens", 0), u.get("output_tokens", 0))


def make_llm(settings) -> LLM:
    if settings.llm_provider == "anthropic" and settings.llm_api_key and settings.llm_model:
        return AnthropicLLM(settings.llm_model, settings.llm_api_key, settings.llm_base_url or "https://api.anthropic.com")
    return NoLLM()


# ------------------------------------------------------------------ guard rails
def verified_quotes(quotes: list[str], source: str) -> list[str]:
    """Keep only quotes that really occur in `source` (whitespace/case-insensitive, small OCR slack)."""
    src = re.sub(r"\s+", " ", source).lower()
    keep = []
    for q in quotes:
        qq = re.sub(r"\s+", " ", q).lower().strip(" .\"'")
        if qq and (qq in src or fuzz.partial_ratio(qq, src) >= 96):
            keep.append(q)
    return keep


def template_reason(line: dict) -> str:
    return line["reason"]


def explain_line(llm: LLM, line: dict, clause_texts: dict[str, str]) -> dict:
    """Returns {"text", "quotes", "assisted": bool, "usage"}; deterministic template when no LLM."""
    base = {"text": template_reason(line), "quotes": [], "assisted": False, "usage": Usage()}
    if isinstance(llm, NoLLM) or not line["clauses"]:
        base["quotes"] = [clause_texts[c] for c in line["clauses"] if c in clause_texts][:2]
        return base
    ctx = "\n".join(f"Clause {c}: {clause_texts.get(c, '')}" for c in line["clauses"])
    system = ("You explain an insurance claim line to a claims officer in one or two sentences. The payable amount is already "
              "fixed by a rules engine: do NOT recalculate or change it. Reply as JSON {\"explanation\": str, \"quotes\": [str]} "
              "where every quote is copied verbatim from the clauses given.")
    user = f"Line: {line['label']} billed {line['billed']} payable {line['payable']}. Engine reason: {line['reason']}\n{ctx}"
    try:
        text, usage = llm.complete(system, user, 300)
        obj = json.loads(re.search(r"\{[\s\S]*\}", text).group(0))
        quotes = verified_quotes(obj.get("quotes", []), ctx)
        return {"text": str(obj.get("explanation", base["text"]))[:600], "quotes": quotes, "assisted": True, "usage": usage}
    except Exception:
        return base


def cross_check_policy(llm: LLM, policy) -> list[str]:
    """Ask the model to read the numeric parameters of a policy from the clause text and report differences with the
    parsed values. Returns a list of human-readable discrepancies (empty = agree / no LLM)."""
    if isinstance(llm, NoLLM):
        return []
    system = "Extract parameters from insurance policy clauses. Reply with JSON only."
    user = (f"Clauses:\n4.1 {policy.clauses.get('4.1')}\n4.3 {policy.clauses.get('4.3')}\n6.1 {policy.clauses.get('6.1')}\n"
            'Return {"normal_room_inr_per_day": number|null, "normal_room_pct_si": number|null, "cataract_sublimit_inr": number|null, "copay_pct": number, "copay_min_age": number|null}')
    try:
        text, _ = llm.complete(system, user, 300)
        d = json.loads(re.search(r"\{[\s\S]*\}", text).group(0))
    except Exception as e:
        return [f"LLM cross-check unavailable: {e}"]
    issues = []
    if d.get("cataract_sublimit_inr") and float(d["cataract_sublimit_inr"]) != float(policy.cataract_sublimit):
        issues.append(f"cataract sub-limit: parsed {policy.cataract_sublimit}, LLM {d['cataract_sublimit_inr']}")
    if float(d.get("copay_pct") or 0) != float(policy.copay_pct):
        issues.append(f"co-pay: parsed {policy.copay_pct}, LLM {d.get('copay_pct')}")
    return issues


# ------------------------------------------------------------------ officer chat
def answer(llm: LLM, question: str, claim_ctx: dict) -> dict:
    """claim_ctx: {"pages": [{"page": n, "type": str, "text": str}], "fields": {...}, "ledger": [...]}"""
    pages = claim_ctx["pages"]
    if isinstance(llm, NoLLM):
        q = set(re.findall(r"[a-z]{3,}", question.lower()))
        scored = []
        for p in pages:
            for ln in p["text"].splitlines():
                toks = set(re.findall(r"[a-z]{3,}", ln.lower()))
                if toks & q:
                    scored.append((len(toks & q), p["page"], ln.strip()))
        scored.sort(reverse=True)
        hits = [{"page": pg, "text": t} for _, pg, t in scored[:5]]
        text = "Closest lines in this claim's documents:\n" + "\n".join(f"- p.{h['page']}: {h['text']}" for h in hits) if hits \
            else "Nothing in this claim's documents matches that question."
        return {"answer": text, "citations": [h["page"] for h in hits], "grounded": True, "mode": "extractive", "usage": Usage()}
    ctx = "\n\n".join(f"[page {p['page']} - {p['type']}]\n{p['text'][:2500]}" for p in pages)
    system = ("Answer the claims officer's question using ONLY the claim documents below. Cite page numbers like [p.2]. "
              "If the documents do not say, answer that they do not. Never invent amounts.")
    text, usage = llm.complete(system, f"{ctx}\n\nExtracted fields: {json.dumps(claim_ctx.get('fields', {}), default=str)}\n\nQuestion: {question}", 500)
    cited = sorted({int(n) for n in re.findall(r"\[p\.(\d+)\]", text)})
    valid = {p["page"] for p in pages}
    bad = [c for c in cited if c not in valid]
    if bad:
        text = re.sub(r"\[p\.(%s)\]" % "|".join(map(str, bad)), "", text)
    return {"answer": text, "citations": [c for c in cited if c in valid], "grounded": not bad, "mode": "llm", "usage": usage}
