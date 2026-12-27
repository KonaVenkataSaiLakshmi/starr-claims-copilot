import json
import os
import re
import shutil
import time
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.intake import parse_message

PACK = Path(os.getenv("CLAIMS_PACK", "/home/claude/work/pack"))


# ------------------------------------------------------------------ typed text (pure functions, no pack needed)
def test_parse_policy_name_dates_diagnosis():
    p = parse_message("policy sth2400074, patient name: Anita Joshi, admitted 17 Nov 2026, discharged 23/11/2026. diagnosis: dengue fever")
    assert (p.policy, p.name, p.admission, p.discharge, p.diagnosis) == ("STH2400074", "Anita Joshi", date(2026, 11, 17), date(2026, 11, 23), "dengue fever")


def test_parse_day_first_and_ranges_and_unlabelled():
    assert parse_message("admitted 5-12-2026 and left 9-12-2026").discharge == date(2026, 12, 9)
    p = parse_message("admission from 01/11/2026 to 05/11/2026")
    assert (p.admission, p.discharge) == (date(2026, 11, 1), date(2026, 11, 5))
    assert parse_message("the bill is dated 10/10/2026").unlabelled == [date(2026, 10, 10)]
    assert parse_message("31/02/2026").unlabelled == []                          # impossible dates are dropped, not guessed


def test_parse_items_and_total():
    p = parse_message("Room 3 days 13500\nPharmacy: 2,300\nSurgeon fee - Rs 25000\nTotal 40800")
    assert [(a, int(b)) for a, b in p.items] == [("Room 3 days", 13500), ("Pharmacy", 2300), ("Surgeon fee", 25000)] and int(p.claimed) == 40800
    assert int(parse_message("my bill amount is ₹52,300").claimed) == 52300


def test_intents():
    assert parse_message("submit").intent == "submit"
    assert parse_message("what documents do I need?").intent == "docs"
    assert parse_message("start over").intent == "reset"
    assert parse_message("hello").intent == "help"


# ------------------------------------------------------------------ the whole conversation
pytestmark_pack = pytest.mark.skipif(not (PACK / "claims").exists(), reason="claims pack not available")


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    data = tmp_path_factory.mktemp("data")
    os.environ.update(DATA_DIR=str(data), ENABLE_EVAL_API="true", CORE_FALLBACK="assume_eligible", OFFICER_TOKEN="")
    from app.config import Settings
    from app.main import create_app
    with TestClient(create_app(Settings())) as c:
        c.data = data
        yield c


def _say(c, sid, text="", files=()):
    fs = [("files", (n, open(p, "rb"))) for n, p in files]
    r = c.post(f"/api/intake/{sid}/message", data={"text": text}, files=fs)
    assert r.status_code == 200, r.text
    return r.json()


@pytestmark_pack
def test_full_conversation_text_photo_pdf_and_word(client, tmp_path):
    from docx import Document
    start = client.post("/api/intake/start").json()
    sid, cid = start["session_id"], start["claim_id"]
    assert cid.startswith("WEB-") and "policy number" in start["messages"][-1].lower()

    j = _say(client, sid, "policy STH2400074, patient name Anita Joshi, admitted 17 Nov 2026 discharged 23 Nov 2026\nRoom 3 days 13500\nPharmacy 2300\nTotal 20000")
    assert j["declared"]["policy_number"] == "STH2400074" and float(j["declared"]["claimed_amount"]) == 20000
    assert any("line items add up to" in m for m in j["messages"])                      # declared inconsistencies are surfaced
    assert next(c for c in j["checklist"] if c["item"] == "Policy number")["state"] == "done"

    idx = {x["claim_id"]: x for x in json.load(open(PACK / "claims_index.json"))}["CLM004"]
    j = _say(client, sid, "my documents", [(f, PACK / "claims" / "CLM004" / f) for f in idx["files"][:3]])   # a PDF, a phone photo, a PDF
    got = " ".join(j["messages"])
    assert "hospital bill" in got and "discharge summary" in got and len(j["docs"]) == 3
    j = _say(client, sid, "", [(idx["files"][0], PACK / "claims" / "CLM004" / idx["files"][0])])
    assert "already sent" in " ".join(j["messages"])                                    # same bytes: one copy kept

    d = Document()
    d.add_paragraph("FINAL BILL\nPatient: Anita Joshi")
    d.save(tmp_path / "bill.docx")
    j = _say(client, sid, "", [("bill.docx", tmp_path / "bill.docx")])
    assert "converted to PDF" in " ".join(j["messages"]) and len(j["docs"]) == 4

    j = _say(client, sid, "submit")
    assert j["stage"] == "submitted" and cid in " ".join(j["messages"])
    for _ in range(120):
        j = client.get(f"/api/intake/{sid}").json()
        if j["claim_status"] in ("ready", "failed"):
            break
        time.sleep(1)
    assert j["claim_status"] == "ready"
    text = " ".join(j["messages"])
    assert text == f"Claim {cid}: with a claims officer for review." and j["claims"] == [{"claim_id": cid, "state": "in_review", "automatic": False}]
    assert not re.search(r"(?i)fraud|duplicate|tamper|suspicious|approve|payable|reject", text)   # the claimant is never told the recommendation or flags

    status = _say(client, sid, "status")
    assert not re.search(r"(?i)fraud|payable", " ".join(status["messages"]))
    late = _say(client, sid, "policy STH2400099")
    assert "already submitted" in " ".join(late["messages"]) and late["declared"]["policy_number"] == "STH2400074"   # a submitted claim cannot be edited by chat

    detail = client.get(f"/api/claims/{cid}").json()                                    # the officer sees typed vs documents side by side
    assert detail["declared"]["patient_name"] == "Anita Joshi" and detail["result"]["fields"]["patient_name"] != "Anita Joshi"


@pytestmark_pack
def test_bad_input_is_refused_politely(client, tmp_path):
    sid = client.post("/api/intake/start").json()["session_id"]
    (tmp_path / "x.pdf").write_bytes(b"%PDF-1.4 not really a pdf")
    (tmp_path / "x.exe").write_bytes(b"MZ\x90\x00 binary")
    (tmp_path / "empty.jpg").write_bytes(b"")
    (tmp_path / "x.jpg").write_bytes(b"\xff\xd8\xff garbage")
    j = _say(client, sid, "", [(n, tmp_path / n) for n in ("x.pdf", "x.exe", "empty.jpg", "x.jpg")])
    assert j["docs"] == [] and len(j["messages"]) >= 4
    assert not any("Traceback" in m or "Exception" in m for m in j["messages"])
    assert "policy number" in " ".join(_say(client, sid, "submit")["messages"]).lower()
    j = _say(client, sid, "policy STH2400074")
    assert "documents" in " ".join(_say(client, sid, "submit")["messages"]).lower() and j["stage"] != "submitted"
    assert "couldn't use that" in " ".join(_say(client, sid, "admitted 20/11/2026 discharged 10/11/2026")["messages"])
    assert client.post("/api/intake/nope/message", data={"text": "hi"}).status_code == 404
    assert client.post(f"/api/intake/{sid}/message", data={"text": "x" * 4001}).status_code == 413
    assert client.get("/api/intake/nope").status_code == 404
    assert _say(client, sid, "start over")["stage"] == "collecting"


def test_chat_page_is_served(client):
    r = client.get("/chat")
    assert r.status_code == 200 and "Claimant chatbot" in r.text
    # claimants must never reach the officer's answers from here, whatever this browser was used for before
    assert "Officer chatbot" not in r.text and "/api/assistant" not in r.text and "X-Officer" not in r.text


# ------------------------------------------------------------------ slot filling (answers to the bot's questions)
def test_bare_name_and_policy_variants():
    assert parse_message("Naveen Kumar").name == "Naveen Kumar"
    assert parse_message("Anita Joshi, STH2400074").name == "Anita Joshi"
    assert parse_message("sth 2400074").policy == "STH2400074" and not parse_message("sth 2400074").items
    assert parse_message("policy STH2400074, patient Anita Joshi, admitted 17 Nov 2026").name == "Anita Joshi"
    assert parse_message("patient name").asks_name and parse_message("patient name").name is None
    for noise in ("yes", "hi", "patient is stable", "dengue fever", "what documents do I need"):
        assert parse_message(noise).name is None


# ------------------------------------------------------------------ upload: policy mandatory, claim id optional
def test_workbench_upload_claim_id_optional(tmp_path, monkeypatch):
    import cv2, numpy as np
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RUN_WORKER", "false")
    from app.config import Settings
    from app.main import create_app
    img = tmp_path / "a.png"
    cv2.imwrite(str(img), np.full((200, 200, 3), 255, np.uint8))
    with TestClient(create_app(Settings(), start_worker=False)) as c:
        def post(**data):
            return c.post("/api/claims", data=data, files=[("files", ("a.png", img.read_bytes(), "image/png"))])
        assert post(claim_id="X1").status_code == 422                      # policy missing
        assert post(policy_number="  ").status_code == 400
        r = post(policy_number="sth 2400074")                              # no claim id: generated
        assert r.status_code == 200 and r.json()["claim_id"].startswith("CLM-")
        assert c.get(f"/api/claims/{r.json()['claim_id']}").json()["policy_number"] == "STH2400074"
        assert post(policy_number="STH2400074", claim_id="MINE-1").json()["claim_id"] == "MINE-1"
        assert post(policy_number="STH2400074", claim_id="MINE-1").status_code == 409


# ------------------------------------------------------------------ chat attachments are previewable and downloadable
def test_chat_attachment_preview_and_download(tmp_path, monkeypatch):
    import cv2, numpy as np
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app.config import Settings
    from app.main import create_app
    img = tmp_path / "bill.png"
    cv2.imwrite(str(img), np.full((300, 220, 3), 255, np.uint8))
    with TestClient(create_app(Settings(), start_worker=False)) as c:
        sid = c.post("/api/intake/start").json()["session_id"]
        r = c.post(f"/api/intake/{sid}/message", data={"text": "policy STH2400074"}, files=[("files", ("bill.png", img.read_bytes(), "image/png"))])
        assert r.status_code == 200 and r.json()["docs"][0]["name"] == "bill.png"
        t = c.get(f"/api/intake/{sid}/docs/0/thumb")
        assert t.status_code == 200 and t.headers["content-type"] == "image/jpeg"
        d = c.get(f"/api/intake/{sid}/docs/0?download=1")
        assert d.status_code == 200 and "attachment" in d.headers["content-disposition"] and d.content == img.read_bytes()
        assert c.get(f"/api/intake/{sid}/docs/5").status_code == 404
        assert c.get("/api/intake/not-a-session/docs/0").status_code == 404


def test_chat_does_not_nag_for_policy_number(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app.config import Settings
    from app.main import create_app
    with TestClient(create_app(Settings(), start_worker=False)) as c:
        sid = c.post("/api/intake/start").json()["session_id"]            # the greeting already asks for the policy number once
        m1 = c.post(f"/api/intake/{sid}/message", data={"text": "Naveen Kumar"}).json()["messages"]
        assert any("Naveen Kumar" in x for x in m1) and not any(x.strip() == "What is your policy number?" for x in m1)
        m2 = c.post(f"/api/intake/{sid}/message", data={"text": "sth2400074"}).json()
        assert m2["declared"]["policy_number"] == "STH2400074" and m2["declared"]["patient_name"] == "Naveen Kumar"


def test_repeated_name_is_one_coherent_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app.config import Settings
    from app.main import create_app
    with TestClient(create_app(Settings(), start_worker=False)) as c:
        sid = c.post("/api/intake/start").json()["session_id"]
        for _ in range(2):
            r = c.post(f"/api/intake/{sid}/message", data={"text": "Geeta Menon"}).json()
        text = " ".join(r["messages"])
        assert "didn't catch" not in text and "I already have" in text


def test_a_question_about_cover_is_answered_without_a_promise():
    for q in ("is day care treatment covered?", "does my policy cover cataract surgery", "what is covered?"):
        assert parse_message(q).intent == "cover", q
    for q, intent in (("what documents do I need?", "docs"), ("what is the status of my claim?", "status"), ("why was it not covered?", "why")):
        assert parse_message(q).intent == intent, q
