"""Hindi (Devanagari) support for the extraction path.

Scope, stated plainly:
  * PRINTED Devanagari forms (discharge summaries, bills, prescriptions) are read with Tesseract `eng+hin` and mapped
    onto the same fields as English documents: the Hindi labels are rewritten to the canonical English labels the
    parsers already understand, digits are normalised, diagnoses are mapped through a fixed dictionary and names are
    transliterated to Latin (flagged as transliterated, so a person confirms them).
  * HANDWRITTEN Hindi is best-effort. Tesseract is weak on it, so such pages come back with low confidence and the
    claim is never fast-tracked: it always goes to an officer with the page highlighted. We do not guess.
  * Nothing here decides money. Amounts are still checked against the printed total like any other bill.
"""
from __future__ import annotations

import dataclasses
import re

from rapidfuzz import fuzz

from .ocr import OcrLine

DEV = re.compile(r"[\u0900-\u097F]")
_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

# label (Hindi) -> canonical English label used by the English parsers. Order matters: first fuzzy match above threshold wins.
LABELS: list[tuple[str, str]] = [
    ("डिस्चार्ज सारांश", "DISCHARGE SUMMARY"), ("छुट्टी सारांश", "DISCHARGE SUMMARY"), ("डिस्चार्ज समरी", "DISCHARGE SUMMARY"),
    ("अंतिम बिल", "FINAL BILL"), ("अन्तिम बिल", "FINAL BILL"), ("चालान", "INVOICE"),
    ("विवरण", "Particulars"), ("राशि (रु)", "Amount (Rs)"),
    ("रोगी का नाम", "Name"), ("मरीज का नाम", "Name"), ("मरीज़ का नाम", "Name"), ("पेशेंट का नाम", "Name"), ("नाम", "Name"),
    ("भर्ती की तारीख", "Date of admission"), ("भर्ती तिथि", "Date of admission"), ("प्रवेश की तारीख", "Date of admission"),
    ("छुट्टी की तारीख", "Date of discharge"), ("डिस्चार्ज की तारीख", "Date of discharge"), ("छुट्टी तिथि", "Date of discharge"),
    ("निदान", "Diagnosis"), ("रोग निदान", "Diagnosis"), ("प्रक्रिया", "Procedure"), ("उपचार करने वाले डॉक्टर", "Treating doctor"),
    ("आयु", "Age"), ("उम्र", "Age"), ("लिंग", "Sex"), ("बिल संख्या", "Bill No"), ("बिल दिनांक", "Bill Date"),
    ("पॉलिसी संख्या", "Policy No"), ("पॉलिसी नंबर", "Policy No"),
    ("कुल राशि", "TOTAL"), ("कुल योग", "TOTAL"), ("कुल", "TOTAL"),
    ("कमरा किराया", "Room rent"), ("नर्सिंग शुल्क", "Nursing charges"), ("डॉक्टर विज़िट शुल्क", "Doctor visit charges"),
    ("सर्जन शुल्क", "Surgeon fees"), ("एनेस्थेटिस्ट शुल्क", "Anaesthetist fees"), ("ओटी शुल्क", "OT charges"),
    ("ऑपरेशन थिएटर शुल्क", "OT charges"), ("इम्प्लांट", "Implants"), ("दवाइयाँ", "Pharmacy"), ("दवाइयां", "Pharmacy"),
    ("फार्मेसी", "Pharmacy"), ("जाँच", "Diagnostics"), ("जांच", "Diagnostics"), ("डायग्नोस्टिक्स", "Diagnostics"),
    ("उपभोग्य सामग्री", "Consumables"), ("एडमिशन किट", "Admission kit"), ("प्रसाधन सामग्री", "Toiletries"),
    ("अटेंडेंट शुल्क", "Attendant charges"), ("दस्तावेज़ शुल्क", "Documentation charges"), ("दस्ताने", "Gloves"),
    ("टेलीफोन शुल्क", "Telephone charges"), ("कॉस्मेटिक शुल्क", "Cosmetic charges"),
]
DIAGNOSES = {
    "डेंगू बुखार": "Dengue fever", "डेंगू": "Dengue fever", "निमोनिया": "Pneumonia", "टाइफाइड बुखार": "Typhoid fever",
    "टाइफाइड": "Typhoid fever", "तीव्र अपेंडिसाइटिस": "Acute appendicitis", "अपेंडिसाइटिस": "Appendicitis", "मोतियाबिंद": "Cataract",
    "गुर्दे की पथरी": "Kidney stones", "पथरी": "Kidney stones", "हर्निया": "Inguinal hernia", "घुटना प्रत्यारोपण": "Knee replacement",
    "मलेरिया": "Malaria", "गैस्ट्रोएंटेराइटिस": "Gastroenteritis", "वायरल बुखार": "Viral fever", "चिकनगुनिया": "Chikungunya",
    "कूल्हे की हड्डी का फ्रैक्चर": "Fracture of femur", "कलाई की हड्डी का फ्रैक्चर": "Fracture of radius",
}
RX = "Rx"


def devanagari_count(text: str) -> int:
    return len(DEV.findall(text))


def hindi_lines(lines: list[OcrLine], min_conf: float = 60) -> int:
    """Lines that are predominantly Devanagari. English print that the Hindi model decorates with stray marks at line ends
    ('Sex: M है') has a few Devanagari characters per line but is not Hindi, so it does not count."""
    n = 0
    for ln in lines:
        if ln.conf < min_conf:
            continue
        dev = devanagari_count(ln.text)
        letters = len(re.findall(r"[A-Za-z\u0900-\u097F]", ln.text))
        if dev >= 4 and letters and dev / letters >= 0.5:
            n += 1
    return n


def is_hindi_page(lines: list[OcrLine]) -> bool:
    return hindi_lines(lines) >= 3


def digits(s: str) -> str:
    return s.translate(_DIGITS)


def _norm(s: str) -> str:
    return re.sub(r"[\s:;.\-_|]+", "", s)


def map_label(label: str) -> str | None:
    key = _norm(label)
    if not key:
        return None
    best, score = None, 0.0
    for hi, en in LABELS:
        sc = fuzz.ratio(key, _norm(hi))
        if sc > score:
            best, score = en, sc
    return best if score >= 82 else None


def diagnosis_en(text: str) -> str | None:
    t = text.strip(" :-.")
    best, score = None, 0.0
    for hi, en in DIAGNOSES.items():
        sc = fuzz.ratio(_norm(t), _norm(hi))
        if sc > score:
            best, score = en, sc
    return best if score >= 80 else None


def transliterate(name: str) -> str:
    """Devanagari -> plain Latin (e.g. 'अनीता जोशी' -> 'Anita Joshi'). Approximate on purpose: it is shown as transliterated."""
    from indic_transliteration import sanscript
    out = sanscript.transliterate(name, sanscript.DEVANAGARI, sanscript.ITRANS).lower()
    out = out.replace("~n", "n").replace(".n", "n").replace(".m", "m").replace("aa", "a").replace("ii", "i").replace("uu", "u")
    out = re.sub(r"[^a-z .'-]", "", out)
    return " ".join(w.capitalize() for w in out.split())


def canonicalise(lines: list[OcrLine]) -> list[OcrLine]:
    """Rewrite Hindi labels to the English labels the parsers know; keep each line's box so highlights stay on the page."""
    out: list[OcrLine] = []
    for ln in lines:
        text = digits(ln.text)
        if not DEV.search(text):
            out.append(dataclasses.replace(ln, text=text))
            continue
        m = re.match(r"^(\W*)([^:;\d]*?)\s*([:;]|(?=\d)|$)\s*(.*)$", text)
        label, rest = (m.group(2), m.group(4)) if m else (text, "")
        eng = map_label(label)
        if eng is None:                                                       # unknown Devanagari line: keep it readable (approximate)
            out.append(dataclasses.replace(ln, text=transliterate(text) or text))
            continue
        if eng in ("DISCHARGE SUMMARY", "FINAL BILL", "INVOICE", "Particulars", "Amount (Rs)"):
            out.append(dataclasses.replace(ln, text=eng))
        elif eng == "TOTAL":
            out.append(dataclasses.replace(ln, text=f"TOTAL {rest}".strip()))
        elif eng in ("Name", "Diagnosis"):
            val = rest.strip()
            if eng == "Diagnosis":
                val = diagnosis_en(val) or val
            elif DEV.search(val):
                val = transliterate(val)
            out.append(dataclasses.replace(ln, text=f"{eng}: {val}"))
        elif eng in ("Date of admission", "Date of discharge", "Age", "Sex", "Bill No", "Bill Date", "Policy No", "Procedure", "Treating doctor"):
            out.append(dataclasses.replace(ln, text=f"{eng}: {rest}"))
        else:                                                                 # a bill line item: label + amount
            out.append(dataclasses.replace(ln, text=f"{eng}  {rest}".strip()))
    return out
