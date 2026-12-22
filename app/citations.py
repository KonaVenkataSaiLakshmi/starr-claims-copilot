"""Citation checker for any answer that quotes documents: every "[file, page N]" or "[page N]" must name a page that exists on the claim.

The assistant today answers only from stored facts and cannot invent a citation. If a language model is ever allowed to write
answers, run them through `verify` and show the warning when it returns problems.
"""
from __future__ import annotations

import re

_CITE = re.compile(r"\[(?:([^\[\],]+),\s*)?page\s+(\d+)\]", re.I)


def verify(answer: str, pages: list[dict], file_names: list[str] | None = None) -> dict:
    """pages: rows with a 'page' key (0-based). Returns {'cited': n, 'unknown': [...], 'ok': bool, 'warning': str|None}."""
    have = {int(p["page"]) + 1 for p in pages}
    names = {n.lower() for n in (file_names or [])}
    bad = []
    cited = 0
    for m in _CITE.finditer(answer or ""):
        cited += 1
        f, n = m.group(1), int(m.group(2))
        if n not in have or (f and names and f.strip().lower() not in names):
            bad.append(m.group(0))
    return {"cited": cited, "unknown": bad, "ok": not bad,
            "warning": None if not bad else "One or more citations do not match a document on this claim: " + ", ".join(bad) + ". Check before relying on them."}
