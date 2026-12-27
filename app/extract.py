"""Page classification and structured extraction from OCR lines.

Deterministic first: the documents are templated, so regex + fuzzy label matching is fast,
free and reproducible. Every extracted value carries evidence (page index + pixel box).
Anything the deterministic path is unsure about is returned in `uncertain` so an optional
LLM extractor (app.llm) can take a second look; it is never the only source of a number.

Bill amounts are validated with the printed total as a checksum: if the lines do not add up,
a second OCR pass over the amount column is tried; only a mismatch that survives both reads
is reported as a real `total_mismatch`.
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from decimal import Decimal

from rapidfuzz import fuzz, process

from .ocr import OcrLine, OcrPage, reocr_variants, reread_bbox

DOC_TYPES = ("bill", "discharge", "prescription", "id", "other")

BILL_LABELS = {
    "room rent": "room_rent",
    "nursing charges": "nursing",
    "doctor visit charges": "doctor_visit",
    "surgeon fees": "surgeon",
    "anaesthetist fees": "anaesthetist",
    "ot charges": "ot",
    "implants": "implants",
    "pharmacy": "pharmacy",
    "diagnostics": "diagnostics",
    "consumables": "consumables",
    "admission kit": "admission_kit",
    "toiletries": "toiletries",
    "attendant charges": "attendant",
    "documentation charges": "documentation",
    "gloves": "gloves",
    "diet charges for attendant": "attendant_diet",
    "telephone charges": "telephone",
    "cosmetic charges": "cosmetic",
}
KNOWN_DIAGNOSES = [
    "Dengue fever", "Pneumonia", "Typhoid fever", "Acute appendicitis", "Cataract", "Kidney stones",
    "Fracture of radius", "Inguinal hernia", "Knee replacement", "Hysterectomy", "Malaria",
    "Gastroenteritis", "Viral fever", "Fracture of femur", "Appendicitis", "Chikungunya",
]
_AMT = re.compile(r"([0-9][0-9,\s]*[.,]\s?[0-9]{2})(?![0-9])")
_DATE = re.compile(r"((?:19|20)\d{2})\s*[-/.~]\s*(\d{2})\s*[-/.~]\s*(\d{2})")


@dataclass
class Ev:
    """Evidence pointer: which page, where on it, what the OCR read."""
    page: int
    bbox: list[int]
    text: str
    conf: float = 0.0                      # OCR confidence of the line this value was read from (0-100)

    def asdict(self) -> dict:
        return {"page": self.page, "bbox": self.bbox, "text": self.text, "conf": round(self.conf, 1)}


@dataclass
class Field:
    value: object
    ev: Ev | None = None
    conf: float = 1.0


@dataclass
class LineItem:
    label: str
    category: str | None
    amount: Decimal
    ev: Ev | None
    alt: Decimal | None = None
    corrected: bool = False


@dataclass
class PageResult:
    index: int
    file: str
    doc_type: str
    type_score: float
    fields: dict[str, Field] = field(default_factory=dict)
    items: list[LineItem] = field(default_factory=list)
    printed_total: Decimal | None = None
    total_mismatch: bool = False
    total_ev: Ev | None = None
    uncertain: list[str] = field(default_factory=list)
    script: str = "latin"


# --------------------------------------------------------------------------- helpers
def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()


def to_decimal(s: str) -> Decimal | None:
    """'1,200.00' / '107, 800.00' / '400, 00' (stray comma for the decimal point) -> Decimal."""
    s = s.strip()
    m = re.match(r"^(.*?)[.,]\s?(\d{2})$", s)
    whole, frac = (m.group(1), m.group(2)) if m else (s, "00")
    whole = re.sub(r"[^0-9]", "", whole)
    if not whole:
        return None
    try:
        return Decimal(f"{whole}.{frac}")
    except Exception:
        return None


def parse_date(s: str) -> str | None:
    s = s.replace("O", "0").replace("o", "0").replace("l", "1").replace("I", "1")
    m = _DATE.search(s)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def _split_kv(text: str) -> tuple[str, str] | None:
    m = re.match(r"^\W*([A-Za-z][A-Za-z/ .]*?)\s*[:;]\s*(.*)$", text)
    if not m:
        return None
    return m.group(1), m.group(2)


def kv_lookup(lines: list[OcrLine], keys: list[str], min_score: int = 80) -> tuple[str, OcrLine] | None:
    for ln in lines:
        kv = _split_kv(ln.text)
        if not kv:
            continue
        k = _norm(kv[0])
        for want in keys:
            if fuzz.ratio(k, _norm(want)) >= min_score:
                return kv[1].strip(), ln
    return None


def clean_name(s: str) -> str:
    s = re.sub(r"[^A-Za-z .'-]", " ", s)
    return re.sub(r"\s+", " ", s).strip(" .'-")


def snap_diagnosis(raw: str) -> str:
    text = re.sub(r"\(.*?\)", "", raw)
    text = re.sub(r"[^A-Za-z ]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    best = process.extractOne(text, KNOWN_DIAGNOSES, scorer=fuzz.ratio)
    if best and best[1] >= 82:
        return best[0]
    return text[:1].upper() + text[1:]


# ----------------------------------------------------------------- classification
def classify(page: OcrPage) -> tuple[str, float]:
    text = page.text
    low = text.lower()

    def has(*phrases: str, thr: int = 82) -> float:
        best = 0.0
        for p in phrases:
            best = max(best, fuzz.partial_ratio(p, low))
        return best

    scores = {
        "bill": max(has("final bill", "invoice"), has("particulars") * 0.9, has("amount (rs)") * 0.9),
        "discharge": max(has("discharge summary"), has("date of admission") * 0.9),
        "id": max(has("starr health insurance"), has("sum insured") * 0.9),
        "prescription": max(
            100.0 if len(re.findall(r"(?im)^\s*\W*R[xXk]\b", text)) >= 1 and has("name:") > 80 else 0.0,
            has("mbbs") * 0.85,
        ),
    }
    # tie-breaks: a discharge summary also mentions "diagnosis"; bills mention "discharged"
    best = max(scores, key=lambda k: scores[k])
    if scores[best] < 80:
        return "other", scores[best]
    return best, scores[best]


# ------------------------------------------------------------------ page parsers
def _ev(page_idx: int, ln: OcrLine, text: str | None = None) -> Ev:
    return Ev(page_idx, ln.bbox, text if text is not None else ln.text, ln.conf)


def _first_line_name(lines: list[OcrLine]) -> tuple[str, OcrLine] | None:
    for ln in lines[:4]:
        t = clean_name(ln.text)
        if len(t) >= 4 and not re.search(r"(?i)dr\.|bill|summary|insurance", t):
            return t, ln
    return None


def parse_bill(page: OcrPage, idx: int, allow_second_pass: bool = True) -> PageResult:
    res = PageResult(idx, page.file, "bill", 100)
    lines = page.lines
    hosp = _first_line_name(lines)
    if hosp:
        res.fields["hospital"] = Field(hosp[0], _ev(idx, hosp[1]))
    for key, names in {
        "bill_no": ["Bill No"], "bill_date": ["Bill Date"], "patient_name": ["Patient"],
        "policy_number": ["Policy No"], "admission_date": ["Admitted"], "discharge_date": ["Discharged"],
    }.items():
        hit = kv_lookup(lines, names)
        if not hit:
            res.uncertain.append(key)
            continue
        val, ln = hit
        if key.endswith("date"):
            d = parse_date(val)
            if not d:
                res.uncertain.append(key)
                continue
            res.fields[key] = Field(d, _ev(idx, ln))
        elif key == "patient_name":
            res.fields[key] = Field(clean_name(val), _ev(idx, ln))
        elif key == "bill_no":
            res.fields[key] = Field(re.sub(r"[^A-Za-z0-9/-]", "", val), _ev(idx, ln))
        elif key == "policy_number":
            v = re.sub(r"[^A-Za-z0-9]", "", val).upper().replace("$", "S")
            res.fields[key] = Field(v, _ev(idx, ln))
    hit = kv_lookup(lines, ["Age / Sex", "Age/Sex"], 70)
    if hit:
        m = re.search(r"(\d{1,3})\s*/?\s*([MFmf])?", hit[0])
        if m:
            res.fields["age"] = Field(int(m.group(1)), _ev(idx, hit[1]))
            if m.group(2):
                res.fields["sex"] = Field(m.group(2).upper(), _ev(idx, hit[1]))
    # room
    hit = kv_lookup(lines, ["Room"], 85)
    if hit:
        val, ln = hit
        rate, days = _room_terms(val)
        res.fields["room_type"] = Field("icu" if re.search(r"icu|intensive", val, re.I) else "normal", _ev(idx, ln))
        if rate:
            res.fields["room_rate"] = Field(rate, _ev(idx, ln))
        if days:
            res.fields["room_days"] = Field(days, _ev(idx, ln))
    # line items between "Particulars" and "TOTAL"
    items, total, item_lines, total_line = _items_from_lines(lines, idx)
    res.items = items
    res.printed_total, res.total_ev = total
    if res.printed_total is not None and res.items:
        _reconcile(page, res, idx, allow_second_pass)
    elif res.printed_total is None:
        res.uncertain.append("printed_total")
    if hit and allow_second_pass:
        _check_room(page, res, hit[1])
    return res


def _room_terms(text: str) -> tuple[Decimal | None, int | None]:
    """'Single room @ Rs 4,000/day x 3' -> (4000, 3)."""
    rate = re.search(r"Rs\.?\s*([0-9][0-9,]*)\s*/\s*day", text, re.I)
    days = re.search(r"[xX×]\.?\s*(\d+)", text)
    return (Decimal(rate.group(1).replace(",", "")) if rate and rate.group(1).replace(",", "") else None), (int(days.group(1)) if days else None)


def _check_room(page: OcrPage, res: PageResult, ln: OcrLine) -> None:
    """Rate x days must give the room rent line. If not, read the room line again, and use a reading only if it does."""
    rent = sum((it.amount for it in res.items if it.category == "room_rent"), Decimal(0))
    rate, days = (res.fields[k].value if k in res.fields else None for k in ("room_rate", "room_days"))
    if not rent or (rate and days and abs(rate * days - rent) < 1):
        return
    for txt in reread_bbox(page, ln.bbox):
        r, d = _room_terms(txt)
        r, d = r or rate, d or days
        if r and d and abs(r * d - rent) < 1:
            res.fields["room_rate"], res.fields["room_days"] = Field(r, _ev(res.index, ln, txt.strip())), Field(d, _ev(res.index, ln, txt.strip()))
            return


def _items_from_lines(lines: list[OcrLine], idx: int):
    start = next((i for i, ln in enumerate(lines) if fuzz.partial_ratio("particulars", ln.text.lower()) > 85), -1)
    items: list[LineItem] = []
    item_lines: list[OcrLine] = []
    total = (None, None)
    total_line = None
    for i in range(start + 1 if start >= 0 else 0, len(lines)):
        ln = lines[i]
        t = ln.text
        if re.match(r"^\W*TOTAL\b", t, re.I) or (fuzz.ratio(_norm(t)[:5], "total") > 80 and _AMT.search(t)):
            m = _AMT.search(t)
            if m:
                total = (to_decimal(m.group(1)), _ev(idx, ln))
                total_line = ln
            break
        m = _AMT.search(t)
        if not m:
            continue
        label_raw = re.sub(r"[^A-Za-z ]", " ", t[: m.start()])
        label_raw = re.sub(r"\s+", " ", label_raw).strip()
        if not label_raw:
            continue
        best = process.extractOne(label_raw.lower(), list(BILL_LABELS), scorer=fuzz.ratio)
        amt = to_decimal(m.group(1))
        if amt is None:
            continue
        if best and best[1] >= 78:
            items.append(LineItem(best[0].title(), BILL_LABELS[best[0]], amt, _ev(idx, ln)))
            item_lines.append(ln)
        elif len(label_raw) >= 4:
            # unknown label with an amount: keep as an uncategorised line (never silently drop money)
            items.append(LineItem(label_raw.title(), None, amt, _ev(idx, ln)))
            item_lines.append(ln)
    return items, total, item_lines, total_line


# Digits Tesseract commonly confuses on these scans (true digit -> what it may be read as, and vice versa)
_CONFUSED = {"0": "986", "9": "0", "8": "036", "6": "085", "5": "63", "3": "85", "1": "7", "7": "1", "4": "9"}


def _digit_hypotheses(amount: Decimal) -> list[Decimal]:
    s = str(int(amount))
    frac = amount - int(amount)
    out: list[Decimal] = []
    for i, ch in enumerate(s):
        for rep in _CONFUSED.get(ch, ""):
            if i == 0 and rep == "0":
                continue
            out.append(Decimal(s[:i] + rep + s[i + 1:]) + frac)
    return out


def _confirm_by_reread(page: OcrPage, res: PageResult, total: Decimal) -> bool:
    """Last resort for a mismatch: look for ONE line where a single-digit confusion would make the lines add up to the
    printed total, then re-read that line from the image. Accepted only if the re-read independently yields the
    repaired value; a genuine tamper (or an unreadable line) therefore stays a mismatch."""
    s = sum((it.amount for it in res.items), Decimal(0))
    cands = [(i, h) for i, it in enumerate(res.items) for h in _digit_hypotheses(it.amount) if s - it.amount + h == total]
    if len({i for i, _ in cands}) != 1:
        return False
    i = cands[0][0]
    it = res.items[i]
    if not it.ev:
        return False
    wanted = {h for j, h in cands if j == i}
    readings = reread_bbox(page, it.ev.bbox, scales=(1.5, 2.0, 3.0, 4.0), right_fraction=0.36, digits_only=True) \
        + reread_bbox(page, it.ev.bbox, scales=(2.0, 3.0), right_fraction=0.36)
    wanted_int = {int(h): h for h in wanted}
    for txt in readings:
        for tok in re.findall(r"\d[\d,]*", txt):           # whole-rupee part; the crop often truncates the paise
            v = int(tok.replace(",", "")) if tok.replace(",", "") else -1
            if v in wanted_int:
                it.alt, it.amount, it.corrected = it.amount, wanted_int[v], True
                return True
    return False


def _reconcile(page: OcrPage, res: PageResult, idx: int, second_pass: bool) -> None:
    """The printed total is a checksum for the lines. Disagreement -> re-read the page with
    different preprocessing; accept a correction only if it makes the lines sum to the total."""
    total = res.printed_total
    s = sum((it.amount for it in res.items), Decimal(0))
    if abs(s - total) < 1:   # stray paise from OCR are not a mismatch
        if s != total:
            if s == s.to_integral_value():
                res.printed_total = s            # lines are whole rupees: the total's ".08" is OCR noise
            elif total == total.to_integral_value():
                for it in res.items:             # total is whole rupees: a line's stray paise is noise
                    it.amount = it.amount.to_integral_value()
                res.printed_total = total if sum((i.amount for i in res.items), Decimal(0)) == total else s
        return
    if second_pass:
        total_alts: set[Decimal] = set()
        for lines in reocr_variants(page):
            alt_items, (alt_total, _), _, _ = _items_from_lines(lines, idx)
            if alt_total is not None:
                total_alts.add(alt_total)
            by_cat: dict[str, Decimal] = {}
            for it in alt_items:
                if it.category and it.category not in by_cat:
                    by_cat[it.category] = it.amount
            for it in res.items:
                v = by_cat.get(it.category or "")
                if v is not None and v != it.amount and it.alt is None:
                    it.alt = v
        candidates_total = [total] + [t for t in total_alts if t != total]
        changed = [i for i, it in enumerate(res.items) if it.alt is not None]
        for r in range(1, min(3, len(changed)) + 1):
            for combo in itertools.combinations(changed, r):
                alt_sum = s - sum(res.items[i].amount for i in combo) + sum(res.items[i].alt for i in combo)
                if alt_sum in candidates_total:
                    for i in combo:
                        res.items[i].amount, res.items[i].alt = res.items[i].alt, res.items[i].amount
                        res.items[i].corrected = True
                    res.printed_total = alt_sum
                    return
        if s in total_alts:
            res.printed_total = s
            return
        if _confirm_by_reread(page, res, total):
            return
    res.total_mismatch = True


def parse_discharge(page: OcrPage, idx: int) -> PageResult:
    res = PageResult(idx, page.file, "discharge", 100)
    lines = page.lines
    hosp = _first_line_name(lines)
    if hosp:
        res.fields["hospital"] = Field(hosp[0], _ev(idx, hosp[1]))
    spec = {
        "patient_name": ["Name"], "admission_date": ["Date of admission"], "discharge_date": ["Date of discharge"],
        "diagnosis": ["Diagnosis"], "procedure": ["Procedure"], "doctor": ["Treating doctor"],
        "age": ["Age"], "sex": ["Sex"],
    }
    for key, names in spec.items():
        hit = kv_lookup(lines, names, 75)
        if not hit:
            res.uncertain.append(key)
            continue
        val, ln = hit
        if key.endswith("date"):
            d = parse_date(val)
            if d:
                res.fields[key] = Field(d, _ev(idx, ln))
            else:
                res.uncertain.append(key)
        elif key == "patient_name":
            res.fields[key] = Field(clean_name(val), _ev(idx, ln))
        elif key == "age":
            m = re.search(r"(\d{1,3})", val)
            if m:
                res.fields[key] = Field(int(m.group(1)), _ev(idx, ln))
        elif key == "diagnosis":
            res.fields[key] = Field(snap_diagnosis(val), _ev(idx, ln), 1.0)
        elif key == "sex":
            m = re.search(r"([MFmf])", val)
            if m:
                res.fields[key] = Field(m.group(1).upper(), _ev(idx, ln))
        else:
            res.fields[key] = Field(val.strip(), _ev(idx, ln))
    proc = res.fields.get("procedure")
    if proc:
        p = str(proc.value)
        res.fields["procedure"] = Field(re.sub(r"\b[1lI]OL\b|\}OL|JOL", "IOL", p), proc.ev)
    return res


def _plausible_sum_insured(text: str) -> Decimal | None:
    m = re.search(r"([0-9][0-9,]*)", text)
    if not m:
        return None
    v = Decimal(m.group(1).replace(",", "") or 0)
    return v if Decimal(50_000) <= v <= Decimal(100_000_000) else None      # a sum insured of Rs 1 is an OCR fragment, not a policy


def parse_id(page: OcrPage, idx: int) -> PageResult:
    res = PageResult(idx, page.file, "id", 100)
    lines = page.lines
    for key, names in {"patient_name": ["Member"], "policy_number": ["Policy No"], "plan": ["Plan"],
                       "dob": ["DOB"], "sum_insured": ["Sum insured"]}.items():
        hit = kv_lookup(lines, names, 75)
        if not hit:
            res.uncertain.append(key)
            continue
        val, ln = hit
        if key == "patient_name":
            res.fields[key] = Field(clean_name(val), _ev(idx, ln))
        elif key == "policy_number":
            res.fields[key] = Field(re.sub(r"[^A-Za-z0-9]", "", val).upper().replace("$", "S"), _ev(idx, ln))
        elif key == "dob":
            d = parse_date(val)
            if d and 1900 <= int(d[:4]) <= 2026:
                res.fields[key] = Field(d, _ev(idx, ln))
            else:
                res.uncertain.append(key)
        elif key == "sum_insured":
            amount = _plausible_sum_insured(val)
            if amount is None:                      # a truncated/garbled read: look again at just this line before trusting it
                for txt in reread_bbox(page, ln.bbox, scales=(2.0, 3.0), psm=7, digits_only=True):
                    amount = _plausible_sum_insured(txt)
                    if amount is not None:
                        break
            if amount is not None:
                res.fields[key] = Field(amount, _ev(idx, ln))
            else:
                res.uncertain.append(key)           # unreadable: the member lookup falls back to the core, else the claim is queried
        elif key == "plan":
            res.fields[key] = Field(re.sub(r"[^A-Za-z ]", "", val).strip(), _ev(idx, ln))
    return res


def parse_prescription(page: OcrPage, idx: int) -> PageResult:
    res = PageResult(idx, page.file, "prescription", 100)
    hit = kv_lookup(page.lines, ["Name"], 75)
    if hit:
        res.fields["patient_name"] = Field(clean_name(hit[0]), _ev(idx, hit[1]))
    hit = kv_lookup(page.lines, ["Date"], 80)
    if hit:
        d = parse_date(hit[0])
        if d:
            res.fields["date"] = Field(d, _ev(idx, hit[1]))
    return res


def parse_page(page: OcrPage, idx: int) -> PageResult:
    from .hindi import canonicalise, is_hindi_page
    hindi = is_hindi_page(page.lines)
    if hindi:                                                           # Hindi labels -> the English labels the parsers know
        import dataclasses
        page = dataclasses.replace(page, lines=canonicalise(page.lines))
    if hindi and classify(page)[0] == "bill":                           # bills label the same facts differently
        import dataclasses
        rel = {"Name": "Patient", "Date of admission": "Admitted", "Date of discharge": "Discharged"}
        page = dataclasses.replace(page, lines=[dataclasses.replace(ln, text=re.sub(r"^(Name|Date of admission|Date of discharge)(?=\s*:)", lambda m: rel[m.group(1)], ln.text)) for ln in page.lines])
    r = _parse_page(page, idx)
    if hindi:
        r.uncertain.append("hindi_page")
        r.script = "hi"
    return r


def _parse_page(page: OcrPage, idx: int) -> PageResult:
    dt, score = classify(page)
    if dt == "bill":
        r = parse_bill(page, idx)
    elif dt == "discharge":
        r = parse_discharge(page, idx)
    elif dt == "id":
        r = parse_id(page, idx)
    elif dt == "prescription":
        r = parse_prescription(page, idx)
    else:
        r = PageResult(idx, page.file, "other", score)
        # lab reports are "other" for routing, but still carry the patient name and collection date
        hit = kv_lookup(page.lines, ["Patient"], 80)
        if hit and re.search(r"(?i)haemoglobin|platelets|wbc|collected", page.text):
            r.fields["patient_name"] = Field(clean_name(re.split(r"(?i)collected|\|", hit[0])[0]), _ev(idx, hit[1]))
            r.type_score = max(score, 90)
    r.type_score = max(r.type_score, score) if r.doc_type == "other" else score
    return r
