import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PACK = Path(os.getenv("CLAIMS_PACK", "/home/claude/work/pack"))
FONT = Path("/usr/share/fonts/truetype/freefont/FreeSans.ttf")
FONT_B = Path("/usr/share/fonts/truetype/freefont/FreeSansBold.ttf")
need_font = pytest.mark.skipif(not FONT.exists(), reason="no Devanagari-capable font")


def _page(path: Path, title: str, rows: list[str]) -> Path:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1654, 2339), "white")
    d = ImageDraw.Draw(im)
    d.text((120, 120), "सनराइज़ मल्टीस्पेशियलिटी अस्पताल", font=ImageFont.truetype(str(FONT_B), 58), fill="black")
    d.text((120, 230), title, font=ImageFont.truetype(str(FONT_B), 58), fill="black")
    for i, r in enumerate(rows):
        d.text((120, 380 + i * 95), r, font=ImageFont.truetype(str(FONT), 44), fill="black")
    im.save(path)
    return path


@need_font
def test_printed_hindi_pages_are_read_into_the_same_fields(tmp_path):
    from app.extract import parse_page
    from app.hindi import is_hindi_page
    from app.ocr import ocr_image
    dis = _page(tmp_path / "d.png", "डिस्चार्ज सारांश", ["रोगी का नाम: अनीता जोशी", "आयु: ४२ वर्ष", "भर्ती की तारीख: २०२६-११-१७", "छुट्टी की तारीख: २०२६-११-२३", "निदान: डेंगू बुखार"])
    bill = _page(tmp_path / "b.png", "अंतिम बिल", ["रोगी का नाम: अनीता जोशी", "कमरा किराया (3 दिन)      13500.00", "दवाइयाँ      2300.00", "कुल राशि: 15800.00"])
    pd, pb = ocr_image(dis, "eng", tmp_path / "c"), ocr_image(bill, "eng", tmp_path / "c")
    assert is_hindi_page(pd.lines) and is_hindi_page(pb.lines)
    rd, rb = parse_page(pd, 0), parse_page(pb, 1)
    assert rd.doc_type == "discharge" and rd.script == "hi" and "hindi_page" in rd.uncertain
    f = {k: v.value for k, v in rd.fields.items()}
    assert (f["patient_name"], f["admission_date"], f["discharge_date"], f["diagnosis"], f["age"]) == ("Anita Joshi", "2026-11-17", "2026-11-23", "Dengue fever", 42)
    assert rb.doc_type == "bill" and str(rb.printed_total) == "15800.00" and [i.label for i in rb.items] == ["Room Rent", "Pharmacy"]
    assert rb.fields["patient_name"].value == "Anita Joshi"


@pytest.mark.skipif(not (PACK / "claims").exists(), reason="claims pack not available")
def test_english_pages_are_never_read_as_hindi(tmp_path):
    """These English phone photos made the Hindi model emit stray Devanagari marks; they must stay English."""
    from app.hindi import is_hindi_page
    from app.ocr import ocr_image
    for cid, f in (("CLM031", "IMG_2052.jpg"), ("CLM035", "IMG_3333.jpg"), ("CLM036", "IMG_6732.jpg")):
        p = PACK / "claims" / cid / f
        if p.exists():
            assert not is_hindi_page(ocr_image(p, "eng", tmp_path / "c").lines)


@need_font
def test_hindi_claim_end_to_end_is_never_fast_tracked(tmp_path):
    data = tmp_path / "data"
    os.environ.update(DATA_DIR=str(data), CORE_FALLBACK="assume_eligible", OFFICER_TOKEN="")
    from app.config import Settings
    from app.main import create_app
    dis = _page(tmp_path / "d.png", "डिस्चार्ज सारांश", ["रोगी का नाम: अनीता जोशी", "आयु: ४२ वर्ष", "भर्ती की तारीख: २०२६-११-१७", "छुट्टी की तारीख: २०२६-११-२३", "निदान: डेंगू बुखार"])
    bill = _page(tmp_path / "b.png", "अंतिम बिल", ["रोगी का नाम: अनीता जोशी", "कमरा किराया (3 दिन)      13500.00", "दवाइयाँ      2300.00", "कुल राशि: 15800.00"])
    with TestClient(create_app(Settings())) as c:
        r = c.post("/api/claims", data={"claim_id": "HI1", "policy_number": "STH2400074"},
                   files=[("files", ("d.png", open(dis, "rb"))), ("files", ("b.png", open(bill, "rb")))])
        assert r.status_code == 200
        for _ in range(90):
            d = c.get("/api/claims/HI1").json()
            if d["status"] in ("ready", "failed"):
                break
            time.sleep(1)
        assert d["status"] == "ready", d.get("error")
        assert d["lane"] != "fast_track"                                                   # a person always looks at Hindi pages first
        assert {p["script"] for p in d["analysis"]["pages"]} == {"hi"}
        assert d["result"]["fields"]["patient_name"] == "Anita Joshi" and d["result"]["fields"]["diagnosis"] == "Dengue fever"


def test_live_snapshot_shape_and_numbers(tmp_path):
    os.environ.update(DATA_DIR=str(tmp_path / "d2"), CORE_FALLBACK="assume_eligible", OFFICER_TOKEN="")
    from app.config import Settings
    from app.main import create_app
    with TestClient(create_app(Settings())) as c:
        j = c.get("/api/live").json()
        for k in ("inflight", "awaiting", "lanes", "minutes", "day", "flags", "agreement", "outbox", "feed", "system", "evals", "rate_per_min", "eta_s"):
            assert k in j
        assert len(j["minutes"]) == 60 and j["awaiting"]["n"] == 0 and j["system"]["audit_intact"] is True
        assert j["system"]["database"] in ("sqlite", "postgresql")
        tower = (Path(__file__).resolve().parents[1] / "static" / "tower.js").read_text()
        assert "/api/live" in tower and "textContent" not in tower.replace("createTextNode", "")      # untrusted text is never parsed as HTML
