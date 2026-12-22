import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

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
