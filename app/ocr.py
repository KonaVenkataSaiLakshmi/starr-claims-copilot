"""Page rendering + OCR (Tesseract, local only: no document ever leaves the host).

Every page is rendered to a PNG, OCR'd to word boxes, and grouped into lines that keep
their pixel bounding boxes so downstream fields can link back to a highlight on the page.
Results are cached by content hash, so re-runs and evals are cheap and deterministic.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class OcrLine:
    text: str
    left: int
    top: int
    width: int
    height: int
    conf: float

    @property
    def bbox(self) -> list[int]:
        return [self.left, self.top, self.width, self.height]


@dataclass
class OcrPage:
    file: str
    page_no: int
    image_path: str
    width: int
    height: int
    lines: list[OcrLine]

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)


os.environ.setdefault("OMP_THREAD_LIMIT", "1")      # one thread per page: several pages are read at once, and Tesseract's own threads then slow each other down
ENGINE = {"name": "tesseract", "endpoint": "", "key": "", "api": "2024-11-30", "tps": 1.0}


class Pace:
    """Keeps this process within Azure's limits, which are per second and separate for sending pages (POST) and asking for results
    (GET). The free tier allows one of each. Going over is answered with 429 and a pause, which costs far more than waiting a turn."""

    def __init__(self):
        self.lock, self.free_at = threading.Lock(), {"post": 0.0, "get": 0.0}

    def turn(self, kind: str, sleep) -> None:
        with self.lock:
            now = time.monotonic()
            at = max(now, self.free_at[kind])
            self.free_at[kind] = at + 1.05 / ENGINE["tps"]
        if at > now:
            sleep(at - now)

    def hold(self, kind: str, seconds: float) -> None:
        """Azure said wait: every page waits, not only the one that was told."""
        with self.lock:
            self.free_at[kind] = max(self.free_at[kind], time.monotonic() + seconds)


PACE = Pace()
AZURE_WAIT_S = 150.0                                                  # give up on a page after this long; the queue then retries the claim


def configure(settings) -> None:
    """Select the OCR engine from settings (called when the application context is built)."""
    ENGINE.update(name=settings.ocr_engine, endpoint=settings.azure_di_endpoint, key=settings.azure_di_key, api=settings.azure_di_api_version, tps=max(0.1, settings.azure_di_tps))


def _local_reread() -> bool:
    """Crop-and-reread needs OpenCV + the tesseract binary; with a remote engine the first read stands."""
    if ENGINE["name"] != "tesseract":
        return False
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False
    return bool(shutil.which("tesseract"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def render_pages(src: Path, out_dir: Path, dpi: int = 200) -> list[Path]:
    """PDF -> one PNG per page (pdftoppm); images are copied as PNG-compatible inputs."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = sha256_file(src)[:16]
    if src.suffix.lower() == ".pdf":
        existing = sorted(out_dir.glob(f"{stem}-*.png"))
        if existing:
            return existing
        if shutil.which("pdftoppm"):
            subprocess.run(["pdftoppm", "-r", str(dpi), "-png", str(src), str(out_dir / stem)],
                           check=True, capture_output=True, timeout=120)
            return sorted(out_dir.glob(f"{stem}-*.png"))
        return _pdfium_render(src, out_dir, stem, dpi, None)
    dst = out_dir / f"{stem}-1{src.suffix.lower()}"
    if not dst.exists():
        shutil.copyfile(src, dst)
    return [dst]


def _pdfium_render(src: Path, out_dir: Path, stem: str, dpi: int, only: int | None) -> list[Path]:
    """PDF -> PNG with pypdfium2 (a pure wheel: works where there is no poppler, e.g. Vercel). Names match pdftoppm's."""
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(str(src))
    try:
        n = len(pdf)
        width = max(2, len(str(n)))
        out: list[Path] = []
        for i in range(n):
            if only is not None and i + 1 != only:
                continue
            dst = out_dir / f"{stem}-{str(i + 1).zfill(width)}.png"
            pdf[i].render(scale=dpi / 72).to_pil().convert("RGB").save(dst)
            out.append(dst)
        return out
    finally:
        pdf.close()


def render_one_page(src: Path, page_no: int, out_dir: Path, dpi: int = 200) -> Path:
    """Render a single page (1-based) of `src` as PNG; images are returned as-is. Used for on-demand re-rendering."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() != ".pdf":
        return src
    if not shutil.which("pdftoppm"):
        return _pdfium_render(src, out_dir, f"p{page_no}", dpi, page_no)[0]
    prefix = out_dir / f"p{page_no}"
    subprocess.run(["pdftoppm", "-r", str(dpi), "-f", str(page_no), "-l", str(page_no), "-png", str(src), str(prefix)],
                   check=True, capture_output=True, timeout=120)
    return next(iter(sorted(out_dir.glob(f"p{page_no}-*.png"))))


def _run_tesseract(image: Path, langs: str, psm: int = 6, extra: list[str] | None = None) -> str:
    cmd = ["tesseract", str(image), "stdout", "--psm", str(psm), "-l", langs]
    cmd += extra or []
    cmd += ["tsv"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0:
        raise RuntimeError(f"tesseract failed: {res.stderr[:300]}")
    return res.stdout


def _image_size(image: Path) -> tuple[int, int]:
    from PIL import Image
    try:
        with Image.open(image) as im:
            return im.size
    except Exception as e:
        raise RuntimeError(f"unreadable image {image}") from e


def parse_tsv(tsv: str) -> list[OcrLine]:
    rows = csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE)
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for r in rows:
        if r.get("level") != "5" or not (r.get("text") or "").strip():
            continue
        groups.setdefault((r["block_num"], r["par_num"], r["line_num"]), []).append(r)
    lines: list[OcrLine] = []
    for words in groups.values():
        words.sort(key=lambda r: int(r["left"]))
        left = min(int(w["left"]) for w in words)
        top = min(int(w["top"]) for w in words)
        right = max(int(w["left"]) + int(w["width"]) for w in words)
        bottom = max(int(w["top"]) + int(w["height"]) for w in words)
        conf = sum(float(w["conf"]) for w in words) / len(words)
        lines.append(OcrLine(" ".join(w["text"] for w in words), left, top, right - left, bottom - top, conf))
    lines.sort(key=lambda ln: (ln.top, ln.left))
    return lines


def _hindi_available() -> bool:
    try:
        return "hin" in subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=20).stdout.split()
    except Exception:
        return False


_HIN = {"ok": None}


def _maybe_hindi(image: Path, eng_lines: list[OcrLine]) -> list[OcrLine] | None:
    """Second pass with eng+hin, only for pages whose English read looks poor; accepted only when it finds real Devanagari
    text at decent confidence (so English handwriting is never 'read' as Hindi)."""
    if _HIN["ok"] is None:
        _HIN["ok"] = _hindi_available()
    if not _HIN["ok"]:
        return None
    mean = sum(ln.conf for ln in eng_lines) / len(eng_lines) if eng_lines else 0
    if eng_lines and mean >= 82 and len(eng_lines) >= 6:                        # clean English print: skip the extra pass
        return None
    from .hindi import is_hindi_page
    hi = parse_tsv(_run_tesseract(image, "eng+hin"))
    return hi if is_hindi_page(hi) else None


def _azure_prepare(image: Path) -> tuple[bytes, str]:
    """Bytes for Azure; large scans are re-encoded as JPEG (the free tier accepts 4 MB)."""
    data = image.read_bytes()
    if len(data) <= 3_500_000 and image.suffix.lower() in (".png", ".jpg", ".jpeg", ".tif", ".tiff"):
        return data, "application/octet-stream"
    from PIL import Image
    buf = io.BytesIO()
    with Image.open(image) as im:
        im.convert("RGB").save(buf, "JPEG", quality=85)
    return buf.getvalue(), "application/octet-stream"


def parse_azure(result: dict, img_w: int) -> list[OcrLine]:
    """Azure Document Intelligence `analyzeResult` for one page image -> OcrLine list in image pixels.
    Line confidence is the mean of its words' confidences (0-100, like tesseract)."""
    pages = (result.get("analyzeResult") or result).get("pages") or []
    if not pages:
        return []
    pg = pages[0]
    scale = (img_w / pg["width"]) if pg.get("width") and pg.get("unit") != "pixel" else 1.0
    words = pg.get("words") or []
    out: list[OcrLine] = []
    slopes: list[tuple[float, float]] = []                             # (slope of the top edge, width) of each piece
    for ln in pg.get("lines") or []:
        text = (ln.get("content") or "").strip()
        poly = ln.get("polygon") or []
        if not text or len(poly) < 8:
            continue
        xs, ys = poly[0::2], poly[1::2]
        left, top = int(min(xs) * scale), int(min(ys) * scale)
        sp = (ln.get("spans") or [{}])[0]
        lo, hi = sp.get("offset", 0), sp.get("offset", 0) + sp.get("length", 0)
        confs = [w["confidence"] for w in words if "confidence" in w and lo <= (w.get("span") or {}).get("offset", -1) < hi]
        conf = 100 * (sum(confs) / len(confs)) if confs else 80.0
        out.append(OcrLine(text, left, top, max(1, int((max(xs) - min(xs)) * scale)), max(1, int((max(ys) - min(ys)) * scale)), round(conf, 1)))
        if xs[1] > xs[0]:
            slopes.append(((ys[1] - ys[0]) / (xs[1] - xs[0]), xs[1] - xs[0]))
    return _join_rows(out, _tilt(slopes))


def _tilt(slopes: list[tuple[float, float]]) -> float:
    """Page tilt as a slope: the width-weighted median, so long lines decide and short ones cannot skew it."""
    half, seen = sum(w for _, w in slopes) / 2, 0.0
    for m, w in sorted(slopes):
        seen += w
        if seen >= half:
            return m
    return 0.0


def _join_rows(pieces: list[OcrLine], tilt: float) -> list[OcrLine]:
    """Azure returns a table row or a "Label:   value" pair as separate pieces; the parsers expect whole rows, as tesseract gives.
    Pieces whose centres line up once the page tilt is removed become one line, left to right."""
    def level(p: OcrLine) -> float:
        return p.top + p.height / 2 - tilt * (p.left + p.width / 2)

    def true_height(p: OcrLine) -> float:                              # a tilted piece has a taller box than its text
        return max(1.0, p.height - abs(tilt) * p.width)

    rows: list[list[OcrLine]] = []
    for p in sorted(pieces, key=level):
        if rows and level(p) - level(rows[-1][0]) <= 0.5 * min(true_height(p), true_height(rows[-1][0])):
            rows[-1].append(p)
        else:
            rows.append([p])
    out = []
    for row in rows:
        row.sort(key=lambda p: p.left)
        left, top = min(p.left for p in row), min(p.top for p in row)
        n = sum(len(p.text) for p in row)
        out.append(OcrLine(" ".join(p.text for p in row), left, top, max(p.left + p.width for p in row) - left,
                           max(p.top + p.height for p in row) - top, round(sum(p.conf * len(p.text) for p in row) / n, 1)))
    return out                                                         # already top to bottom


_HTTP = {"client": None}


def _azure_read(image: Path, img_w: int, http=None, sleep=None) -> list[OcrLine]:
    import httpx
    sleep = sleep or time.sleep
    ep, key = ENGINE["endpoint"], ENGINE["key"]
    if not (ep and key):
        raise RuntimeError("OCR_ENGINE=azure needs AZURE_DI_ENDPOINT and AZURE_DI_KEY")
    if http is None:                                                  # one client: later pages reuse its connection
        http = _HTTP["client"] = _HTTP["client"] or httpx.Client(timeout=60)
    url = f"{ep}/documentintelligence/documentModels/prebuilt-read:analyze?api-version={ENGINE['api']}"
    body, ctype = _azure_prepare(image)
    hdr = {"Ocp-Apim-Subscription-Key": key, "Content-Type": ctype}
    waited = 0.0

    def pause(r, kind: str, default: float) -> None:
        nonlocal waited
        try:
            s = float(r.headers.get("retry-after") or default)
        except ValueError:
            s = default
        waited += s
        if waited > AZURE_WAIT_S:
            raise RuntimeError(f"azure OCR busy or its free monthly pages are used up: asked to wait {s:.0f} s. {r.text[:200]}")
        PACE.hold(kind, s)
        sleep(s)

    op, attempt = None, 0
    while op is None:
        PACE.turn("post", sleep)
        r = http.post(url, content=body, headers=hdr)
        if r.status_code == 202:
            op = r.headers.get("operation-location")
            if not op:
                raise RuntimeError("azure OCR accepted the page but gave no address for the result")
        elif r.status_code in (408, 429, 500, 502, 503, 504):
            pause(r, "post", 2.0 ** min(attempt, 4))
            attempt += 1
        else:
            raise RuntimeError(f"azure OCR rejected the page: HTTP {r.status_code} {r.text[:200]}")
    sleep(1.5)                                                        # a page takes a second or two: asking sooner only uses up a turn
    for _ in range(60):
        PACE.turn("get", sleep)
        g = http.get(op, headers={"Ocp-Apim-Subscription-Key": key})
        if g.status_code in (408, 429, 500, 502, 503, 504):
            pause(g, "get", 2.0)
            continue
        j = g.json()
        st = (j.get("status") or "").lower()
        if st == "succeeded":
            return parse_azure(j, img_w)
        if st not in ("running", "notstarted"):
            raise RuntimeError(f"azure OCR failed: {str(j.get('error') or j)[:200]}")
        sleep(2)                                                      # Microsoft asks for no more than one check per page every 2 s
    raise RuntimeError("azure OCR timed out")


def ocr_image(image: Path, langs: str = "eng", cache=None, hindi: bool = True) -> OcrPage:
    """`cache` is a directory Path, or any object with get(key)->str|None and put(key, text) (see app/storage.py)."""
    if isinstance(cache, (str, Path)):
        from .storage import DirCache
        cache = DirCache(Path(cache))
    engine = ENGINE["name"]
    key = f"{sha256_file(image)}-{langs}{'-hi' if hindi else ''}-v3" + ("" if engine == "tesseract" else f"-{engine}-rows")
    hit = cache.get(key) if cache else None
    if hit:
        d = json.loads(hit)
        return OcrPage(d["file"], d["page_no"], str(image), d["width"], d["height"],
                       [OcrLine(**ln) for ln in d["lines"]])
    w, h = _image_size(image)
    if engine == "azure":
        lines = _azure_read(image, w)
    else:
        tsv = _run_tesseract(image, langs)
        lines = parse_tsv(tsv)
        if hindi and langs == "eng":
            lines = _maybe_hindi(image, lines) or lines
    page = OcrPage(image.name, 1, str(image), w, h, lines)
    if cache:
        cache.put(key, json.dumps({"file": page.file, "page_no": 1, "width": w, "height": h,
                                   "lines": [asdict(ln) for ln in lines]}))
    return page


def reocr_variants(page: OcrPage) -> list[list[OcrLine]]:
    """Independent re-reads of a page with different preprocessing (used only when a bill's
    lines do not add up to its printed total). Returns OCR lines per variant."""
    if not _local_reread():
        return []
    import cv2

    img = cv2.imread(page.image_path)
    if img is None:
        return []
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    variants: list[tuple] = []
    up = cv2.resize(gray, None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC)
    den = cv2.medianBlur(up, 3)
    _, bw = cv2.threshold(den, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    variants.append((bw, 6))
    up2 = cv2.resize(gray, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_LANCZOS4)
    variants.append((cv2.GaussianBlur(up2, (3, 3), 0), 4))
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    variants.append((cv2.medianBlur(clahe, 3), 6))
    out: list[list[OcrLine]] = []
    for arr, psm in variants:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v.png"
            cv2.imwrite(str(p), arr)
            try:
                out.append(parse_tsv(_run_tesseract(p, "eng", psm)))
            except Exception:
                continue
    return out


def reread_bbox(page: OcrPage, bbox: list[int], scales: tuple[float, ...] = (2.0, 3.0), psm: int = 7,
                right_fraction: float | None = None, digits_only: bool = False) -> list[str]:
    """Independent re-reads of one line (used to confirm a cross-document disagreement before it
    is reported as fraud). Crops the line from the page image, upscales, binarises, OCRs again."""
    if ENGINE["name"] == "azure":
        return _azure_reread(page, bbox, scales, right_fraction, digits_only)
    if not _local_reread():
        return []
    import cv2

    img = cv2.imread(page.image_path)
    if img is None:
        return []
    x, y, w, h = bbox
    if right_fraction:                      # just the amount column of a table row
        x, w = x + int(w * (1 - right_fraction)), int(w * right_fraction)
    pad = max(6, h // 2)
    crop = img[max(0, y - pad): y + h + pad, max(0, x - pad): x + w + pad]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    outs: list[str] = []
    for sc in scales:
        up = cv2.resize(gray, None, fx=sc, fy=sc, interpolation=cv2.INTER_CUBIC)
        for mode in ("otsu", "plain"):
            arr = cv2.threshold(cv2.medianBlur(up, 3), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1] if mode == "otsu" else up
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "r.png"
                cv2.imwrite(str(p), cv2.copyMakeBorder(arr, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=255))
                cmd = ["tesseract", str(p), "stdout", "--psm", str(psm), "-l", "eng"]
                if digits_only:
                    cmd += ["-c", "tessedit_char_whitelist=0123456789.,"]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if res.stdout.strip():
                outs.append(res.stdout.strip())
    return outs


def _azure_reread(page: OcrPage, bbox: list[int], scales: tuple[float, ...], right_fraction: float | None, digits_only: bool,
                  reader=None) -> list[str]:
    """The same independent re-read with the remote engine: crop the line (Pillow), enlarge, read it as its own tiny page.
    At most two sizes are sent, so a disagreement costs two extra calls, not a dozen."""
    from PIL import Image, ImageOps
    reader = reader or _azure_read
    try:
        img = Image.open(page.image_path).convert("RGB")
    except Exception:
        return []
    x, y, w, h = bbox
    if right_fraction:
        x, w = x + int(w * (1 - right_fraction)), int(w * right_fraction)
    pad = max(6, h // 2)
    crop = img.crop((max(0, x - pad), max(0, y - pad), min(img.width, x + w + pad), min(img.height, y + h + pad)))
    sizes = sorted({scales[0], scales[-1]})
    outs: list[str] = []
    for sc in sizes:
        big = crop.resize((max(60, int(crop.width * sc)), max(60, int(crop.height * sc))), Image.LANCZOS)
        big = ImageOps.expand(big, border=16, fill="white")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "r.png"
            big.save(p)
            try:
                lines = reader(p, big.width)
            except Exception:
                continue
        txt = " ".join(ln.text for ln in lines).strip()
        if digits_only:
            txt = re.sub(r"[^0-9.,]", "", txt).strip(".,")
        if txt:
            outs.append(txt)
    return outs
