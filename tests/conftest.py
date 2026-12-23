import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("CLAIMS_PACK", str(Path(__file__).resolve().parents[1] / "samples"))      # real scanned claims; set it to the full pack to use all 60
PG_URL = os.getenv("TEST_PG_URL", "")        # e.g. postgresql://user@localhost/starr ; Postgres-backed tests are skipped without it


@pytest.fixture(params=["sqlite", "postgres"])
def db_target(request, tmp_path):
    """A fresh, empty database for each test, on each backend (Postgres: its own schema, dropped afterwards)."""
    if request.param == "sqlite":
        yield tmp_path / "t.db"
        return
    if not PG_URL:
        pytest.skip("set TEST_PG_URL to run the PostgreSQL variants")
    import psycopg
    schema = "t_" + uuid.uuid4().hex[:10]
    with psycopg.connect(PG_URL, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        sep = "&" if "?" in PG_URL else "?"
        yield f"{PG_URL}{sep}options=-csearch_path%3D{schema}"
        admin.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """With NO_SKIPS=1 (the pipeline) a skipped test is a failure: a page that was not read proves nothing."""
    out = yield
    rep = out.get_result()
    if rep.skipped and os.getenv("NO_SKIPS") == "1" and not hasattr(rep, "wasxfail"):
        rep.outcome, rep.longrepr = "failed", f"skipped, and NO_SKIPS is set: {rep.longrepr}"
