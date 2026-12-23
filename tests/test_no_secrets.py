import hashlib
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKIP = {".git", "__pycache__", "node_modules", ".pytest_cache", "data", "ocr_cache"}
KEYLIKE = re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}|gsk_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----")
# SHA-256 of strings that must never be committed (the sandbox password and host). Hashes, so this file leaks nothing itself.
KNOWN_HASHES = {
    "2310c1f3d5e83083dbd3294592dfdfc2466b7184eff7764fab14959638bafb60",
    "07445db14f31bb4a9ef719d4e03d56d454b71d42553280b65a4a606402a4b381",
}


def test_no_credentials_in_repo():
    bad = []
    for f in ROOT.rglob("*"):
        if not f.is_file() or SKIP & set(f.relative_to(ROOT).parts) or f.suffix in {".pdf", ".png", ".jpg", ".zip", ".gz", ".db"} or f.name == ".env" or f == pathlib.Path(__file__):
            continue
        try:
            t = f.read_text(errors="ignore")
        except OSError:
            continue
        tokens = {hashlib.sha256(w.lower().encode()).hexdigest() for w in re.findall(r"[A-Za-z0-9._-]{6,}", t)}
        if KEYLIKE.search(t) or tokens & KNOWN_HASHES:
            bad.append(str(f.relative_to(ROOT)))
    assert not bad, f"credential-like strings committed: {bad}"
