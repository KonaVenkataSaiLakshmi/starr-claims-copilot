#!/usr/bin/env python3
"""Stress evals: the same gold claims, made harder, plus planted faults. Answers "does it survive a bad scan?"

  python evals/stress.py --pack /path/to/starr_claims_v1 [--per-kind 4]

Variants (each is scored against the ORIGINAL gold answer, so a perfect system is unaffected by the damage):
  blur        gaussian blur (out-of-focus phone photo)
  rotate      1.5 degree skew with white border (crooked scan)
  jpeg        downscale 0.7x + JPEG quality 25 (compression artefacts)
  noise       additive sensor noise
Planted faults (expected flag + decision `query`):
  duplicate_bill   a gold claim re-submitted under a new id after the original
  total_mismatch   the printed bill total overwritten with a different amount (found via OCR bounding box)
Writes evals/reports/stress.json with per-group pass counts and per-flag caught / missed / false alarms.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("CORE_FALLBACK", "assume_eligible")

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.ocr import ocr_image, render_pages  # noqa: E402
from app.pipeline import Worker, build_context  # noqa: E402

KINDS = ("blur", "rotate", "jpeg", "noise")


def degrade(img: np.ndarray, kind: str) -> np.ndarray:
    if kind == "blur":
        return cv2.GaussianBlur(img, (0, 0), 1.3)
    if kind == "rotate":
        h, w = img.shape[:2]
        m = cv2.getRotationMatrix2D((w / 2, h / 2), 1.5, 1.0)
        return cv2.warpAffine(img, m, (w, h), borderValue=(255, 255, 255))
    if kind == "jpeg":
        small = cv2.resize(img, None, fx=0.7, fy=0.7, interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 25])
        return cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if kind == "noise":
        rng = np.random.default_rng(7)
        return np.clip(img.astype(np.int16) + rng.normal(0, 14, img.shape), 0, 255).astype(np.uint8)
    raise ValueError(kind)


def page_images(files: list[Path], work: Path) -> list[Path]:
    out = []
    for f in files:
        out += render_pages(f, work / "render")
    return out


def write_variant(pages: list[Path], kind: str, dest: Path) -> list[str]:
    dest.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, p in enumerate(pages):
        img = degrade(cv2.imread(str(p)), kind)
        out = dest / f"{i:02d}.jpg"
        cv2.imwrite(str(out), img, [cv2.IMWRITE_JPEG_QUALITY, 92])
        paths.append(str(out))
    return paths


def tamper_total(pages: list[Path], dest: Path, work: Path) -> list[str] | None:
    """Overwrite the printed TOTAL amount on the bill page with a different number."""
    dest.mkdir(parents=True, exist_ok=True)
    paths, done = [], False
    for i, p in enumerate(pages):
        img = cv2.imread(str(p))
        if not done:
            page = ocr_image(p, "eng", work / "ocr_cache")
            for ln in page.lines:
                if re.match(r"^\W*TOTAL\b", ln.text, re.I) and re.search(r"\d", ln.text):
                    x0 = ln.left + int(ln.width * 0.62)
                    cv2.rectangle(img, (x0, ln.top - 3), (ln.left + ln.width + 6, ln.top + ln.height + 3), (255, 255, 255), -1)
                    cv2.putText(img, "99,999.00", (x0 + 4, ln.top + ln.height - 4), cv2.FONT_HERSHEY_SIMPLEX,
                                max(0.6, ln.height / 28), (20, 20, 20), 2, cv2.LINE_AA)
                    done = True
                    break
        out = dest / f"{i:02d}.jpg"
        cv2.imwrite(str(out), img, [cv2.IMWRITE_JPEG_QUALITY, 95])
        paths.append(str(out))
    return paths if done else None


def _value_left(img_path: Path, ln, first_token: str) -> tuple[int, int, int] | None:
    """Left edge of the value's first word on this line (label and value sit in separate columns, so a character-count
    estimate lands in the wrong place)."""
    import csv
    import io
    from app.ocr import _run_tesseract
    rows = csv.DictReader(io.StringIO(_run_tesseract(img_path, "eng")), delimiter="\t", quoting=csv.QUOTE_NONE)
    best = None
    for r in rows:
        if r.get("level") == "5" and r["text"].strip() == first_token and abs(int(r["top"]) - ln.top) <= ln.height:
            best = (int(r["left"]) - 6, int(r["top"]), int(r["height"])) if best is None else best
    return best


def tamper_line(pages: list[Path], dest: Path, work: Path, label: str, new_value, page_must: str = r"discharge\s+summary") -> list[str] | None:
    """Rewrite the value of one labelled line on the first page that has it ('Name: X' -> 'Name: Y'), leaving every other
    page untouched. `new_value(old_value, page_lines)` returns the replacement text (or None to skip this page)."""
    dest.mkdir(parents=True, exist_ok=True)
    paths, done = [], False
    for i, p in enumerate(pages):
        img = cv2.imread(str(p))
        if not done:
            page = ocr_image(p, "eng", work / "ocr_cache")
            if not re.search(page_must, page.text, re.I):                    # edit the discharge summary, not a handwritten prescription
                page.lines = []
            for ln in page.lines:
                m = re.match(rf"^(\W*{label}\s*[:;]\s*)(.+)$", ln.text, re.I)
                if not m:
                    continue
                new = new_value(m.group(2).strip(), page.lines)
                if not new:
                    continue
                box = _value_left(p, ln, m.group(2).split()[0])
                if box is None:
                    continue
                x0, y0, hh = box                                           # the value's own word box (pages are skewed)
                cv2.rectangle(img, (x0, y0 - 4), (ln.left + ln.width + 8, y0 + hh + 4), (255, 255, 255), -1)
                cv2.putText(img, new, (x0 + 2, y0 + hh - 2), cv2.FONT_HERSHEY_SIMPLEX, max(0.6, hh / 26), (20, 20, 20), 2, cv2.LINE_AA)
                done = True
                break
        out = dest / f"{i:02d}.jpg"
        cv2.imwrite(str(out), img, [cv2.IMWRITE_JPEG_QUALITY, 95])
        paths.append(str(out))
    return paths if done else None


def _other_name(old: str, _lines) -> str:
    return "Ramesh Kulkarni" if "ramesh" not in old.lower() else "Sunita Verma"


def _age_plus(old: str, _lines):
    m = re.search(r"(\d{1,3})", old)
    return f"{int(m.group(1)) + 27} years" if m else None


def _discharge_before_admission(old: str, lines):
    for ln in lines:
        m = re.search(r"admission\s*[:;]\s*(\d{4})-(\d{2})-(\d{2})", ln.text, re.I)
        if m:
            return f"{int(m.group(1)) - 1}-{m.group(2)}-{m.group(3)}"           # a year before admission
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", required=True, type=Path)
    ap.add_argument("--per-kind", type=int, default=3, help="gold claims per degradation kind")
    ap.add_argument("--out", type=Path, default=ROOT / "evals" / "reports")
    a = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="starr-stress-"))
    os.environ["DATA_DIR"] = str(tmp / "data")
    if (ROOT / "data" / "ocr_cache").exists():
        shutil.copytree(ROOT / "data" / "ocr_cache", tmp / "data" / "ocr_cache", dirs_exist_ok=True)
    ctx = build_context(get_settings())
    worker = Worker(ctx, threads=2)
    worker.start()

    gold = {g["claim_id"]: g for g in json.load(open(a.pack / "gold_set_20.json"))}
    index = {c["claim_id"]: c for c in json.load(open(a.pack / "claims_index.json"))}
    clean = [c for c, g in gold.items() if g["decision"] != "query"]          # clean claims make fair degradation targets
    cases = []                                                               # (case_id, group, source claim, files, expect)
    # disjoint sources per group: a degraded copy of a claim that was also submitted is a *real* duplicate
    for k_i, kind in enumerate(KINDS):
        for j in range(a.per_kind):
            src = clean[k_i * a.per_kind + j]
            pages = page_images([a.pack / "claims" / src / f for f in index[src]["files"]], tmp)
            cases.append((f"S-{kind}-{src}", kind, src, write_variant(pages, kind, tmp / "v" / f"{kind}-{src}"), None))
    dup_src, tam_src = clean[-2:], clean[len(KINDS) * a.per_kind:-2][:3]
    for src in dup_src:
        files = [str(a.pack / "claims" / src / f) for f in index[src]["files"]]
        cases.append((f"S-dup-{src}", "duplicate_bill", src, files, {"flag": "duplicate_bill"}))
    for src in tam_src:
        pages = page_images([a.pack / "claims" / src / f for f in index[src]["files"]], tmp)
        t = tamper_total(pages, tmp / "v" / f"tamper-{src}", tmp)
        if t:
            cases.append((f"S-tamper-{src}", "total_mismatch", src, t, {"flag": "total_mismatch"}))

    # planted name / age / date faults on the discharge summary, one case each per available source (reuse is fine: the
    # expected flag is specific to the fault, and a reused source can only add a duplicate flag, never the wanted one)
    pool = (tam_src + clean[len(KINDS) * a.per_kind:])[:6]
    for n, (label, fn, group, flag) in enumerate([("Name", _other_name, "name_mismatch", "name_age_mismatch"), ("Age", _age_plus, "age_mismatch", "name_age_mismatch"),
                                                  ("Date of discharge", _discharge_before_admission, "impossible_dates", "impossible_dates")]):
        made = 0
        for src in pool[n:] + pool[:n]:
            pages = page_images([a.pack / "claims" / src / f for f in index[src]["files"]], tmp)
            t = tamper_line(pages, tmp / "v" / f"{group}-{src}", tmp, label, fn)
            if t:
                cases.append((f"S-{group}-{src}", group, src, t, {"flag": flag}))
                made += 1
            if made == 2:
                break

    originals = [c for c in cases if c[4] and c[4]["flag"] == "duplicate_bill"]
    for src in {c[2] for c in originals}:                                    # originals first, so the copy is the duplicate
        ctx.repo.enqueue(src, index[src]["policy_number"], [str(a.pack / "claims" / src / f) for f in index[src]["files"]], "stress")
        worker.drain(900)
    for cid, group, src, files, expect in cases:
        ctx.repo.enqueue(cid, index[src]["policy_number"], files, "stress")
        worker.drain(900)
    worker.stop()

    groups = defaultdict(lambda: [0, 0])
    by_flag = defaultdict(lambda: {"caught": 0, "missed": 0, "falseAlarms": 0})
    rows = []
    for cid, group, src, files, expect in cases:
        row = ctx.repo.get_claim(cid)
        res = json.loads(row["result"]) if row["status"] == "ready" else None
        if res is None:
            ok, detail = False, f"status={row['status']}: {row['error']}"
        elif expect:
            ok = expect["flag"] in res["fraud_flags"] and res["decision"] == "query"
            by_flag[expect["flag"]]["caught" if ok else "missed"] += 1
            detail = f"flags={res['fraud_flags']} decision={res['decision']}"
        else:
            g = gold[src]
            f = res["fields"]
            wrong = [k for k in ("patient_name", "admission_date", "discharge_date", "diagnosis") if str(f[k]).lower() != str(g[k]).lower()]
            if round(float(f["total_billed"] or 0)) != round(g["total_billed"]):
                wrong.append("total_billed")
            ok = res["decision"] == g["decision"] and abs(res["payable_amount"] - g["payable_amount"]) <= 1 and not wrong and not res["fraud_flags"]
            for fl in res["fraud_flags"]:
                by_flag[fl]["falseAlarms"] += 1
            detail = f"decision={res['decision']}/{g['decision']} payable={res['payable_amount']}/{g['payable_amount']} wrong={wrong} flags={res['fraud_flags']}"
        groups[group][1] += 1
        groups[group][0] += ok
        rows.append({"case": cid, "group": group, "ok": bool(ok), "detail": detail})
        print(("PASS " if ok else "FAIL ") + cid, "" if ok else detail)
    rep = {"claims": len(cases), "passed": sum(r["ok"] for r in rows), "groups": {k: v for k, v in groups.items()},
           "fraudByFlag": by_flag, "results": rows, "rulesVersion": ctx.cfg["version"]}
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "stress.json").write_text(json.dumps(rep, indent=1))
    print(f"\nstress: {rep['passed']}/{rep['claims']}  groups={rep['groups']}")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
