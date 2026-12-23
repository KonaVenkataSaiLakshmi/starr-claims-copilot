"""Provider-agnostic LLM layer. The LLM never decides a number or a decision (see ARCHITECTURE.md).

Allowed jobs, each fenced:
  1. explain_lines       - plain-language reasons for lines whose amounts are already fixed; every quoted
                           phrase must appear verbatim in the cited clause, otherwise the quote is dropped.
  2. cross_check_policy  - independently re-reads clause text into the same schema the regex parser filled;
                           disagreements are surfaced at load time (a policy-parse regression detector).
  3. answer              - officer chat grounded on ONE claim's documents; every citation must be a page of
                           that claim. Without a model it falls back to extractive retrieval (still grounded).
Residency: point LLM_BASE_URL at an India-region endpoint (Bedrock Mumbai, Azure OpenAI Central India, or a
self-hosted model). LLM_PROVIDER is anthropic, groq, openai (any OpenAI-compatible URL) or none. With LLM_PROVIDER=none nothing leaves the machine and the system still works end to end.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Protocol

import httpx
from rapidfuzz import fuzz

log = logging.getLogger(__name__)


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def cost_inr(self, in_per_mtok: float, out_per_mtok: float) -> float:
        return self.input_tokens / 1e6 * in_per_mtok + self.output_tokens / 1e6 * out_per_mtok


# Current Claude models think before they answer, and that thinking counts towards max_tokens. These are ceilings with room
# for it, not reply lengths: the prompts keep replies short and only tokens actually produced are billed.
REPLY_TOKENS = 4000
LABEL_TOKENS = 1024


class IncompleteReply(RuntimeError):
    """The model answered, but not usably: cut off, declined or empty. Carries the usage because the call is still billed."""

    def __init__(self, why: str, usage: Usage):
        super().__init__(f"incomplete model reply ({why})")
        self.usage = usage


class LLM(Protocol):
    name: str
    inr_per_mtok: tuple[float, float]      # price of input, output tokens
    context_chars: int                     # most document text to send in one chat question
    startup_check: bool                    # spend a call per policy at start-up on cross_check_policy

    def complete(self, system: str, user: str, max_tokens: int = 600) -> tuple[str, Usage]: ...


class NoLLM:
    name = "none"
    inr_per_mtok = (0.0, 0.0)
    context_chars = 0
    startup_check = False

    def complete(self, system: str, user: str, max_tokens: int = 600) -> tuple[str, Usage]:
        raise RuntimeError("LLM not configured")


class AnthropicLLM:
    """Messages API. Works against api.anthropic.com or any compatible gateway in an India region.
    Sends effort=low, so LLM_MODEL must support the effort setting (Claude Haiku 4.5 and Sonnet 4.5 reject it)."""

    name = "anthropic"
    inr_per_mtok = (250.0, 1250.0)
    context_chars = 1_000_000
    startup_check = True

    def __init__(self, model: str, api_key: str, base_url: str = "https://api.anthropic.com", timeout: float = 30.0):
        self.model, self.key, self.url = model, api_key, base_url.rstrip("/")
        self.http = httpx.Client(timeout=timeout)

    def complete(self, system: str, user: str, max_tokens: int = 600) -> tuple[str, Usage]:
        r = self.http.post(f"{self.url}/v1/messages", headers={"x-api-key": self.key, "anthropic-version": "2023-06-01"},
                           json={"model": self.model, "max_tokens": max_tokens, "system": system,
                                 "output_config": {"effort": "low"},
                                 "messages": [{"role": "user", "content": user}]})
        r.raise_for_status()
        d = r.json()
        text = "".join(b["text"] for b in d.get("content", []) if b.get("type") == "text")
        u = d.get("usage", {})
        usage = Usage(u.get("input_tokens", 0), u.get("output_tokens", 0))
        stop = d.get("stop_reason")
        if stop in ("max_tokens", "model_context_window_exceeded", "refusal"):
            raise IncompleteReply(stop, usage)
        if not text.strip():
            raise IncompleteReply("empty", usage)
        return text, usage


GROQ_URL, GROQ_MODEL = "https://api.groq.com/openai/v1", "openai/gpt-oss-120b"


class OpenAICompatLLM:
    """Chat Completions API: Groq, or any service with the same format (LLM_PROVIDER=openai + LLM_BASE_URL + LLM_MODEL).
    Sized for Groq's free tier (10 calls and 8,000 tokens a minute, 100 calls a day in Dec 2026): shorter prompts and replies,
    no start-up check, and after a 429 no more calls until the provider says so. Priced at zero, so a paid plan is under-counted."""

    inr_per_mtok = (0.0, 0.0)
    context_chars = 12_000
    startup_check = False
    max_reply = 2500

    def __init__(self, name: str, model: str, api_key: str, base_url: str, timeout: float = 30.0):
        self.name, self.model, self.key, self.url = name, model, api_key, base_url.rstrip("/")
        self.http = httpx.Client(timeout=timeout)
        self.blocked_until = 0.0

    def complete(self, system: str, user: str, max_tokens: int = 600) -> tuple[str, Usage]:
        wait = self.blocked_until - time.monotonic()
        if wait > 0:
            raise RuntimeError(f"{self.name} rate limit reached; next call in {wait:.0f} s")
        body = {"model": self.model, "max_completion_tokens": min(max_tokens, self.max_reply),
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if "gpt-oss" in self.model:
            body["reasoning_effort"] = "low"
        r = self.http.post(f"{self.url}/chat/completions", headers={"Authorization": f"Bearer {self.key}"}, json=body)
        if r.status_code == 429:
            try:
                pause = float(r.headers.get("retry-after", 60))
            except ValueError:
                pause = 60.0
            self.blocked_until = time.monotonic() + pause
        r.raise_for_status()
        d = r.json()
        u = d.get("usage") or {}
        usage = Usage(u.get("prompt_tokens", 0), u.get("completion_tokens", 0))
        choice = (d.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        if choice.get("finish_reason") in ("length", "content_filter"):
            raise IncompleteReply(choice["finish_reason"], usage)
        if not text.strip():
            raise IncompleteReply("empty", usage)
        return text, usage


def make_llm(settings) -> LLM:
    provider, key = settings.llm_provider, settings.llm_api_key
    if (provider == "groq" and key.startswith("sk-ant-")) or (provider == "anthropic" and key.startswith("gsk_")):
        log.warning("LLM_API_KEY belongs to a different provider than LLM_PROVIDER=%s; running without a model", provider)
        return NoLLM()                                                   # never send one company's key to another
    if provider == "groq" and key:
        return OpenAICompatLLM("groq", settings.llm_model or GROQ_MODEL, key, settings.llm_base_url or GROQ_URL)
    if provider == "openai" and key and settings.llm_model and settings.llm_base_url:
        return OpenAICompatLLM("openai", settings.llm_model, key, settings.llm_base_url)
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


def explain_lines(llm: LLM, lines: list[dict], clause_texts: dict[str, str]) -> tuple[list[dict], Usage]:
    """One {"text", "quotes", "assisted"} per line, in order. The whole claim is one model call (free tiers allow few calls a
    minute). A line the model skips, or a failed call, keeps the rules engine's own reason."""
    out = [{"text": template_reason(ln), "quotes": [clause_texts[c] for c in ln["clauses"] if c in clause_texts][:2], "assisted": False}
           for ln in lines]
    todo = [n for n, ln in enumerate(lines) if ln["clauses"]]
    if isinstance(llm, NoLLM) or not todo:
        return out, Usage()
    ids = sorted({c for n in todo for c in lines[n]["clauses"]})
    system = ("You explain insurance claim lines to a claims officer, one or two sentences per line. The payable amounts are already "
              "fixed by a rules engine: do NOT recalculate or change them. Reply with JSON only: "
              "{\"lines\": [{\"n\": int, \"explanation\": str, \"quotes\": [str]}]}, one entry for every line number given, "
              "where every quote is copied verbatim from that line's clauses.")
    user = "Clauses:\n" + "\n".join(f"Clause {c}: {clause_texts.get(c, '')}" for c in ids) + "\n\nLines:\n" + "\n".join(
        f"{n}. {lines[n]['label']} billed {lines[n]['billed']} payable {lines[n]['payable']}. "
        f"Clauses {', '.join(lines[n]['clauses'])}. Engine reason: {lines[n]['reason']}" for n in todo)
    usage = Usage()
    try:
        text, usage = llm.complete(system, user, REPLY_TOKENS)
        for item in json.loads(re.search(r"\{[\s\S]*\}", text).group(0))["lines"]:
            n, said = item.get("n"), str(item.get("explanation") or "").strip()
            if n in todo and said:
                src = "\n".join(clause_texts.get(c, "") for c in lines[n]["clauses"])
                out[n] = {"text": said[:600], "quotes": verified_quotes([str(q) for q in item.get("quotes") or []], src), "assisted": True}
    except Exception as e:
        usage = e.usage if isinstance(e, IncompleteReply) else usage
        log.warning("line explanations: using the engine's reasons, model call failed: %s", e)
    return out, usage


def cross_check_policy(llm: LLM, policy) -> list[str]:
    """Ask the model to read the numeric parameters of a policy from the clause text and report differences with the
    parsed values. Returns a list of human-readable discrepancies (empty = agree / no LLM)."""
    if isinstance(llm, NoLLM):
        return []
    system = "Extract parameters from insurance policy clauses. Reply with JSON only."
    user = (f"Clauses:\n4.1 {policy.clauses.get('4.1')}\n4.3 {policy.clauses.get('4.3')}\n6.1 {policy.clauses.get('6.1')}\n"
            'Return {"normal_room_inr_per_day": number|null, "normal_room_pct_si": number|null, "cataract_sublimit_inr": number|null, "copay_pct": number, "copay_min_age": number|null}')
    try:
        text, _ = llm.complete(system, user, REPLY_TOKENS)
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
def extractive_answer(question: str, pages: list[dict], usage: Usage) -> dict:
    """The built-in answer: the document lines that best match the question, word for word."""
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
    return {"answer": text, "citations": [h["page"] for h in hits], "grounded": True, "mode": "extractive", "usage": usage}


def answer(llm: LLM, question: str, claim_ctx: dict) -> dict:
    """claim_ctx: {"pages": [{"page": n, "type": str, "text": str}], "fields": {...}, "ledger": [...]}
    Uses the built-in answer when there is no model, or when the call fails or its reply is incomplete."""
    pages = claim_ctx["pages"]
    if isinstance(llm, NoLLM):
        return extractive_answer(question, pages, Usage())
    # Best-matching pages first until the provider's limit is reached; the model is told which pages it did not get.
    words = set(re.findall(r"[a-z]{3,}", question.lower()))
    chosen, room = {}, llm.context_chars
    for p in sorted(pages, key=lambda p: -len(words & set(re.findall(r"[a-z]{3,}", p["text"].lower())))):
        block = f"[page {p['page']} - {p['type']}]\n{p['text'][:2500]}"
        if len(block) <= room:
            chosen[p["page"]] = block
            room -= len(block)
    ctx = "\n\n".join(chosen[n] for n in sorted(chosen))
    left_out = [str(p["page"]) for p in pages if p["page"] not in chosen]
    if left_out:
        ctx += f"\n\n(Not shown for length: pages {', '.join(left_out)}. If the answer is not above, say it may be on those pages.)"
    system = ("Answer the claims officer's question using ONLY the claim documents below. Cite page numbers like [p.2]. "
              "If the documents do not say, answer that they do not. Never invent amounts.")
    user = f"{ctx}\n\nExtracted fields: {json.dumps(claim_ctx.get('fields', {}), default=str)}\n\nQuestion: {question}"
    try:
        text, usage = llm.complete(system, user, REPLY_TOKENS)
    except Exception as e:
        log.warning("officer chat: using the built-in answer, model call failed: %s", e)
        return extractive_answer(question, pages, e.usage if isinstance(e, IncompleteReply) else Usage())
    cited = sorted({int(n) for n in re.findall(r"\[p\.(\d+)\]", text)})
    valid = {p["page"] for p in pages}
    bad = [c for c in cited if c not in valid]
    if bad:
        text = re.sub(r"\[p\.(%s)\]" % "|".join(map(str, bad)), "", text)
    return {"answer": text, "citations": [c for c in cited if c in valid], "grounded": not bad, "mode": "llm", "usage": usage}
