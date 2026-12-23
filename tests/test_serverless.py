"""Vercel readiness: database-backed object store, Azure OCR reader, polling-driven processing, no tesseract/pdftoppm/cv2 needed."""
import json
import os
import re
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import Repo
from app.storage import BlobNotFound, DbStore, make_store

PACK = Path(os.getenv("CLAIMS_PACK", "/home/claude/work/pack"))


def test_db_store_contract_on_both_backends(db_target, tmp_path):
    store = DbStore()
    repo = Repo(db_target, store)
    store.bind(repo)
    store.put_bytes("originals/a.pdf", b"%PDF-1 binary \x00\xff", "application/pdf")
    assert store.get_bytes("originals/a.pdf") == b"%PDF-1 binary \x00\xff"
    f = tmp_path / "x.png"
    f.write_bytes(b"\x89PNG data")
    store.put_file("thumbs/x.png", f)
    out = tmp_path / "o" / "x.png"
    store.get_to_file("thumbs/x.png", out)
    assert out.read_bytes() == b"\x89PNG data"
    store.put_bytes("originals/a.pdf", b"v2")                                  # overwrite, not duplicate
    assert store.get_bytes("originals/a.pdf") == b"v2"
    assert store.exists("thumbs/x.png") and not store.exists("thumbs/nope")
    assert sorted(k for k, _, _ in store.iter("thumbs/")) == ["thumbs/x.png"]
    assert store.delete("thumbs/x.png") and not store.exists("thumbs/x.png")
    with pytest.raises(BlobNotFound):
        store.get_bytes("nope")
    with pytest.raises(ValueError):
        store.put_bytes("../escape", b"x")
    repo.close()


def test_vercel_defaults(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    for k in ("DATA_DIR", "BLOB_BACKEND", "RUN_WORKER", "DRIVE_ON_POLL", "DATABASE_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("POSTGRES_URL", "postgres://u:p@h/db")
    import importlib

    import app.config as cfg
    importlib.reload(cfg)
    try:
        s = cfg.Settings()
        assert str(s.data_dir) == "/tmp/starr" and s.blob_backend == "db" and not s.run_worker and s.drive_on_poll
        assert s.database_url == "postgresql://u:p@h/db" and s.use_blob_ocr_cache
        assert isinstance(make_store(s), DbStore)
    finally:
        monkeypatch.delenv("VERCEL")
        importlib.reload(cfg)


@pytest.mark.parametrize("on_vercel", [True, False])
def test_dotenv_is_ignored_on_vercel(tmp_path, on_vercel):
    """A .env that slips into a deployment must not fill in variables missing from Vercel. Locally it is still read."""
    import subprocess
    import sys
    (tmp_path / ".env").write_text("SOAP_PASSWORD=from-file\nBLOB_BACKEND=local\n")
    env = {k: v for k, v in os.environ.items() if k not in ("VERCEL", "SOAP_PASSWORD", "BLOB_BACKEND")}
    env["ENV_FILE"] = str(tmp_path / ".env")
    if on_vercel:
        env["VERCEL"] = "1"
    out = subprocess.run([sys.executable, "-c", "from app.config import Settings; s = Settings(); print(s.soap_password or '-', s.blob_backend)"],
                         cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, check=True).stdout.split()
    assert out == (["-", "db"] if on_vercel else ["from-file", "local"])


def test_health_names_missing_soap_settings(tmp_path):
    from app.config import Settings
    from app.main import create_app

    def warnings(name, **soap):
        s = Settings(data_dir=tmp_path / name, scratch_dir=tmp_path / name / "scratch", blob_dir=tmp_path / name / "blobs",
                     database_url="", blob_backend="local", run_worker=False, **soap)
        s.ensure_dirs()
        return [w for w in TestClient(create_app(s, start_worker=False)).get("/health").json()["setup_warnings"] if "policy core" in w]

    w = warnings("partial", soap_url="http://core.invalid", soap_user="u", soap_password="")
    assert len(w) == 1 and "SOAP_PASSWORD" in w[0] and "SOAP_URL" not in w[0]
    assert warnings("full", soap_url="http://core.invalid", soap_user="u", soap_password="p") == []


AZURE_PAGE = {"status": "succeeded", "analyzeResult": {"pages": [{
    "pageNumber": 1, "unit": "pixel", "width": 1000, "height": 1400,
    "words": [{"content": "Room", "polygon": [], "confidence": 0.99, "span": {"offset": 0, "length": 4}},
              {"content": "Rent", "polygon": [], "confidence": 0.95, "span": {"offset": 5, "length": 4}},
              {"content": "13500", "polygon": [], "confidence": 0.90, "span": {"offset": 10, "length": 5}}],
    "lines": [{"content": "Room Rent", "polygon": [100, 200, 300, 200, 300, 240, 100, 240], "spans": [{"offset": 0, "length": 9}]},
              {"content": "13500", "polygon": [700, 200, 800, 202, 800, 240, 700, 238], "spans": [{"offset": 10, "length": 5}]},
              {"content": "  ", "polygon": [0, 0, 1, 0, 1, 1, 0, 1], "spans": []}]}]}}


def test_azure_result_becomes_ocr_lines():
    """Azure returns the label and the amount of one table row as two pieces; the parsers need the whole row."""
    from app.ocr import parse_azure
    lines = parse_azure(AZURE_PAGE, 1000)
    assert [ln.text for ln in lines] == ["Room Rent 13500"]
    assert lines[0].bbox == [100, 200, 700, 40] and 93 <= lines[0].conf <= 97
    inch = json.loads(json.dumps(AZURE_PAGE))
    inch["analyzeResult"]["pages"][0].update(unit="inch", width=10)
    assert parse_azure(inch, 1000)[0].left == 10000                              # inch -> pixels by the page-width ratio


@pytest.mark.parametrize("tilt", [0, 0.035, -0.035])                             # about two degrees either way, as in phone photos
def test_azure_rows_are_joined_on_tilted_pages_and_read_as_a_bill(tilt):
    from app.extract import parse_page
    from app.ocr import OcrPage, parse_azure

    def piece(text, x, y, w, h=30):
        y0, y1 = y + tilt * x, y + tilt * (x + w)
        return {"content": text, "polygon": [x, y0, x + w, y1, x + w, y1 + h, x, y0 + h], "spans": []}
    rows = [("Admitted:", "2026-10-04"), ("Discharged:", "2026-10-07"), ("Particulars", "Amount (Rs)"), ("Room rent", "12,600.00"),
            ("Pharmacy", "8,700.00"), ("TOTAL", "21,300.00")]
    pieces = [piece("FINAL BILL / INVOICE", 100, 100, 500)]
    for n, (a, b) in enumerate(rows):
        pieces += [piece(b, 1100, 200 + 48 * n, 200), piece(a, 100, 200 + 48 * n, 250)]
    lines = parse_azure({"pages": [{"unit": "pixel", "width": 1654, "height": 2339, "words": [], "lines": pieces}]}, 1654)
    assert [ln.text for ln in lines] == ["FINAL BILL / INVOICE"] + [f"{a} {b}" for a, b in rows]
    page = parse_page(OcrPage("b.png", 1, "b.png", 1654, 2339, lines), 0)
    assert page.doc_type == "bill" and str(page.printed_total) == "21300.00" and len(page.items) == 2


class FakeHttp:
    def __init__(self, posts, gets):
        self.posts, self.gets, self.calls = list(posts), list(gets), []

    def post(self, url, content=None, headers=None):
        self.calls.append(("post", url, len(content)))
        return self.posts.pop(0)

    def get(self, url, headers=None):
        self.calls.append(("get", url))
        return self.gets.pop(0)


class R:
    def __init__(self, code, body=None, headers=None):
        self.status_code, self._b, self.headers, self.text = code, body or {}, headers or {}, json.dumps(body or {})

    def json(self):
        return self._b


def _png(tmp_path):
    from PIL import Image
    p = tmp_path / "p.png"
    Image.new("RGB", (1000, 1400), "white").save(p)
    return p


def test_azure_read_retries_429_and_polls_until_done(tmp_path):
    from app import ocr
    ocr.ENGINE.update(name="azure", endpoint="https://x.cognitiveservices.azure.com", key="k")
    try:
        http = FakeHttp([R(429, headers={"retry-after": "1"}), R(202, headers={"operation-location": "https://x/op/1"})],
                        [R(200, {"status": "running"}), R(200, AZURE_PAGE)])
        waits = []
        lines = ocr._azure_read(_png(tmp_path), 1000, http=http, sleep=waits.append)
        assert [ln.text for ln in lines] == ["Room Rent 13500"] and waits[0] == 1.0
        assert "documentintelligence/documentModels/prebuilt-read:analyze" in http.calls[0][1]
        with pytest.raises(RuntimeError, match="rejected"):
            ocr._azure_read(_png(tmp_path), 1000, http=FakeHttp([R(401, {"error": "bad key"})], []), sleep=lambda s: None)
    finally:
        ocr.ENGINE.update(name="tesseract", endpoint="", key="")


def test_azure_calls_keep_to_the_free_limit_and_a_used_up_month_is_said(tmp_path, monkeypatch):
    """Free tier: one page sent and one result asked for per second. Four pages at once must queue up instead of being refused."""
    from concurrent.futures import ThreadPoolExecutor
    from app import ocr
    monkeypatch.setattr(ocr, "PACE", ocr.Pace())
    monkeypatch.setitem(ocr.ENGINE, "endpoint", "https://x")
    monkeypatch.setitem(ocr.ENGINE, "key", "k")
    at = {"post": [], "get": []}

    class Http:
        def post(self, *a, **k):
            at["post"].append(time.monotonic())
            return R(202, headers={"operation-location": "https://x/op"})

        def get(self, *a, **k):
            at["get"].append(time.monotonic())
            return R(200, AZURE_PAGE)
    png = _png(tmp_path)
    with ThreadPoolExecutor(4) as ex:
        assert [r[0].text for r in ex.map(lambda _: ocr._azure_read(png, 1000, http=Http()), range(4))] == ["Room Rent 13500"] * 4
    for kind in at:
        assert all(b - a >= 0.99 for a, b in zip(at[kind], at[kind][1:])), at
    with pytest.raises(RuntimeError, match="free monthly pages"):
        ocr._azure_read(png, 1000, http=FakeHttp([R(429, headers={"retry-after": "86400"})], []), sleep=lambda s: None)


def test_pdf_renders_without_poppler(tmp_path, monkeypatch):
    import app.ocr as ocr
    monkeypatch.setattr(ocr.shutil, "which", lambda name: None)
    pdfs = list((PACK / "claims").glob("*/*.pdf")) if PACK.exists() else []
    if not pdfs:
        pytest.skip("claims pack not available")
    pages = ocr.render_pages(pdfs[0], tmp_path / "pg", 100)
    assert pages and all(p.exists() and p.suffix == ".png" for p in pages)
    assert ocr.render_one_page(pdfs[0], 1, tmp_path / "one", 100).exists()
    from app.storage import jpeg_of
    assert jpeg_of(pages[0])[:2] == b"\xff\xd8"                                  # JPEG via Pillow, no OpenCV


@pytest.mark.skipif(not (PACK / "claims").exists(), reason="claims pack not available")
def test_claim_is_processed_by_polling_with_no_worker(tmp_path, monkeypatch):
    """The Vercel path: db blob store, no worker threads; the status poll itself runs the claim."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("BLOB_BACKEND", "db")
    monkeypatch.setenv("DRIVE_ON_POLL", "true")
    monkeypatch.setenv("RUN_WORKER", "false")
    monkeypatch.setenv("ENABLE_EVAL_API", "true")
    monkeypatch.setenv("CORE_FALLBACK", "assume_eligible")
    monkeypatch.setenv("OFFICER_TOKEN", "")
    cache = Path(__file__).resolve().parents[1] / "data" / "ocr_cache"
    if cache.exists():
        shutil.copytree(cache, tmp_path / "d" / "ocr_cache")
    monkeypatch.setenv("OCR_CACHE_BACKEND", "dir")
    from app.config import Settings
    from app.main import create_app
    cid = "CLM004"
    idx = {x["claim_id"]: x for x in json.load(open(PACK / "claims_index.json"))}[cid]
    up = tmp_path / "d" / "uploads" / cid
    up.mkdir(parents=True)
    for f in idx["files"]:
        shutil.copy(PACK / "claims" / cid / f, up / f)
    app = create_app(Settings(), start_worker=False)
    c = TestClient(app)                                                          # no `with`: the lifespan hook never runs
    r = c.post("/api/eval/claims", json={"claim_id": cid, "policy_number": idx["policy_number"],
                                         "files": [str(up / f) for f in idx["files"]], "network": False})
    assert r.status_code == 200
    path = r.json()["status_url"][r.json()["status_url"].index("/api"):]
    t0 = time.time()
    s = c.get(path).json()
    while s["status"] not in ("ready", "failed") and time.time() - t0 < 120:
        s = c.get(path).json()
    assert s["status"] == "ready", s
    assert set(s["result"]["fields"]) == {"patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"}
    h = c.get("/health").json()
    assert h["blobs"] == "db" and h["serverless"] is True and h["embedded_worker"] is False


def test_azure_reread_crops_enlarges_and_filters_digits(tmp_path):
    from app import ocr
    from PIL import Image
    img = tmp_path / "pg.png"
    Image.new("RGB", (1000, 1400), "white").save(img)
    page = ocr.OcrPage("pg.png", 1, str(img), 1000, 1400, [])
    seen = []

    def reader(path, w):
        with Image.open(path) as im:
            seen.append(im.size)
        return [ocr.OcrLine("Total  Rs. 85,400/-", 0, 0, 10, 10, 90)]

    ocr.ENGINE.update(name="azure")
    try:
        outs = ocr._azure_reread(page, [600, 800, 300, 40], (1.5, 2.0, 3.0, 4.0), 0.36, True, reader=reader)
    finally:
        ocr.ENGINE.update(name="tesseract")
    assert outs == ["85,400", "85,400"] and len(seen) == 2 and seen[1][0] > seen[0][0] and min(seen[0]) >= 60


def test_vercel_config_has_no_catch_all_rewrite():
    """Vercel hands the app the rewritten path, so a rewrite to /api/index turns every page into a 404."""
    cfg = json.loads((Path(__file__).resolve().parents[1] / "vercel.json").read_text())
    assert not cfg.get("rewrites") and not cfg.get("routes")


def test_health_reports_the_deployed_version(tmp_path, monkeypatch):
    """The pipeline checks this after a deployment to prove the public address serves the new version."""
    from app.config import Settings
    from app.main import create_app
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_VERSION", "v9.8.7")
    with TestClient(create_app(Settings(), start_worker=False)) as c:
        assert c.get("/health").json()["version"] == "v9.8.7"
        assert c.get("/api/live").status_code == 200


def test_screens_answer_at_once_and_work_runs_on_the_side(tmp_path, monkeypatch):
    """Vercel: the queue must not wait for the claim it shows; /api/work (called by every open screen, the chat too) runs it."""
    for k, v in {"DATA_DIR": str(tmp_path / "d"), "DRIVE_ON_POLL": "true", "RUN_WORKER": "false", "OFFICER_TOKEN": ""}.items():
        monkeypatch.setenv(k, v)
    import app.pipeline as pipeline
    from app.config import Settings
    from app.main import create_app
    ran = []
    monkeypatch.setattr(pipeline, "drive", lambda ctx, budget, target=None: ran.append(target))
    c = TestClient(create_app(Settings(), start_worker=False))
    r = c.post("/api/claims", data={"claim_id": "T1", "policy_number": "STH2400074"}, files=[("files", ("a.jpg", b"\xff\xd8\xff\xe0" + b"0" * 64, "image/jpeg"))])
    assert r.status_code == 200, r.text
    assert [x["status"] for x in c.get("/api/claims").json()] == ["queued"]
    assert c.get("/api/claims/T1?wait=false").json()["status"] == "queued" and ran == []
    assert c.post("/api/work").json() == {"queue_depth": 1, "reviews_waiting": 0} and c.get("/api/work").status_code == 200 and ran == [None, None]
    c.get("/api/claims/T1")                                     # an API client that only polls the status still gets its claim run
    assert ran[2:] == ["T1"]
    static = Path(__file__).resolve().parents[1] / "static"
    for page in ("app.js", "chat.html"):
        assert '/api/work' in (static / page).read_text()


def test_evaluation_reports_are_deployed_to_vercel():
    root = Path(__file__).resolve().parents[1]
    fn = json.loads((root / "vercel.json").read_text())["functions"]["api/index.py"]
    assert "evals/reports/**" in fn["includeFiles"] and "evals/**" not in fn["excludeFiles"]
    assert "evals" not in (root / ".vercelignore").read_text().split()


def test_pages_show_the_logo(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    c = TestClient(create_app(Settings(), start_worker=False))
    for page in ("/", "/chat"):
        html = c.get(page).text
        icons = re.findall(r'"(/static/(?:logo|favicon|apple)[^"]+)"', html)
        assert len(icons) == 4 and all("?v=" in i and c.get(i).status_code == 200 for i in icons), page
    for icon in ("/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):     # Safari asks for these itself
        r = c.get(icon)
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/") and r.content, icon
