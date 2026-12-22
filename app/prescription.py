"""Prescription reader: turns the OCR text of a prescription page into a structured record for the knowledge base.

Honest by construction: the raw OCR line is always kept next to the parsed fields; every character-level fix (OCR confusions such as
7 -> 1 in a dosing pattern, "Sd" -> "5d") is recorded in `fixes`; a value that cannot be decoded stays None and is shown as unreadable.
No medicine is invented: a line is only attributed to a drug when it fuzzy-matches the formulary below.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict

from rapidfuzz import fuzz, process

# name -> (form, usual strengths). Extend freely; unknown drugs are still listed from their raw line, just without a canonical name.
FORMULARY: dict[str, tuple[str, tuple[str, ...]]] = {
    "Paracetamol": ("Tab", ("500", "650", "1000")),
    "Ibuprofen": ("Tab", ("200", "400", "600")),
    "Pantoprazole": ("Tab", ("20", "40")),
    "Amoxiclav": ("Cap", ("375", "625", "1000")),
    "Lactulose": ("Syp", ("10", "15", "30")),
    "Moxifloxacin eye drops": ("Eye drops", ()),
    "Azithromycin": ("Tab", ("250", "500")),
    "Cefixime": ("Tab", ("100", "200")),
    "Metformin": ("Tab", ("500", "850", "1000")),
    "Amlodipine": ("Tab", ("2.5", "5", "10")),
    "Atorvastatin": ("Tab", ("10", "20", "40")),
    "Omeprazole": ("Cap", ("20", "40")),
    "Ondansetron": ("Tab", ("4", "8")),
    "Diclofenac": ("Tab", ("50", "75")),
    "Cetirizine": ("Tab", ("5", "10")),
    "Ciprofloxacin": ("Tab", ("250", "500")),
    "Doxycycline": ("Cap", ("100",)),
    "Tobramycin eye drops": ("Eye drops", ()),
    "Ofloxacin eye drops": ("Eye drops", ()),
}
_FORMS = {"tab": "Tab", "tob": "Tab", "tat": "Tab", "cap": "Cap", "cop": "Cap", "syp": "Syp", "sup": "Syp", "inj": "Inj", "oint": "Oint"}
_FREQ_SLOT = {"0": "0", "1": "1", "2": "2", "3": "3", "7": "1", "4": "1", "l": "1", "I": "1", "|": "1"}   # OCR often reads 1 as 7, 4, l or |


@dataclass
class Med:
    raw: str
    name: str | None = None
    form: str | None = None
    strength: str | None = None
    frequency: str | None = None          # 1-0-1, SOS, HS, "4 times a day"
    duration: str | None = None           # "5 days", "2 weeks"
    conf: float = 0.0                     # 0..1: how much of the line was read without correction
    fixes: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)


@dataclass
class Rx:
    page: int
    patient: str | None
    date: str | None
    doctor: str | None
    hospital: str | None
    meds: list[Med]
    text: str
    ocr_conf: float

    def asdict(self) -> dict:
        return asdict(self)


def _norm(line: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[|;:]+\s*$", "", line)).strip(" .,:;|")


def _drug(line: str) -> tuple[str | None, float]:
    low = re.sub(r"[^a-z ]", " ", line.lower())
    hit = process.extractOne(low, [k.lower() for k in FORMULARY], scorer=fuzz.partial_ratio, score_cutoff=80)
    if hit:
        return list(FORMULARY)[hit[2]], hit[1]
    # single-word fallback: the longest alphabetic word against drug names (handles 'Lbuprofen', 'Pautoprazcle')
    best, best_s = None, 0.0
    for w in re.findall(r"[a-z]{5,}", low):
        h = process.extractOne(w, [k.lower().split()[0] for k in FORMULARY], scorer=fuzz.ratio, score_cutoff=65)
        if h and h[1] > best_s:
            best, best_s = list(FORMULARY)[h[2]], h[1]
    return best, best_s


def parse_med(line: str) -> Med | None:
    raw = _norm(line)
    body = re.sub(r"^(?:R[xXkK]|[Kk]x|Re|Px|R/)\s+", "", raw)
    name, score = _drug(body)
    first = body.split(" ")[0].lower() if body else ""
    form_hit = _FORMS.get(first[:3]) if first[:3] in _FORMS else None
    if not name and not form_hit:
        return None
    m = Med(raw=raw, name=name)
    fixes, unread = m.fixes, m.unreadable
    canon_form, strengths = FORMULARY.get(name, (None, ()))
    m.form = canon_form or form_hit
    words = [w for w in re.findall(r"[A-Za-z!\[\]]{4,}", body) if w[:3].lower() not in _FORMS or len(w) > 4]
    drugword = next((w for w in words if fuzz.ratio(re.sub(r"[^a-z]", "", w.lower()), name.split()[0].lower()) >= 60), None) if name else None
    if name and drugword and re.sub(r"[^a-z]", "", drugword.lower()) != name.split()[0].lower():
        fixes.append(f"name read as “{drugword}” → {name.split()[0]}")
    if form_hit and canon_form and form_hit != canon_form and canon_form != "Eye drops":
        fixes.append(f"form read as “{first}” → {canon_form}")

    rest = body
    # strength: the first standalone number that is not part of the dosing pattern or duration
    sm = re.search(r"(?<![\d-])(\d{1,4}(?:\.\d)?)\s?(ml|mg|mcg|g)?(?![\d-])(?!\s?(?:times|d\b|days?|wk))", re.sub(r"\b\d?[0-9l7I|?]-[0-9l7I|?]-[0-9l7I|?]\b", " ", rest), re.I)
    if name and strengths:
        if sm and sm[1] in strengths:
            m.strength = sm[1] + ("ml" if canon_form == "Syp" else "mg")
        else:
            unread.append("strength")                # never guess a strength: the raw line stays visible
            if sm:
                unread[-1] = f"strength (read “{sm[1]}”)"
    elif sm and name and canon_form != "Eye drops":
        m.strength = sm[1] + (sm[2] or "")

    # frequency
    fm = re.search(r"(?<![\w-])([0-9lI|?#]|\d)-([0-9lI|?#]|\d)-([0-9lI|?#]|\d)(?![\w-])", body)
    if fm:
        slots = []
        for g in fm.groups():
            s = _FREQ_SLOT.get(g)
            slots.append(s if s is not None else "?")
            if s is not None and s != g:
                fixes.append(f"dosing slot “{g}” → {s}")
        m.frequency = "-".join(slots)
        if "?" in slots:
            unread.append("frequency")
            m.frequency = None
    elif re.search(r"\b[SC]OS\b", body):
        m.frequency = "SOS (when needed)"
        if re.search(r"\bCOS\b", body):
            fixes.append("“COS” → SOS")
    elif re.search(r"\bHS\b", body):
        m.frequency = "HS (at bedtime)"
    else:
        tm = re.search(r"(\S)\s+times", body)
        if tm and tm[1].isdigit():
            m.frequency = f"{tm[1]} times a day"
        elif tm:
            unread.append("frequency")
            if tm[1] in "4¥":                        # eye drops are written "4 times"; ¥ is the usual OCR garble of 4
                m.frequency = "4 times a day"
                unread.remove("frequency")
                fixes.append(f"“{tm[1]} times” → 4 times a day")

    # duration
    dm = re.search(r"x\s*([0-9SsZzOo#?]{1,2})\s?(d|days?)\b", body, re.I)
    wm = re.search(r"x\s*([0-9Zz]{1,2})\s?(wk|wks|w|weeks?)\b", body, re.I)
    if wm:
        n = wm[1].replace("Z", "2").replace("z", "2")
        m.duration = f"{n} week{'s' if n != '1' else ''}"
        if n != wm[1]:
            fixes.append(f"duration “{wm[1]}” → {n}")
    elif dm:
        raw_n = dm[1]
        n = raw_n.translate(str.maketrans({"S": "5", "s": "5", "Z": "2", "z": "2", "O": "0", "o": "0"}))
        if n.isdigit() and 0 < int(n) < 60:
            m.duration = f"{int(n)} days"
            if n != raw_n:
                fixes.append(f"duration “{raw_n}d” → {n} days")
        else:
            unread.append("duration")
    elif re.search(r"\bx\s*[^\w\s]*\s*d\b", body) or re.search(r"x\s*[#?]", body):
        unread.append("duration")

    wanted = [bool(m.name), bool(m.strength) or (name or "").endswith("eye drops"), bool(m.frequency), bool(m.duration) or bool(m.frequency and "SOS" in m.frequency) or "HS" in (m.frequency or "")]
    m.conf = round(sum(wanted) / 4 * max(0.5, 1 - 0.1 * len(fixes)), 2)
    return m


def parse_prescription_page(text: str, page: int, ocr_conf: float, fields: dict | None = None) -> Rx:
    lines = [ln for ln in (_norm(x) for x in (text or "").splitlines()) if ln]
    patient = date = doctor = hospital = None
    meds: list[Med] = []
    header: list[str] = []
    seen_name = False
    for ln in lines:
        if re.match(r"(?i)^\W*name\b", ln):
            seen_name = True
            patient = re.sub(r"(?i)^\W*name\s*[:.-]?\s*", "", ln).strip(" .,:;|—-") or None
            continue
        if re.match(r"(?i)^\W*date\b", ln):
            continue
        if not seen_name:
            header.append(ln)
            continue
        md = parse_med(ln)
        if md:
            meds.append(md)
    for h in header:
        if re.search(r"(?i)\bMBBS\b|\bM\.?S\b", h):
            dm = re.search(r"(?:[DdOo][rt]|[Pp]r|Bra)[.,]?\s*([A-Z]\.\s*[A-Za-z]{3,})", h)
            doctor = f"Dr. {dm[1]}" if dm else re.sub(r"(?i)\s*MBBS.*$", "", h).strip(" .,:;|")
        elif len(h) > 5:
            hospital = re.sub(r"[^\w .&'-]", "", h).strip() or hospital
    f = fields or {}
    if f.get("patient_name"):
        patient = f["patient_name"].get("value", patient) if isinstance(f["patient_name"], dict) else patient
    if f.get("date"):
        date = f["date"].get("value") if isinstance(f["date"], dict) else None
    return Rx(page=page, patient=patient, date=date, doctor=doctor, hospital=hospital, meds=meds, text=text or "", ocr_conf=ocr_conf)
