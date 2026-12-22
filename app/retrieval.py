"""Entity retrieval shared by the officer assistant: turn free text into the claims it is about, with the reason and a score.

Order of evidence (most to least certain), stopping at the first that finds something:
  1. a claim id                      -> that claim
  2. a policy number (STH2400074)    -> every claim filed under it (indexed)
  3. a patient name, exact / prefix  -> index range scan on lower(patient)
  4. a patient name with typos       -> fuzzy match against recent distinct patient names (token-set + partial ratio), then step 3 on the winners
Never scans claim bodies. Ambiguity is returned, not guessed.
"""
from __future__ import annotations

import re

from rapidfuzz import fuzz, process

POLICY = re.compile(r"\b([A-Za-z]{3})[\s-]?(\d{7})\b")


def policies_in(text: str) -> list[str]:
    return [(a + b).upper() for a, b in POLICY.findall(text or "")]


def fuzzy_names(repo, cand: str, limit: int = 5, cutoff: float = 86) -> list[tuple[str, float]]:
    """Closest patient names to `cand` (handles 'Lalita Bhat' for 'Lalitha Bhatt', swapped or partial names)."""
    names = repo.patient_names()
    if not names or len(cand) < 4:
        return []
    out = process.extract(cand.lower(), names, scorer=fuzz.WRatio, limit=limit, score_cutoff=cutoff)
    return [(n, float(sc)) for n, sc, _ in out]
