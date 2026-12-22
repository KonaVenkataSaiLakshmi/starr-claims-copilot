"""Policy wordings -> numbered clauses + typed rule parameters.

The PDFs are the source of truth. We (1) split the text into numbered clauses so every decision
can quote the exact words it relied on, and (2) read the numeric parameters (room-rent limits,
co-pay, sub-limits, waiting periods) out of those clauses. If an LLM provider is configured, it
independently re-reads each clause into the same schema and any disagreement is raised at load
time (see app.llm.cross_check_policy) - the LLM interprets text, it never computes money.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

PLAN_KEYS = {"smart": "Starr Smart Health", "family": "Starr Family Floater", "senior": "Starr Senior Care"}


@dataclass
class RoomLimit:
    normal_per_day: Decimal | None = None      # absolute INR
    icu_per_day: Decimal | None = None
    normal_pct_si: Decimal | None = None       # percent of sum insured
    icu_pct_si: Decimal | None = None

    def limits(self, sum_insured: Decimal) -> tuple[Decimal, Decimal]:
        n = self.normal_per_day if self.normal_per_day is not None else sum_insured * (self.normal_pct_si or 0) / 100
        i = self.icu_per_day if self.icu_per_day is not None else sum_insured * (self.icu_pct_si or 0) / 100
        return n, i


@dataclass
class Policy:
    plan: str
    title: str
    uin: str
    clauses: dict[str, str]
    room: RoomLimit
    cataract_sublimit: Decimal
    copay_pct: Decimal                  # headline co-pay (0 if none)
    copay_min_age: int | None           # None = applies to everyone
    initial_wait_days: int
    specific_wait_months: int
    specific_wait_conditions: list[str]
    non_payables: list[str]
    clause_pages: dict[str, int] = field(default_factory=dict)

    def cite(self, clause: str) -> dict:
        return {"clause": clause, "policy": self.title, "text": self.clauses.get(clause, ""),
                "page": self.clause_pages.get(clause, 1)}


def _money(s: str) -> Decimal:
    return Decimal(s.replace(",", ""))


def split_clauses(text: str) -> dict[str, str]:
    """'4.1 Room rent limit. ...' -> {'4.1': 'Room rent limit. ...'}. Sub-clause numbers are
    detected by a number that follows the previous one (so '30 days' is not a clause)."""
    flat = re.sub(r"\s+", " ", text)
    marks = [(m.start(), m.group(1)) for m in re.finditer(r"(?<![\w.])(\d{1,2}\.\d{1,2})\s+(?=[A-Z])", flat)]
    clauses: dict[str, str] = {}
    for i, (pos, num) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(flat)
        clauses[num] = flat[pos + len(num):end].strip()
    return clauses


def _policy_text(pdf: Path) -> str:
    """Wording text: the `<name>.txt` extracted from the PDF with `pdftotext -layout` (committed beside it, so hosts without
    poppler, e.g. Vercel, load identical text); else run pdftotext; else pypdfium2 as a last resort."""
    txt = pdf.with_suffix(".txt")
    if txt.exists() and txt.stat().st_mtime >= pdf.stat().st_mtime - 5:
        return txt.read_text()
    if shutil.which("pdftotext"):
        return subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True, check=True).stdout
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(str(pdf))
    try:
        return "\n".join(doc[i].get_textpage().get_text_range() for i in range(len(doc)))
    finally:
        doc.close()


def parse_policy(pdf: Path) -> Policy:
    text = _policy_text(pdf)
    title = next(ln.strip() for ln in text.splitlines() if ln.strip())
    title = re.sub(r":\s*Policy Wording", "", title).strip()
    plan = next((k for k, v in PLAN_KEYS.items() if v.lower() in title.lower()), re.sub(r"\W+", "_", title.lower()))
    uin = (re.search(r"UIN\s+(\S+)", text) or [None, ""])[1]
    cl = split_clauses(text)

    c41 = cl.get("4.1", "")
    room = RoomLimit()
    m = re.search(r"INR\s*([\d,]+)\s*per day for a normal room and INR\s*([\d,]+)\s*per day for ICU", c41)
    if m:
        room.normal_per_day, room.icu_per_day = _money(m.group(1)), _money(m.group(2))
    m = re.search(r"([\d.]+)%\s*of the sum insured per day for a normal room and\s*([\d.]+)%", c41)
    if m:
        room.normal_pct_si, room.icu_pct_si = Decimal(m.group(1)), Decimal(m.group(2))

    m = re.search(r"INR\s*([\d,]+)\s*per eye", cl.get("4.3", ""))
    cat = _money(m.group(1)) if m else Decimal(0)

    c61 = cl.get("6.1", "")
    copay, min_age = Decimal(0), None
    m = re.search(r"co-payment of\s*(\d+)%", c61)
    if m:
        copay = Decimal(m.group(1))
        a = re.search(r"aged\s*(\d+)\s*or above", c61)
        min_age = int(a.group(1)) if a else None

    m = re.search(r"within\s*(\d+)\s*days", cl.get("3.1", ""))
    wait_days = int(m.group(1)) if m else 30
    c32 = cl.get("3.2", "")
    m = re.search(r"after\s*(\d+)\s*months", c32)
    wait_months = int(m.group(1)) if m else 24
    m = re.search(r"Treatment of (.+?) is payable only", c32)
    conds = [c.strip() for c in re.split(r",| and ", m.group(1)) if c.strip()] if m else []

    m = re.search(r"are not payable:\s*(.+?)\.", cl.get("5.1", ""))
    nonpay = [c.strip() for c in m.group(1).split(",")] if m else []

    pol = Policy(plan, title, uin, cl, room, cat, copay, min_age, wait_days, wait_months, conds, nonpay)
    return pol


def load_policies(directory: Path) -> dict[str, Policy]:
    out: dict[str, Policy] = {}
    for pdf in sorted(directory.glob("*.pdf")):
        p = parse_policy(pdf)
        out[p.plan] = p
    return out


def plan_key(plan_text: str | None) -> str | None:
    if not plan_text:
        return None
    t = plan_text.lower()
    for k in PLAN_KEYS:
        if k in t:
            return k
    return None
