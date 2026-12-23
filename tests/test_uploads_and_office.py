"""Large uploads in pieces, Word/Excel without LibreOffice, and claims that start without anyone polling."""
import io
import json
import os
import zipfile
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import Repo
from app.office import CannotConvert, to_pdf

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _zip(path: Path, files: dict) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return path


def _drawn(monkeypatch) -> list[str]:
    from PIL import ImageDraw
    seen, real = [], ImageDraw.ImageDraw.text
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", lambda self, xy, t, *a, **k: (seen.append(t), real(self, xy, t, *a, **k))[1])
    return seen


def test_word_file_with_table_and_pasted_scan(tmp_path, monkeypatch):
    docx = pytest.importorskip("docx")
    from PIL import Image
    import pypdfium2 as pdfium
    pic = io.BytesIO()
    Image.new("RGB", (900, 1200), "grey").save(pic, "PNG")
    pic.seek(0)
    d = docx.Document()
    d.add_paragraph("Patient Name: Geeta Menon")
    t = d.add_table(2, 2)
    for r, (a, b) in enumerate([("Room Rent", "₹12,000"), ("Total", "₹12,000")]):
        t.cell(r, 0).text, t.cell(r, 1).text = a, b
    d.add_picture(pic)
    d.save(tmp_path / "a.docx")
    seen = _drawn(monkeypatch)
    out = to_pdf(tmp_path / "a.docx", tmp_path / "a.pdf")
    assert {"Patient Name: Geeta Menon", "Room Rent", "Rs. 12,000"} <= set(seen)
    assert len(pdfium.PdfDocument(str(out))) == 2                      # the text, then the pasted scan on its own page


def test_excel_dates_and_amounts_are_read_as_shown(tmp_path, monkeypatch):
    m = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    r = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    serial = (date(2026, 11, 21) - date(1899, 12, 30)).days
    _zip(tmp_path / "b.xlsx", {
        "xl/workbook.xml": f'<workbook {m} {r}><sheets><sheet name="Bill" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/sharedStrings.xml": f"<sst {m}><si><t>Admission Date</t></si><si><t>Pharmacy</t></si></sst>",
        "xl/styles.xml": f'<styleSheet {m}><cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>',
        "xl/worksheets/sheet1.xml": f'<worksheet {m}><sheetData><row><c r="A1" t="s"><v>0</v></c><c r="B1" s="1"><v>{serial}</v></c></row>'
                                    f'<row><c r="A2" t="s"><v>1</v></c><c r="B2"><v>4500.5</v></c></row></sheetData></worksheet>'})
    seen = _drawn(monkeypatch)
    to_pdf(tmp_path / "b.xlsx", tmp_path / "b.pdf")
    assert seen == ["Admission Date", "21-11-2026", "Pharmacy", "4500.5"]


def test_files_that_would_come_out_wrong_are_refused(tmp_path):
    (tmp_path / "hi.txt").write_text("रोगी का नाम", encoding="utf-8")
    (tmp_path / "empty.txt").write_text(" \n")
    _zip(tmp_path / "bad.docx", {"word/other.xml": "<x/>"})
    (tmp_path / "old.doc").write_bytes(b"\xd0\xcf\x11\xe0")
    for name in ("hi.txt", "empty.txt", "bad.docx", "old.doc"):
        with pytest.raises(CannotConvert):
            to_pdf(tmp_path / name, tmp_path / "x.pdf")


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    for k, v in dict(DATA_DIR=str(tmp_path), RUN_WORKER="false", OFFICER_TOKEN="", CORE_FALLBACK="assume_eligible", ENABLE_EVAL_API="true",
                     DATABASE_URL="", POSTGRES_URL="", BLOB_BACKEND="local", SOAP_URL="", LLM_PROVIDER="none").items():
        monkeypatch.setenv(k, v)
    from app.main import create_app
    with TestClient(create_app()) as c:
        yield c


def test_a_large_file_sent_in_pieces_arrives_whole(app_client):
    uid, data = "a" * 32, b"%PDF-1.4 " + os.urandom(5_000_000)
    cut = 3_500_000
    assert app_client.put(f"/api/uploads/{uid}/0", content=data[:cut]).status_code == 200
    big = json.dumps([{"id": uid, "parts": 2, "name": "scan.pdf"}])
    form = {"policy_number": "STH2400074", "claim_id": "BIG-1", "big": big}
    assert app_client.post("/api/claims", data=form).status_code == 400                       # the second piece is missing
    assert app_client.put(f"/api/uploads/{uid}/1", content=data[cut:]).status_code == 200
    assert app_client.post("/api/claims", data=form).status_code == 200
    r = app_client.get("/api/claims/BIG-1/documents/0", headers={"X-Officer": "Asha"})
    assert r.content == data and r.headers["content-type"] == "application/pdf"               # over 4 MB: streamed back
    assert app_client.post("/api/claims", data=form | {"claim_id": "BIG-2"}).status_code == 400   # pieces are used once
    assert app_client.put("/api/uploads/../0", content=b"x").status_code in (400, 404, 405)
    assert app_client.put(f"/api/uploads/{uid}/0", content=b"x" * (4 * 1024 * 1024 + 1)).status_code == 413


def test_a_new_claim_starts_the_work_itself(tmp_path, monkeypatch):
    import app.main as main
    for k, v in dict(DATA_DIR=str(tmp_path), RUN_WORKER="false", DRIVE_ON_POLL="true", VERCEL_ENV="production", PUBLIC_BASE_URL="https://claims.example",
                     DATABASE_URL="", POSTGRES_URL="", BLOB_BACKEND="local", OFFICER_TOKEN="", SOAP_URL="", LLM_PROVIDER="none").items():
        monkeypatch.setenv(k, v)
    calls = []
    monkeypatch.setattr(main.httpx, "post", lambda url, **k: calls.append(url))
    with TestClient(main.create_app()) as c:
        send = lambda: c.post("/api/claims", data={"policy_number": "STH2400074"}, files={"files": ("a.pdf", b"%PDF-1.4 x")})
        first = send().json()["claim_id"]
        assert calls == ["https://claims.example/api/work"]
        repo = Repo(tmp_path / "claims.db")
        repo._x("UPDATE claims SET status='processing', lease_until=? WHERE claim_id=?", (9e12, first))
        send()
        assert len(calls) == 1                                          # one is running: its request takes the next claim
