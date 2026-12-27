"""Claim-level assembly: OCR every file, classify/parse every page, merge into one claim view."""
from __future__ import annotations

import time
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Callable

from rapidfuzz import fuzz, process

from .extract import Ev, LineItem, PageResult, parse_page
from .ocr import OcrPage, ocr_image, render_pages, sha256_file


@dataclass
class ClaimAnalysis:
    claim_id: str
    pages: list[PageResult]
    ocr_pages: list[OcrPage]
    fields: dict[str, dict] = field(default_factory=dict)  # name -> {value, ev}
    bills: list[PageResult] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)
    page_hashes: list[str] = field(default_factory=list)
    page_src: list[tuple[int, int]] = field(default_factory=list)
    name_candidates: list = field(default_factory=list)
    bill_conflicts: list = field(default_factory=list)          # (bill used, another copy of it with a different total)

    @property
    def bill(self) -> PageResult | None:
        return self.bills[0] if self.bills else None

    def by_type(self, t: str) -> list[PageResult]:
        return [p for p in self.pages if p.doc_type == t]


_CONFUSABLE = str.maketrans({"l": "i", "1": "i", "|": "i", "0": "o", "5": "s"})
_WEIGHT = {"bill": 1.0, "discharge": 1.0, "id": 1.0, "other": 0.8, "prescription": 0.5}


def _wkey(w: str) -> str:
    return w.lower().translate(_CONFUSABLE)


# Priors for very common Indian name tokens whose capital I is rendered like a lowercase l in many
# sans-serif fonts ("Iyer" -> "lyer"). Snapping is conservative: only near-exact matches.
_NAME_PRIORS = ["Iyer", "Iyengar", "Menon", "Naidu", "Pillai", "Bhatt", "Joshi", "Rao", "Kulkarni", "Saxena",
                "Reddy", "Sharma", "Gupta", "Nair", "Patel", "Shah", "Singh", "Kumar", "Verma", "Mehta",
                "Desai", "Banerjee", "Chatterjee", "Das", "Ghosh", "Khan", "Malhotra", "Kapoor", "Agarwal"]


def _snap_name_word(w: str) -> str:
    if w in _NAME_PRIORS:
        return w
    if w[:1] in "Ll" and ("I" + w[1:]) in _NAME_PRIORS:
        return "I" + w[1:]
    best = process.extractOne(w, _NAME_PRIORS, scorer=fuzz.ratio)
    return best[0] if best and best[1] >= 90 else w


def vote_name(cands: list[tuple[str, float, Ev | None]]) -> tuple[str, Ev | None]:
    """Consensus patient name across documents, tolerant of OCR slips (l/I, dropped letters).

    Votes word by word (weighted by how reliable the source document type is) so a single noisy
    page cannot change the spelling; handwritten prescriptions count least.
    """
    cands = [(re.sub(r"\s+", " ", n.replace(".", " ")).strip(), w, e) for n, w, e in cands if n.strip()]
    if not cands:
        return "", None
    from collections import defaultdict

    ntok = Counter()
    for n, w, _ in cands:
        ntok[len(n.split())] += w
    n_words = ntok.most_common(1)[0][0]
    pool = [(n.split(), w, e) for n, w, e in cands if len(n.split()) == n_words]
    out: list[str] = []
    for j in range(n_words):
        groups: dict[str, float] = defaultdict(float)
        forms: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for toks, w, _ in pool:
            k = _wkey(toks[j])
            groups[k] += w
            forms[k][toks[j]] += w
        # fuzzy-merge near-identical keys (a dropped/added letter)
        keys = sorted(groups, key=lambda k: -groups[k])
        merged: dict[str, float] = {}
        for k in keys:
            host = next((m for m in merged if fuzz.ratio(m, k) >= 80), None)
            if host:
                merged[host] += groups[k]
                for f, fw in forms[k].items():
                    forms[host][f] += fw
            else:
                merged[k] = groups[k]
        win = max(merged, key=lambda k: merged[k])
        raw = max(forms[win].items(), key=lambda kv: (kv[1], kv[0][:1] == "I", kv[0][:1].isupper()))[0]
        out.append(_snap_name_word(raw[:1].upper() + raw[1:].lower()))
    name = " ".join(out)
    ev = next((e for toks, w, e in pool if " ".join(toks).lower() == name.lower()), pool[0][2])
    return name, ev


def analyze_files(
    claim_id: str,
    files: list[Path],
    work_dir: Path,
    langs: str = "eng",
    dpi: int = 200,
    progress: Callable[[str, int, int], None] | None = None,
    ocr_cache=None,
) -> ClaimAnalysis:
    t0 = time.perf_counter()
    page_imgs: list[Path] = []
    page_src: list[tuple[int, int]] = []                       # (index of source file, 1-based page within it)
    for fi, f in enumerate(files):
        rendered = render_pages(f, work_dir / "pages", dpi)
        page_imgs.extend(rendered)
        page_src.extend((fi, n + 1) for n in range(len(rendered)))
    t_render = time.perf_counter() - t0

    t1 = time.perf_counter()
    ocr_pages: list[OcrPage] = []
    cache = ocr_cache if ocr_cache is not None else work_dir / "ocr_cache"
    from .ocr import ENGINE
    if ENGINE["name"] != "tesseract" and len(page_imgs) > 1:      # a remote engine is I/O bound: read pages in parallel, keep order
        from concurrent.futures import ThreadPoolExecutor
        done = 0
        with ThreadPoolExecutor(max_workers=min(4, len(page_imgs))) as ex:
            futs = [ex.submit(ocr_image, img, langs, cache) for img in page_imgs]
            for f in futs:
                ocr_pages.append(f.result())
                done += 1
                if progress:
                    progress("ocr", done, len(page_imgs))
    else:
        for i, img in enumerate(page_imgs):
            ocr_pages.append(ocr_image(img, langs, cache))
            if progress:
                progress("ocr", i + 1, len(page_imgs))
    t_ocr = time.perf_counter() - t1

    t2 = time.perf_counter()
    results = []
    for i, p in enumerate(ocr_pages):
        results.append(parse_page(p, i))
        if progress:
            progress("extract", i + 1, len(ocr_pages))
    t_extract = time.perf_counter() - t2

    ca = ClaimAnalysis(claim_id, results, ocr_pages)
    ca.timings = {"render_s": round(t_render, 3), "ocr_s": round(t_ocr, 3), "extract_s": round(t_extract, 3)}
    ca.page_hashes = [sha256_file(Path(p.image_path)) for p in ocr_pages]
    ca.page_src = page_src
    _merge(ca)
    return ca


def _same_content(b: PageResult, seen: dict[str, PageResult]) -> str | None:
    """A copy whose bill number could not be read is still the same bill when every line and the total are the same."""
    lines = lambda x: [(i.label, i.amount) for i in x.items]
    return next((k for k, o in seen.items() if b.items and lines(o) == lines(b) and o.printed_total == b.printed_total), None)


def _merge(ca: ClaimAnalysis) -> None:
    bills = ca.by_type("bill")
    seen: dict[str, PageResult] = {}
    for b in bills:  # exact repeats of the same bill inside one claim are one bill
        key = str(b.fields["bill_no"].value) if "bill_no" in b.fields else _same_content(b, seen) or f"page{b.index}"
        old = seen.get(key)
        if old and not (old.total_mismatch or b.total_mismatch) and None not in (old.printed_total, b.printed_total) and abs(old.printed_total - b.printed_total) >= 1:
            ca.bill_conflicts.append((old, b))
        if old is None or len(b.items) > len(old.items):
            seen[key] = b
    ca.bills = list(seen.values())
    bill = ca.bill
    disch = (ca.by_type("discharge") or [None])[0]
    idc = (ca.by_type("id") or [None])[0]

    def put(name: str, value, ev: Ev | None) -> None:
        ca.fields[name] = {"value": value, "ev": ev.asdict() if ev else None}

    names: list[tuple[str, float, Ev | None]] = []
    for p in ca.pages:
        f = p.fields.get("patient_name")
        if f and f.value:
            names.append((str(f.value), _WEIGHT.get(p.doc_type, 0.8), f.ev))
    ca.name_candidates = [(n, ca.pages[0].file if False else "", w) for n, w, _ in names]
    nm, ev = vote_name(names)
    put("patient_name", nm, ev)

    for key in ("admission_date", "discharge_date"):
        src = disch.fields.get(key) if disch else None
        if src is None and bill:
            src = bill.fields.get(key)
        put(key, src.value if src else None, src.ev if src else None)
    # Tampered dates: if the printed discharge precedes admission, the billed room days (= nights stayed on every
    # untampered bill in the pack) give the intended date. Report that, keep the printed value for the fraud check.
    from datetime import timedelta
    from .rules import parse_iso

    ca.fields["printed_discharge_date"] = dict(ca.fields["discharge_date"])
    adm_d, dis_d = parse_iso(ca.fields["admission_date"]["value"]), parse_iso(ca.fields["discharge_date"]["value"])
    days = bill.fields["room_days"].value if bill and "room_days" in bill.fields else None
    if adm_d and dis_d and dis_d < adm_d and days:
        ca.fields["discharge_date"] = {"value": (adm_d + timedelta(days=int(days))).isoformat(),
                                       "ev": ca.fields["discharge_date"]["ev"], "inferred": "admission + billed room days"}
    d = disch.fields.get("diagnosis") if disch else None
    put("diagnosis", d.value if d else None, d.ev if d else None)
    pr = disch.fields.get("procedure") if disch else None
    put("procedure", pr.value if pr else None, pr.ev if pr else None)

    if bill:
        sums = [sum((i.amount for i in b.items), Decimal(0)) for b in ca.bills]                     # the claim is billed for every bill in it, not only the first
        lines_sum = sum(sums, Decimal(0))
        total = sum((s if b.total_mismatch or b.printed_total is None else b.printed_total for b, s in zip(ca.bills, sums)), Decimal(0)).quantize(Decimal("0.01"))
        put("total_billed", total, bill.total_ev)
        put("printed_total", bill.printed_total, bill.total_ev)
        put("lines_sum", lines_sum, None)
    else:
        put("total_billed", None, None)
    pol = (bill.fields.get("policy_number") if bill else None) or (idc.fields.get("policy_number") if idc else None)
    put("policy_number", pol.value if pol else None, pol.ev if pol else None)
