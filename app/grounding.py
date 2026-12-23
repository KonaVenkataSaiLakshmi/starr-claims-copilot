"""Checks that keep model answers honest, and the retrieval both the model and the built-in answer use.

A model may word an answer, never supply a fact: every number and every proper name it writes must already be in the text
it was given, and a document answer must cite a page. Anything else is thrown away and the built-in answer is used, which
either quotes the documents or says "I don't know" and asks for what is missing.
"""
from __future__ import annotations

import math
import re
from datetime import date

from rapidfuzz import fuzz

STOP = set("""a an the and or of for on in at to is are was were be been being this that these those it its his her their them they he she you your we i me my
what which who whom whose when where why how do does did done has have had can could would should will shall may might please tell show give get find
about from with into by as any all some there here than then also only just more much many claim claims document documents page pages patient patients
say says said mention mentioned know read written name not no yes if so but ok hi hello hey thanks thank""".split())
_NUM = re.compile(r"\d+(?:,\d+)*(?:\.\d+)?")
_CITE = re.compile(r"\[p\.\s*\d+\]|\[page\s+\d+\]", re.I)
_NAME = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")


def words(text: str) -> set[str]:
    """Content words, lightly stemmed so "treated" finds "treating" and "charges" finds "charge"."""
    out = set()
    for w in re.findall(r"[a-z]{3,}", (text or "").lower()):
        if w not in STOP:
            for end in ("ing", "ed", "es", "is", "s"):
                if w.endswith(end) and len(w) - len(end) >= 4:
                    w = w[:-len(end)]
                    break
            out.add(w.rstrip("e") if len(w) > 4 else w)
    return out


def weights(question: str, passages: list[str]) -> dict[str, float]:
    """Rare words in this claim count more than common ones (inverse document frequency)."""
    sets = [words(p) for p in passages]
    n = len(sets) or 1
    return {w: math.log(1 + n / (1 + sum(w in s for s in sets))) for w in words(question)}


def rank(question: str, passages: list[str]) -> list[tuple[float, int]]:
    """(share of the question's weight found in the passage, index), best first. 1.0 = every content word is there."""
    w = weights(question, passages)
    total = sum(w.values())
    if not total:
        return []
    scored = [(sum(v for k, v in w.items() if k in words(p)) / total, i) for i, p in enumerate(passages)]
    return sorted((s for s in scored if s[0] > 0), key=lambda s: (-s[0], s[1]))


def _numbers(text: str) -> set[float]:
    return {float(n.replace(",", "")) for n in _NUM.findall(text or "")}


def has_facts(text: str) -> bool:
    return bool(_NUM.search(text) or _NAME.search(text))


def unsupported(text: str, source: str) -> list[str]:
    """Numbers and proper names in `text` that `source` does not contain."""
    body = re.sub(r"(?m)^\s*\d+[.)]\s", " ", _CITE.sub(" ", text or ""))          # citations and list numbers are not facts
    have = _numbers(source)
    bad = [n for n in _NUM.findall(body) if float(n.replace(",", "")) not in have]
    src = " ".join(source.lower().split())
    return bad + [m for m in _NAME.findall(body) if fuzz.partial_ratio(m.lower(), src) < 85]


_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_DATES = re.compile(r"(?<!\d)(?:(?P<y>\d{4})[-/.](?P<m>\d{1,2})[-/.](?P<d>\d{1,2})|(?P<d2>\d{1,2})[-/.](?P<m2>\d{1,2})[-/.](?P<y2>\d{4})|"
                    r"(?P<d3>\d{1,2})(?:st|nd|rd|th)?[ -](?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[ ,-]+(?P<y3>\d{4}))(?!\d)", re.I)


def only_date(text: str) -> str | None:
    """The date in `text` as YYYY-MM-DD (day first, as printed in India), or None when there is none or more than one."""
    out = set()
    for m in _DATES.finditer(text):
        y, d = m["y"] or m["y2"] or m["y3"], m["d"] or m["d2"] or m["d3"]
        mo = m["m"] or m["m2"] or _MONTHS.index(m["mon"].lower()) + 1
        try:
            out.add(date(int(y), int(mo), int(d)).isoformat())
        except ValueError:
            return None
    return out.pop() if len(out) == 1 else None
