"""Persistence: claims, pages, duplicate-detection registry, hash-chained audit, leased job queue, SOAP outbox.

Two backends behind one `Repo`:
  SQLite (WAL)  single-host / on-prem pilot, zero services to run
  PostgreSQL    production: pooled connections, `FOR UPDATE SKIP LOCKED` queue so any number of worker
                replicas can lease jobs without colliding, advisory-locked audit chain, versioned migrations

Everything large lives in the object store (app/storage.py); rows hold keys, hashes and small JSON. The columns
the UI and analytics filter or aggregate on (lane, decision, billed, patient, day, ...) are denormalised onto
`claims`, and per-flag / per-clause facts have their own tables, so no list or dashboard query has to parse JSON.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .rules import AUTO_OFFICER
from .storage import BlobStore, LocalStore, get_json_gz, put_json_gz

LANE_RANK = {"investigate": 0, "reject_review": 1, "standard": 2, "fast_track": 3}
AUDIT_LOCK, MIGRATE_LOCK = 7001, 7000

_TABLES = [
    """CREATE TABLE IF NOT EXISTS claims(
        claim_id TEXT PRIMARY KEY, policy_number TEXT, status TEXT NOT NULL, step TEXT, progress TEXT,
        attempts INTEGER DEFAULT 0, error TEXT, source TEXT, files TEXT,
        received_at DOUBLE PRECISION, started_at DOUBLE PRECISION, finished_at DOUBLE PRECISION,
        next_run DOUBLE PRECISION DEFAULT 0, lease_until DOUBLE PRECISION DEFAULT 0, day TEXT,
        result TEXT, analysis_key TEXT, member TEXT, rules_version TEXT, timings TEXT,
        decision TEXT, payable DOUBLE PRECISION, billed DOUBLE PRECISION, cost_inr DOUBLE PRECISION,
        lane TEXT, lane_rank INTEGER, patient TEXT,
        final_decision TEXT, final_payable DOUBLE PRECISION, officer TEXT, decided_at DOUBLE PRECISION, push_state TEXT,
        legal_hold INTEGER DEFAULT 0, purged_at DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS pages(
        claim_id TEXT, idx INTEGER, file TEXT, sha TEXT, doc_type TEXT, image_key TEXT,
        src_ref TEXT, src_page INTEGER, width INTEGER, height INTEGER, PRIMARY KEY(claim_id, idx))""",
    """CREATE TABLE IF NOT EXISTS claim_files(claim_id TEXT, key TEXT, PRIMARY KEY(claim_id, key))""",
    """CREATE TABLE IF NOT EXISTS bills(
        claim_id TEXT PRIMARY KEY, bill_no TEXT, hospital TEXT, patient TEXT, total TEXT, admission TEXT, discharge TEXT,
        page_hashes TEXT, received_at DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS bill_pages(sha TEXT, claim_id TEXT, PRIMARY KEY(sha, claim_id))""",
    """CREATE TABLE IF NOT EXISTS claim_flags(claim_id TEXT, code TEXT, received_at DOUBLE PRECISION, PRIMARY KEY(claim_id, code))""",
    """CREATE TABLE IF NOT EXISTS claim_deductions(
        claim_id TEXT, clause TEXT, amount DOUBLE PRECISION, lines INTEGER, received_at DOUBLE PRECISION,
        PRIMARY KEY(claim_id, clause))""",
    """CREATE TABLE IF NOT EXISTS outbox(
        request_id TEXT PRIMARY KEY, claim_id TEXT, decision TEXT, amount INTEGER, state TEXT, attempts INTEGER DEFAULT 0,
        reference TEXT, last_error TEXT, created DOUBLE PRECISION, updated DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS stats_daily(
        day TEXT, decision TEXT, lane TEXT, n INTEGER, billed DOUBLE PRECISION, payable DOUBLE PRECISION, cost DOUBLE PRECISION,
        b0 INTEGER, b1 INTEGER, b2 INTEGER, b3 INTEGER, b4 INTEGER, b5 INTEGER, b6 INTEGER, decided INTEGER, overrides INTEGER,
        built_at DOUBLE PRECISION, PRIMARY KEY(day, decision, lane))""",
    """CREATE TABLE IF NOT EXISTS audit_checkpoints(seq BIGINT PRIMARY KEY, hash TEXT, ts DOUBLE PRECISION)""",
]
_INDEXES = [
    "CREATE INDEX IF NOT EXISTS claims_queue ON claims(received_at) WHERE status IN ('queued','processing')",
    "CREATE INDEX IF NOT EXISTS claims_work ON claims(lane_rank, received_at) WHERE status='ready' AND final_decision IS NULL",
    "CREATE INDEX IF NOT EXISTS claims_work_lane ON claims(lane, received_at) WHERE status='ready' AND final_decision IS NULL",
    "CREATE INDEX IF NOT EXISTS claims_day ON claims(day) WHERE status='ready'",
    "CREATE INDEX IF NOT EXISTS claims_received ON claims(received_at)",
    "CREATE INDEX IF NOT EXISTS audit_claim ON audit(claim_id, seq)",
    "CREATE INDEX IF NOT EXISTS claims_status ON claims(status, received_at)",
    "CREATE INDEX IF NOT EXISTS claims_decided ON claims(decided_at) WHERE final_decision IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS claim_files_key ON claim_files(key)",
    "CREATE INDEX IF NOT EXISTS bills_no ON bills(bill_no)",
    "CREATE INDEX IF NOT EXISTS bills_sig ON bills(admission, discharge, total)",
    "CREATE INDEX IF NOT EXISTS claim_flags_t ON claim_flags(received_at)",
    "CREATE INDEX IF NOT EXISTS claim_deductions_t ON claim_deductions(received_at)",
    "CREATE INDEX IF NOT EXISTS outbox_state ON outbox(state)",
]
_AUDIT = {
    "sqlite": """CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY AUTOINCREMENT, ts DOUBLE PRECISION, claim_id TEXT,
                  actor TEXT, action TEXT, detail TEXT, prev_hash TEXT, hash TEXT)""",
    "pg": """CREATE TABLE IF NOT EXISTS audit(seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, ts DOUBLE PRECISION, claim_id TEXT,
              actor TEXT, action TEXT, detail TEXT, prev_hash TEXT, hash TEXT)""",
}
_V2 = [
    "CREATE TABLE IF NOT EXISTS intake_sessions(session_id TEXT PRIMARY KEY, claim_id TEXT, state TEXT, updated DOUBLE PRECISION)",
    "CREATE TABLE IF NOT EXISTS relay_cursor(name TEXT PRIMARY KEY, seq BIGINT, updated DOUBLE PRECISION, sent BIGINT DEFAULT 0, failed BIGINT DEFAULT 0, owner TEXT, lease_until DOUBLE PRECISION DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS intake_claim ON intake_sessions(claim_id)",
]
_V3 = ["CREATE INDEX IF NOT EXISTS claims_patient_lc ON claims(lower(patient), received_at)"]
_V4 = [
    """CREATE TABLE IF NOT EXISTS kb_prescriptions(claim_id TEXT NOT NULL, page INTEGER NOT NULL, patient TEXT, patient_lc TEXT, doctor TEXT,
       hospital TEXT, rx_date TEXT, meds TEXT, text TEXT, ocr_conf DOUBLE PRECISION, created DOUBLE PRECISION, PRIMARY KEY(claim_id, page))""",
    "CREATE INDEX IF NOT EXISTS kb_rx_patient ON kb_prescriptions(patient_lc)",
]
_V5 = [
    """CREATE TABLE IF NOT EXISTS kb_pages(claim_id TEXT NOT NULL, page INTEGER NOT NULL, doc_type TEXT, ocr_conf DOUBLE PRECISION,
       script TEXT, text TEXT, created DOUBLE PRECISION, PRIMARY KEY(claim_id, page))""",
    "CREATE INDEX IF NOT EXISTS kb_pages_type ON kb_pages(doc_type)",
]
_V6 = ["CREATE INDEX IF NOT EXISTS claims_policy ON claims(policy_number, received_at)"]
_V7 = ["CREATE TABLE IF NOT EXISTS blobs(key TEXT PRIMARY KEY, data %BYTES%, content_type TEXT, size INTEGER, created DOUBLE PRECISION)"]
_V8 = ["ALTER TABLE claims ADD COLUMN review_due DOUBLE PRECISION",               # when to run an unfinished clause review again; NULL = nothing to do
       "CREATE INDEX IF NOT EXISTS claims_review_due ON claims(review_due) WHERE review_due IS NOT NULL"]
_V9 = ["""CREATE TABLE IF NOT EXISTS tickets(ticket_id TEXT PRIMARY KEY, claim_id TEXT NOT NULL, policy_number TEXT, patient TEXT,
         expectation TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', answer TEXT, created DOUBLE PRECISION, updated DOUBLE PRECISION,
         closed_by TEXT, closed_at DOUBLE PRECISION)""",
       "CREATE UNIQUE INDEX IF NOT EXISTS tickets_one_open ON tickets(claim_id) WHERE status='open'",          # a claim has at most one open ticket
       "CREATE INDEX IF NOT EXISTS tickets_status ON tickets(status, created)"]
_V10 = ["ALTER TABLE claims ADD COLUMN network INTEGER"]                             # network hospital (clause 1.2): 1 yes, 0 no, NULL not told
_V11 = ["ALTER TABLE claims ADD COLUMN care TEXT"]                                   # inpatient | daycare; NULL = processed before this was recorded
MIGRATIONS: list[tuple[int, str]] = [(1, "base schema"), (2, "intake sessions + relay cursor"), (3, "patient lookup index"),
                                     (4, "prescription knowledge base"), (5, "per-page text table"), (6, "policy lookup index"), (7, "database blob store"),
                                     (8, "clause reviews to finish"), (9, "support tickets"), (10, "network hospital"), (11, "day care or inpatient")]


class _Tx:
    """One transaction. `q` returns rows as dicts, `x` returns the affected row count."""
    def __init__(self, run, many, pg: bool):
        self._run, self._many, self.pg = run, many, pg

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        return self._run(sql, args, True)

    def x(self, sql: str, args: tuple = ()) -> int:
        return self._run(sql, args, False)

    def xmany(self, sql: str, rows: list[tuple]) -> None:
        if rows:
            self._many(sql, rows)


class Repo:
    def __init__(self, target: Path | str, blobs: BlobStore | None = None, pool_size: int = 10):
        t = str(target)
        self.pg = t.startswith(("postgres://", "postgresql://"))
        if self.pg:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            self.pool = ConnectionPool(t, min_size=1, max_size=pool_size, open=True,
                                       kwargs={"row_factory": dict_row, "prepare_threshold": None, "autocommit": True})   # see _tx
            self.pool.wait(timeout=30)
            self.blobs = blobs
        else:
            path = Path(t)
            path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=30)
            self.conn.row_factory = lambda cur, row: {d[0]: v for d, v in zip(cur.description, row)}
            self.lock = threading.RLock()
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.blobs = blobs or LocalStore(path.parent / "blobs")
        self._migrate()

    def close(self) -> None:
        if self.pg:
            self.pool.close()
        else:
            self.conn.close()

    # ------------------------------------------------------------------ plumbing
    @contextmanager
    def _tx(self) -> Iterator[_Tx]:
        if self.pg:
            with self.pool.connection() as conn, conn.transaction():       # commit on exit, rollback on error
                def run(sql, args, rows):
                    cur = conn.execute(sql.replace("?", "%s"), args)
                    return cur.fetchall() if rows else cur.rowcount

                def many(sql, rows):
                    with conn.cursor() as c:
                        c.executemany(sql.replace("?", "%s"), rows)
                yield _Tx(run, many, True)
        else:
            with self.lock:
                self.conn.execute("BEGIN IMMEDIATE")
                try:
                    def run(sql, args, rows):
                        cur = self.conn.execute(sql, args)
                        return cur.fetchall() if rows else cur.rowcount

                    def many(sql, rows):
                        self.conn.executemany(sql, rows)
                    yield _Tx(run, many, False)
                    self.conn.execute("COMMIT")
                except BaseException:
                    self.conn.execute("ROLLBACK")
                    raise

    # A single statement is atomic by itself, so it goes out alone: BEGIN and COMMIT would each cost another round trip.
    def _q(self, sql: str, args: tuple = ()) -> list[dict]:
        if self.pg:
            with self.pool.connection() as conn:
                return conn.execute(sql.replace("?", "%s"), args).fetchall()
        with self._tx() as t:
            return t.q(sql, args)

    def _x(self, sql: str, args: tuple = ()) -> int:
        if self.pg:
            with self.pool.connection() as conn:
                return conn.execute(sql.replace("?", "%s"), args).rowcount
        with self._tx() as t:
            return t.x(sql, args)

    def _migrate(self) -> None:
        with self._tx() as t:
            if self.pg:
                t.q("SELECT pg_advisory_xact_lock(?)", (MIGRATE_LOCK,))
            t.x("CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY, name TEXT, applied_at DOUBLE PRECISION)")
            have = {r["version"] for r in t.q("SELECT version FROM schema_version")}
            if not have:
                legacy = t.q("SELECT 1 AS x FROM information_schema.tables WHERE table_name='claims' AND table_schema=current_schema()") if self.pg else \
                    t.q("SELECT 1 AS x FROM sqlite_master WHERE name='claims'")
                if legacy:
                    raise RuntimeError("database has a pre-release schema without migrations; start from an empty database")
            for version, name in MIGRATIONS:
                if version in have:
                    continue
                ddls = {1: _TABLES + [_AUDIT["pg" if self.pg else "sqlite"]] + _INDEXES,
                        2: _V2, 3: _V3, 4: _V4, 5: _V5, 6: _V6, 8: _V8, 9: _V9, 10: _V10, 11: _V11, 7: [d.replace("%BYTES%", "BYTEA" if self.pg else "BLOB") for d in _V7]}[version]
                for ddl in ddls:
                    t.x(ddl)
                t.x("INSERT INTO schema_version VALUES(?,?,?)", (version, name, time.time()))

    # ------------------------------------------------------------------ claims / queue
    def enqueue(self, claim_id: str, policy_number: str, files: list[str], source: str = "api", network: bool | None = None) -> None:
        """(Re)queue a claim. Re-submitting the same claim_id replaces the previous run (idempotent)."""
        now = time.time()
        with self._tx() as t:
            for tbl in ("pages", "bills", "bill_pages", "claim_flags", "claim_deductions", "claim_files", "kb_prescriptions", "kb_pages"):
                t.x(f"DELETE FROM {tbl} WHERE claim_id=?", (claim_id,))
            t.x("""INSERT INTO claims(claim_id, policy_number, status, step, progress, attempts, source, files, received_at, day, next_run, network)
                   VALUES(?,?,'queued','queued','{}',0,?,?,?,?,0,?)
                   ON CONFLICT(claim_id) DO UPDATE SET policy_number=excluded.policy_number, status='queued', step='queued',
                     progress='{}', attempts=0, error=NULL, files=excluded.files, received_at=excluded.received_at, day=excluded.day,
                     started_at=NULL, finished_at=NULL, next_run=0, lease_until=0, result=NULL, analysis_key=NULL, member=NULL,
                     decision=NULL, payable=NULL, billed=NULL, cost_inr=NULL, lane=NULL, lane_rank=NULL, patient=NULL,
                     final_decision=NULL, final_payable=NULL, officer=NULL, decided_at=NULL, push_state=NULL, purged_at=NULL, review_due=NULL, care=NULL, network=excluded.network""",
                (claim_id, policy_number, source, json.dumps(files), now, time.strftime("%Y-%m-%d", time.localtime(now)), None if network is None else int(network)))
            t.xmany("INSERT INTO claim_files VALUES(?,?) ON CONFLICT DO NOTHING",
                    [(claim_id, f[5:]) for f in files if f.startswith("blob:")])

    def lease_next(self, lease_s: float = 600) -> dict | None:
        """Atomically take the oldest runnable job (or one whose lease expired because its worker died).
        On PostgreSQL `SKIP LOCKED` lets any number of workers call this concurrently without blocking or colliding."""
        now = time.time()
        lock = " FOR UPDATE SKIP LOCKED" if self.pg else ""
        rows = self._q(
            f"""UPDATE claims SET status='processing', lease_until=?, attempts=attempts+1, started_at=COALESCE(started_at, ?)
                WHERE claim_id=(SELECT claim_id FROM claims
                                WHERE (status='queued' AND next_run<=?) OR (status='processing' AND lease_until<?)
                                ORDER BY received_at LIMIT 1{lock})
                RETURNING *""", (now + lease_s, now, now, now))
        return rows[0] if rows else None

    def get_claim(self, claim_id: str) -> dict | None:
        r = self._q("SELECT * FROM claims WHERE claim_id=?", (claim_id,))
        return r[0] if r else None

    def set_progress(self, claim_id: str, step: str, done: int = 0, total: int = 0) -> None:
        self._x("UPDATE claims SET step=?, progress=?, lease_until=? WHERE claim_id=?",
                (step, json.dumps({"step": step, "done": done, "total": total}), time.time() + 600, claim_id))

    def finish(self, claim_id: str, result: dict, analysis: dict, member: dict, flags: list, rules_version: str, timings: dict) -> None:
        key = f"analysis/{claim_id}.json.gz"
        put_json_gz(self.blobs, key, analysis)                      # evidence record first: a DB row never points at nothing
        rcv = (self.get_claim(claim_id) or {}).get("received_at") or time.time()
        f = result.get("fields") or {}
        lane = result.get("lane")
        deductions: dict[str, list[float]] = {}
        for ln in result.get("ledger", []):
            cut, cl = float(ln["billed"]) - float(ln["payable"]), ln.get("clauses") or []
            if cut > 0.5 and cl:
                for c in cl:
                    d = deductions.setdefault(c, [0.0, 0])
                    d[0] += cut / len(cl)
                    d[1] += 1
        with self._tx() as t:
            t.x("DELETE FROM claim_flags WHERE claim_id=?", (claim_id,))
            t.x("DELETE FROM claim_deductions WHERE claim_id=?", (claim_id,))
            t.xmany("INSERT INTO claim_flags VALUES(?,?,?)", [(claim_id, c, rcv) for c in set(result.get("fraud_flags", []))])
            t.xmany("INSERT INTO claim_deductions VALUES(?,?,?,?,?)", [(claim_id, c, a, n, rcv) for c, (a, n) in deductions.items()])
            self._kb_write(t, claim_id, analysis)
            self._kb_pages_write(t, claim_id, analysis)
            t.x("""UPDATE claims SET status='ready', step='ready', result=?, analysis_key=?, member=?, rules_version=?, decision=?, payable=?,
                   billed=?, cost_inr=?, lane=?, lane_rank=?, patient=?, finished_at=?, error=NULL, timings=?, care=?, lease_until=0
                   WHERE claim_id=?""",
                (json.dumps(result), key, json.dumps(member), rules_version, result["decision"], result["payable_amount"],
                 float(f.get("total_billed") or 0), float((timings.get("cost") or {}).get("total_inr", 0)), lane,
                 LANE_RANK.get(lane, 9), f.get("patient_name"), time.time(), json.dumps(timings), result.get("care"), claim_id))

    def review_later(self, claim_id: str, seconds: float) -> None:
        self._x("UPDATE claims SET review_due=? WHERE claim_id=? AND status='ready'", (time.time() + seconds, claim_id))

    def lease_review(self, lease_s: float = 300) -> dict | None:
        """Take one claim whose clause review is due. The lease is the due time itself: a worker that dies leaves it to the next one."""
        now, lock = time.time(), " FOR UPDATE SKIP LOCKED" if self.pg else ""
        rows = self._q(f"""UPDATE claims SET review_due=? WHERE claim_id=(SELECT claim_id FROM claims WHERE review_due<=? AND status='ready'
                           ORDER BY review_due LIMIT 1{lock}) RETURNING *""", (now + lease_s, now))
        return rows[0] if rows else None

    def reviews_waiting(self) -> tuple[int, float | None]:
        """How many clause reviews are unfinished, and when the first of them is due."""
        r = self._q("SELECT COUNT(*) AS n, MIN(review_due) AS due FROM claims WHERE review_due IS NOT NULL")[0]
        return int(r["n"]), r["due"]

    def save_review(self, claim_id: str, received_at: float, result: dict, seconds: float | None) -> bool:
        """Store a finished review (or, with `seconds`, one that must be tried again). False if the claim was submitted afresh meanwhile."""
        lane = result.get("lane")
        return bool(self._x("UPDATE claims SET result=?, lane=?, lane_rank=?, review_due=? WHERE claim_id=? AND status='ready' AND received_at=?",
                            (json.dumps(result), lane, LANE_RANK.get(lane, 9), None if seconds is None else time.time() + seconds, claim_id, received_at)))

    def auto_decide(self, claim_id: str, decision: str, payable: int, who: str) -> bool:
        """Record an automatic decision, unless a person has already decided or the claim is on legal hold."""
        return bool(self._q("UPDATE claims SET final_decision=?, final_payable=?, officer=?, decided_at=? WHERE claim_id=? AND status='ready' "
                            "AND final_decision IS NULL AND COALESCE(legal_hold,0)=0 RETURNING claim_id", (decision, payable, who, time.time(), claim_id)))

    # ------------------------------------------------------------------ prescription knowledge base
    def _kb_write(self, t, claim_id: str, analysis: dict) -> int:
        """Read every prescription page once, at ingestion, and keep the structured result in the database."""
        from .prescription import parse_prescription_page
        t.x("DELETE FROM kb_prescriptions WHERE claim_id=?", (claim_id,))
        n = 0
        for p in analysis.get("pages", []):
            if p.get("doc_type") != "prescription":
                continue
            rx = parse_prescription_page(p.get("text", ""), p["idx"], p.get("ocr_conf", 0), p.get("fields"))
            t.x("INSERT INTO kb_prescriptions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (claim_id, rx.page, rx.patient, (rx.patient or "").lower(), rx.doctor, rx.hospital, rx.date,
                 json.dumps([m.__dict__ for m in rx.meds]), rx.text[:4000], rx.ocr_conf, time.time()))
            n += 1
        if n == 0:                                            # sentinel: "looked, no prescription", so backfill never re-reads this claim
            t.x("INSERT INTO kb_prescriptions VALUES(?,?,?,?,?,?,?,?,?,?,?)", (claim_id, -1, None, None, None, None, None, "[]", "", 0, time.time()))
        return n

    def kb_backfill(self, limit: int = 300) -> int:
        """Index claims analysed before the knowledge base existed (bounded per call)."""
        ids = self._q("""SELECT claim_id FROM claims WHERE analysis_key IS NOT NULL AND status='ready'
                         AND NOT EXISTS (SELECT 1 FROM kb_prescriptions k WHERE k.claim_id=claims.claim_id) LIMIT ?""", (limit,))
        done = 0
        for r in ids:
            a = self.get_analysis(r["claim_id"])
            if a:
                with self._tx() as t:
                    self._kb_write(t, r["claim_id"], a)
                done += 1
        return done

    def _kb_pages_write(self, t, claim_id: str, analysis: dict) -> int:
        """One row per page with its text, so "which pages mention X" is a query, not a scan of gzipped JSON."""
        t.x("DELETE FROM kb_pages WHERE claim_id=?", (claim_id,))
        rows = [(claim_id, p["idx"], p.get("doc_type"), p.get("ocr_conf"), p.get("script", "latin"), (p.get("text") or "")[:20000], time.time())
                for p in analysis.get("pages", [])]
        t.xmany("INSERT INTO kb_pages VALUES(?,?,?,?,?,?,?)", rows)
        return len(rows)

    def kb_pages_for_claim(self, claim_id: str) -> list[dict]:
        rows = self._q("SELECT * FROM kb_pages WHERE claim_id=? ORDER BY page", (claim_id,))
        if not rows:
            a = self.get_analysis(claim_id)
            if a and a.get("pages"):
                with self._tx() as t:
                    self._kb_pages_write(t, claim_id, a)
                rows = self._q("SELECT * FROM kb_pages WHERE claim_id=? ORDER BY page", (claim_id,))
        return rows

    def search_pages(self, term: str, claim_id: str | None = None, limit: int = 30) -> list[dict]:
        """Pages whose text contains `term` (case-insensitive). Optionally scoped to one claim. Newest first."""
        if not claim_id:
            self.kb_pages_backfill()
        like = f"%{term.lower()}%"
        sql = "SELECT claim_id, page, doc_type, ocr_conf, text FROM kb_pages WHERE lower(text) LIKE ?"
        args: list = [like]
        if claim_id:
            self.kb_pages_for_claim(claim_id)
            sql += " AND claim_id=?"
            args.append(claim_id)
        rows = self._q(sql + " ORDER BY created DESC LIMIT ?", tuple(args + [limit]))
        for r in rows:
            i = r["text"].lower().find(term.lower())
            r["snippet"] = " ".join(r["text"][max(0, i - 50): i + len(term) + 70].split())
            del r["text"]
        return rows

    def kb_pages_backfill(self, limit: int = 300) -> int:
        ids = self._q("""SELECT claim_id FROM claims WHERE analysis_key IS NOT NULL AND status='ready'
                         AND NOT EXISTS (SELECT 1 FROM kb_pages k WHERE k.claim_id=claims.claim_id) LIMIT ?""", (limit,))
        n = 0
        for r in ids:
            a = self.get_analysis(r["claim_id"])
            if a:
                with self._tx() as t:
                    self._kb_pages_write(t, r["claim_id"], a)
                n += 1
        return n

    def kb_for_claim(self, claim_id: str) -> list[dict]:
        rows = self._q("SELECT * FROM kb_prescriptions WHERE claim_id=? ORDER BY page", (claim_id,))
        have_marker = bool(rows)
        rows = [r for r in rows if r["page"] >= 0]
        if not have_marker:                                           # claims read before the knowledge base existed are backfilled on first use
            a = self.get_analysis(claim_id)
            if a and any(p.get("doc_type") == "prescription" for p in a.get("pages", [])):
                with self._tx() as t:
                    self._kb_write(t, claim_id, a)
                rows = [r for r in self._q("SELECT * FROM kb_prescriptions WHERE claim_id=? ORDER BY page", (claim_id,)) if r["page"] >= 0]
            else:
                with self._tx() as t:
                    self._kb_write(t, claim_id, a or {})
        for r in rows:
            r["meds"] = json.loads(r["meds"] or "[]")
        return rows

    def kb_search_medicine(self, term: str, limit: int = 50) -> list[dict]:
        """Which claims carry this medicine (substring, case-insensitive)? Scans only structured rows, newest first."""
        self.kb_backfill()
        rows = self._q("SELECT claim_id, patient, rx_date, meds FROM kb_prescriptions WHERE page>=0 AND lower(meds) LIKE ? ORDER BY created DESC LIMIT ?",
                       (f"%{term.lower()}%", limit))
        return rows

    def get_analysis(self, claim_id: str) -> dict | None:
        r = self.get_claim(claim_id)
        return get_json_gz(self.blobs, r["analysis_key"]) if r and r["analysis_key"] else None

    def earlier_inflight(self, claim_id: str) -> bool:
        """Is a claim on the same policy that arrived EARLIER still queued or being processed?
        Duplicate detection compares a claim with finished earlier ones, so a later claim must wait for them (never the reverse)."""
        r = self._q("""SELECT 1 AS x FROM claims me JOIN claims o ON o.policy_number=me.policy_number AND o.claim_id<>me.claim_id
                       WHERE me.claim_id=? AND o.received_at<me.received_at AND o.status IN ('queued','processing')
                         AND o.purged_at IS NULL LIMIT 1""", (claim_id,))
        return bool(r)

    def defer(self, claim_id: str, seconds: float) -> None:
        """Hand a leased job back without counting an attempt."""
        self._x("UPDATE claims SET status='queued', step='waiting', next_run=?, lease_until=0, attempts=CASE WHEN attempts>0 THEN attempts-1 ELSE 0 END "
                "WHERE claim_id=? AND status='processing'", (time.time() + seconds, claim_id))

    def retry_or_fail(self, claim_id: str, error: str, max_attempts: int) -> str:
        c = self.get_claim(claim_id)
        if c and c["attempts"] < max_attempts:
            delay = min(30, 2 ** c["attempts"])
            self._x("UPDATE claims SET status='queued', step='retry', error=?, next_run=?, lease_until=0 WHERE claim_id=?",
                    (error[:500], time.time() + delay, claim_id))
            return "retry"
        self._x("UPDATE claims SET status='failed', step='failed', error=?, finished_at=?, lease_until=0 WHERE claim_id=?",
                (error[:500], time.time(), claim_id))
        return "failed"

    _LIGHT = ("claim_id, policy_number, status, step, progress, error, received_at, finished_at, decision, payable, billed, lane, "
              "patient, final_decision, final_payable, officer, decided_at, push_state, legal_hold, purged_at, network, care, rules_version")

    # The officer's queue filters. Each is served by a partial index, so decided history never slows them.
    VIEWS = {
        "work": None,                                   # built from two queries below
        "attention": "(status='failed' OR (status='ready' AND final_decision IS NULL AND lane IN ('investigate','reject_review')))",
        "processing": "status IN ('queued','processing')",
        "ready": "status='ready' AND final_decision IS NULL AND lane IN ('fast_track','standard')",
        "decided": "final_decision IS NOT NULL",
    }

    def view_counts(self) -> dict[str, int]:
        cols = ", ".join(f"(SELECT COUNT(*) FROM claims WHERE {w}) AS {k}" for k, w in self.VIEWS.items() if w)
        n = {k: int(v) for k, v in dict(self._q(f"SELECT {cols}, (SELECT COUNT(*) FROM claims) AS everything")[0]).items()}
        n["all"] = n.pop("everything")
        n["work"] = n["attention"] + n["processing"] + n["ready"]
        return n

    def list_claims(self, status: str | None = None, limit: int = 200, offset: int = 0, lane: str | None = None,
                    order: str = "recent", view: str | None = None) -> list[dict]:
        """Light rows (no JSON blobs), every variant served by an index.

        view='work'     the officer's queue: claims being processed or failed first (few), then ready-and-undecided by
                        lane priority and age (partial indexes hold only undecided claims, so history never slows it)
        view='decided'  most recently decided first
        otherwise       newest first, optionally filtered by status / lane"""
        sel = f"SELECT {self._LIGHT} FROM claims"
        if view == "work":
            inflight = []
            if offset == 0 and not lane:
                inflight = self._q(f"{sel} WHERE status IN ('queued','processing','failed') ORDER BY received_at LIMIT ?", (limit,))
            where, args = "status='ready' AND final_decision IS NULL", []
            if lane:
                where += " AND lane=?"
                args.append(lane)
                order_by = "received_at"
            else:
                order_by = "lane_rank, received_at"
            rest = self._q(f"{sel} WHERE {where} ORDER BY {order_by} LIMIT ? OFFSET ?", (*args, max(0, limit - len(inflight)), offset))
            return inflight + rest
        if view in ("attention", "processing", "ready"):
            by = "received_at" if view == "processing" else "CASE WHEN status='failed' THEN -1 ELSE lane_rank END, received_at"
            return self._q(f"{sel} WHERE {self.VIEWS[view]} ORDER BY {by} LIMIT ? OFFSET ?", (limit, offset))
        if view == "decided":
            return self._q(f"{sel} WHERE final_decision IS NOT NULL ORDER BY decided_at DESC LIMIT ? OFFSET ?", (limit, offset))
        where, args = [], []
        if status:
            where.append("status=?")
            args.append(status)
        if lane:
            where.append("lane=?")
            args.append(lane)
        sql = sel + (" WHERE " + " AND ".join(where) if where else "")
        return self._q(sql + " ORDER BY received_at DESC LIMIT ? OFFSET ?", (*args, limit, offset))

    def search_claims(self, text: str, view: str | None, limit: int, offset: int) -> tuple[list[dict], int]:
        """Claims in a view whose ID, patient or policy number contains `text`, newest first, and how many there are."""
        like = "%" + "".join("!" + ch if ch in "%_!" else ch for ch in text.lower()) + "%"
        where = " AND ".join(["(LOWER(claim_id) LIKE ? ESCAPE '!' OR LOWER(COALESCE(patient,'')) LIKE ? ESCAPE '!' OR LOWER(policy_number) LIKE ? ESCAPE '!')"]
                             + ([self.VIEWS[view] or "final_decision IS NULL"] if view else []))
        rows = self._q(f"SELECT {self._LIGHT} FROM claims WHERE {where} ORDER BY received_at DESC LIMIT ? OFFSET ?", (like, like, like, limit, offset))
        return rows, int(self._q(f"SELECT COUNT(*) AS n FROM claims WHERE {where}", (like, like, like))[0]["n"])

    def count_view(self, view: str | None, status: str | None = None) -> int:
        """Exact for small sets, planner estimate-free: counts use the same partial indexes as the lists."""
        if view == "work":
            return int(self._q("SELECT (SELECT COUNT(*) FROM claims WHERE status='ready' AND final_decision IS NULL) + "
                               "(SELECT COUNT(*) FROM claims WHERE status IN ('queued','processing','failed')) AS n")[0]["n"])
        if view in ("attention", "processing", "ready"):
            return int(self._q(f"SELECT COUNT(*) AS n FROM claims WHERE {self.VIEWS[view]}")[0]["n"])
        if view == "decided":
            return int(self._q("SELECT COUNT(*) AS n FROM claims WHERE final_decision IS NOT NULL")[0]["n"])
        return self.count_claims(status)

    def flags_for(self, claim_ids: list[str]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for i in range(0, len(claim_ids), 500):
            chunk = claim_ids[i:i + 500]
            for r in self._q(f"SELECT claim_id, code FROM claim_flags WHERE claim_id IN ({','.join('?' * len(chunk))})", tuple(chunk)):
                out.setdefault(r["claim_id"], []).append(r["code"])
        return out

    def count_claims(self, status: str | None = None) -> int:
        r = self._q("SELECT COUNT(*) AS n FROM claims" + (" WHERE status=?" if status else ""), (status,) if status else ())
        return int(r[0]["n"])

    def running(self) -> bool:
        """Is some claim being processed right now (under a lease that has not run out)?"""
        return bool(self._q("SELECT 1 AS x FROM claims WHERE status='processing' AND lease_until>=? LIMIT 1", (time.time(),)))

    def queue_depth(self) -> int:
        return int(self._q("SELECT COUNT(*) AS n FROM claims WHERE status IN ('queued','processing')")[0]["n"])

    def update(self, claim_id: str, **cols: Any) -> None:
        keys = ", ".join(f"{k}=?" for k in cols)
        self._x(f"UPDATE claims SET {keys} WHERE claim_id=?", (*cols.values(), claim_id))

    # ------------------------------------------------------------------ pages
    def save_pages(self, claim_id: str, pages: list[dict]) -> None:
        with self._tx() as t:
            t.x("DELETE FROM pages WHERE claim_id=?", (claim_id,))
            t.xmany("INSERT INTO pages VALUES(?,?,?,?,?,?,?,?,?,?)",
                    [(claim_id, p["idx"], p["file"], p["sha"], p["doc_type"], p.get("image_key"), p.get("src_ref"),
                      p.get("src_page", 1), p["width"], p["height"]) for p in pages])

    def get_pages(self, claim_id: str) -> list[dict]:
        return self._q("SELECT * FROM pages WHERE claim_id=? ORDER BY idx", (claim_id,))

    # ------------------------------------------------------------------ duplicate-detection registry (indexed lookups)
    def register_bill(self, claim_id: str, sig: dict | None, page_hashes: list[str]) -> None:
        sig = sig or {}
        with self._tx() as t:
            row = t.q("SELECT received_at FROM claims WHERE claim_id=?", (claim_id,))
            arrived = row[0]["received_at"] if row and row[0]["received_at"] else time.time()   # when the claim ARRIVED, not when it was indexed
            t.x("DELETE FROM bill_pages WHERE claim_id=?", (claim_id,))
            t.x("""INSERT INTO bills VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(claim_id) DO UPDATE SET bill_no=excluded.bill_no, hospital=excluded.hospital, patient=excluded.patient,
                     total=excluded.total, admission=excluded.admission, discharge=excluded.discharge,
                     page_hashes=excluded.page_hashes, received_at=excluded.received_at""",
                (claim_id, sig.get("bill_no"), sig.get("hospital"), sig.get("patient"), sig.get("total"),
                 sig.get("admission"), sig.get("discharge"), json.dumps(page_hashes), arrived))
            t.xmany("INSERT INTO bill_pages VALUES(?,?) ON CONFLICT DO NOTHING", [(h, claim_id) for h in set(page_hashes)])

    def other_bills(self, claim_id: str, before: float | None = None, sig: dict | None = None,
                    page_hashes: list[str] | tuple = ()) -> list[dict]:
        """Candidate duplicates among OTHER claims that arrived earlier (the earlier submission is the original).
        Three indexed lookups instead of a table scan: bill number, identical page bytes, (dates, total)."""
        cutoff = before if before is not None else 1e18
        ids: dict[str, dict] = {}

        def take(rows):
            for r in rows:
                ids[r["claim_id"]] = r
        sig = sig or {}
        if sig.get("bill_no"):
            take(self._q("SELECT * FROM bills WHERE bill_no=? AND claim_id<>? AND received_at<=?", (sig["bill_no"], claim_id, cutoff)))
        if sig.get("admission") and sig.get("total"):
            take(self._q("SELECT * FROM bills WHERE admission=? AND discharge=? AND total=? AND claim_id<>? AND received_at<=?",
                         (sig["admission"], sig.get("discharge"), sig["total"], claim_id, cutoff)))
        hashes = list(set(page_hashes))
        for i in range(0, len(hashes), 200):
            chunk = hashes[i:i + 200]
            take(self._q(f"SELECT DISTINCT b.* FROM bills b JOIN bill_pages p ON p.claim_id=b.claim_id WHERE p.sha IN "
                         f"({','.join('?' * len(chunk))}) AND b.claim_id<>? AND b.received_at<=?", (*chunk, claim_id, cutoff)))
        return [{"claim_id": r["claim_id"], "bill_no": r["bill_no"] or "", "hospital": r["hospital"] or "",
                 "patient": r["patient"] or "", "total": r["total"], "admission": r["admission"], "discharge": r["discharge"],
                 "page_hashes": json.loads(r["page_hashes"] or "[]")} for r in ids.values()]

    # ------------------------------------------------------------------ audit (hash chained)
    def audit(self, claim_id: str | None, actor: str, action: str, detail: dict | None = None) -> dict:
        detail_s = json.dumps(detail or {}, sort_keys=True, default=str)
        with self._tx() as t:
            if self.pg:
                t.q("SELECT pg_advisory_xact_lock(?)", (AUDIT_LOCK,))      # one writer at a time keeps the chain linear
            last = t.q("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1")
            prev = last[0]["hash"] if last else "GENESIS"
            ts = time.time()
            h = hashlib.sha256(f"{prev}|{ts}|{claim_id}|{actor}|{action}|{detail_s}".encode()).hexdigest()
            seq = t.q("INSERT INTO audit(ts, claim_id, actor, action, detail, prev_hash, hash) VALUES(?,?,?,?,?,?,?) RETURNING seq",
                      (ts, claim_id, actor, action, detail_s, prev, h))[0]["seq"]
            return {"seq": seq, "hash": h}

    def audit_for(self, claim_id: str) -> list[dict]:
        return [r | {"detail": json.loads(r["detail"])} for r in self._q("SELECT * FROM audit WHERE claim_id=? ORDER BY seq", (claim_id,))]

    def verify_audit(self, full: bool = True, batch: int = 5000) -> tuple[bool, int | None]:
        """Walk the chain in batches (constant memory). `full=False` starts at the last checkpoint."""
        seq, prev = 0, "GENESIS"
        if not full:
            cp = self._q("SELECT seq, hash FROM audit_checkpoints ORDER BY seq DESC LIMIT 1")
            if cp:
                seq, prev = int(cp[0]["seq"]), cp[0]["hash"]
        while True:
            rows = self._q("SELECT * FROM audit WHERE seq>? ORDER BY seq LIMIT ?", (seq, batch))
            if not rows:
                return True, None
            for r in rows:
                h = hashlib.sha256(f"{prev}|{r['ts']}|{r['claim_id']}|{r['actor']}|{r['action']}|{r['detail']}".encode()).hexdigest()
                if h != r["hash"] or r["prev_hash"] != prev:
                    return False, int(r["seq"])
                prev, seq = r["hash"], int(r["seq"])

    def audit_checkpoint(self) -> dict | None:
        """Verify from the last checkpoint and, if intact, record a new one (cheap; run on a schedule)."""
        ok, bad = self.verify_audit(full=False)
        if not ok:
            return None
        last = self._q("SELECT seq, hash, ts FROM audit ORDER BY seq DESC LIMIT 1")
        if not last:
            return None
        self._x("INSERT INTO audit_checkpoints VALUES(?,?,?) ON CONFLICT DO NOTHING", (last[0]["seq"], last[0]["hash"], time.time()))
        return {"seq": last[0]["seq"], "hash": last[0]["hash"]}

    # ------------------------------------------------------------------ support tickets
    def ticket_raise(self, claim_id: str, expectation: str) -> dict:
        """Open a ticket for a claim. While one is open, a further request is added to it instead of opening a second."""
        now = time.time()
        c = self.get_claim(claim_id) or {}
        tid = f"TKT-{time.strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
        t = self._q("""INSERT INTO tickets(ticket_id, claim_id, policy_number, patient, expectation, status, created, updated) VALUES(?,?,?,?,?,'open',?,?)
                       ON CONFLICT(claim_id) WHERE status='open' DO UPDATE SET updated=excluded.updated,
                         expectation=substr(tickets.expectation || ? || excluded.expectation, 1, 6000) RETURNING *""",
                    (tid, claim_id, c.get("policy_number"), c.get("patient"), expectation, now, now, "\n\n"))[0]
        return t | {"added": t["ticket_id"] != tid}

    def tickets(self, status: str | None = None, limit: int = 100) -> list[dict]:
        """Open tickets first, oldest first: the longest wait is answered next."""
        where, args = ("WHERE status=?", (status,)) if status else ("", ())
        return self._q(f"SELECT * FROM tickets {where} ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, "
                       "CASE status WHEN 'open' THEN created ELSE -closed_at END LIMIT ?", (*args, limit))

    def tickets_open(self) -> int:
        return int(self._q("SELECT COUNT(*) AS n FROM tickets WHERE status='open'")[0]["n"])

    def ticket_latest(self, claim_id: str) -> dict | None:
        r = self._q("SELECT * FROM tickets WHERE claim_id=? ORDER BY created DESC LIMIT 1", (claim_id,))
        return r[0] if r else None

    def ticket_close(self, ticket_id: str, who: str, answer: str) -> dict | None:
        now = time.time()
        r = self._q("UPDATE tickets SET status='closed', answer=?, closed_by=?, closed_at=?, updated=? WHERE ticket_id=? AND status='open' RETURNING *",
                    (answer, who, now, now, ticket_id))
        return r[0] if r else None

    # ------------------------------------------------------------------ control tower (live operational view)
    def live(self, now: float | None = None, sla_h: float = 4.0) -> dict:
        """Everything the control-tower page draws, from a handful of indexed, windowed queries (cheap at 1M+ rows)."""
        with self._tx() as t:                  # one transaction: a round trip per query, not several, when the database is far away
            return self._live(t.q, now or time.time(), sla_h)

    def _live(self, q, now: float, sla_h: float) -> dict:
        h1, h24, bucket = now - 3600, now - 86400, "BIGINT" if self.pg else "INTEGER"
        one = lambda sql, a=(): (q(sql, a) or [{}])[0]
        inflight = {r["step"] or "queued": int(r["n"]) for r in q(
            "SELECT step, COUNT(*) AS n FROM claims WHERE status IN ('queued','processing') GROUP BY step")}
        failed = int(one("SELECT COUNT(*) AS n FROM claims WHERE status='failed'")["n"])
        stuck = int(one("SELECT COUNT(*) AS n FROM claims WHERE status='processing' AND lease_until<?", (now,))["n"])
        workers = int(one("SELECT COUNT(*) AS n FROM claims WHERE status='processing' AND lease_until>=?", (now,))["n"])
        wait = one("""SELECT COUNT(*) AS n, MIN(received_at) AS oldest,
                      COALESCE(SUM(CASE WHEN ?-received_at > ? THEN 1 ELSE 0 END),0) AS breached,
                      COALESCE(SUM(CASE WHEN ?-received_at > ? AND ?-received_at <= ? THEN 1 ELSE 0 END),0) AS at_risk
                      FROM claims WHERE status='ready' AND final_decision IS NULL""",
                    (now, sla_h * 3600, now, sla_h * 0.75 * 3600, now, sla_h * 3600))
        lanes = {r["lane"] or "?": int(r["n"]) for r in q(
            "SELECT lane, COUNT(*) AS n FROM claims WHERE status='ready' AND final_decision IS NULL GROUP BY lane")}
        rec = {int(r["m"]): int(r["n"]) for r in q(f"SELECT CAST(received_at/60 AS {bucket}) AS m, COUNT(*) AS n FROM claims "
                                                    "WHERE received_at>=? GROUP BY m", (h1,))}
        fin = {int(r["m"]): int(r["n"]) for r in q(f"SELECT CAST(finished_at/60 AS {bucket}) AS m, COUNT(*) AS n FROM claims "
                                                    "WHERE received_at>=? AND finished_at>=? GROUP BY m", (h24, h1))}
        m0 = int(now // 60)
        minutes = [{"m": m0 - 59 + i, "in": rec.get(m0 - 59 + i, 0), "out": fin.get(m0 - 59 + i, 0)} for i in range(60)]
        rate10 = sum(x["out"] for x in minutes[-10:]) / 10.0
        day = one("""SELECT COUNT(*) AS n, COALESCE(SUM(billed),0) AS billed, COALESCE(SUM(payable),0) AS payable,
                     COALESCE(SUM(cost_inr),0) AS cost FROM claims WHERE status='ready' AND received_at>=?""", (h24,))
        exposure = float(one("""SELECT COALESCE(SUM(billed),0) AS x FROM claims WHERE claim_id IN
                                (SELECT claim_id FROM claim_flags WHERE received_at>=?)""", (h24,))["x"])
        flags = {r["code"]: int(r["n"]) for r in q("SELECT code, COUNT(*) AS n FROM claim_flags WHERE received_at>=? GROUP BY code", (h24,))}
        ded = [{"clause": r["clause"], "amount": float(r["a"])} for r in q(
            "SELECT clause, SUM(amount) AS a FROM claim_deductions WHERE received_at>=? GROUP BY clause ORDER BY a DESC LIMIT 6", (h24,))]
        dec = {r["final_decision"]: int(r["n"]) for r in q(
            "SELECT final_decision, COUNT(*) AS n FROM claims WHERE decided_at>=? GROUP BY final_decision", (h24,))}
        agree = one("""SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN final_decision<>decision OR ABS(COALESCE(final_payable,0)-COALESCE(payable,0))>0.5
                       THEN 1 ELSE 0 END),0) AS ov FROM claims WHERE decided_at>=? AND officer<>?""", (h24, AUTO_OFFICER))
        mach = sorted(r["t"] for r in q("SELECT finished_at-received_at AS t FROM claims WHERE status='ready' AND finished_at IS NOT NULL "
                                        "ORDER BY received_at DESC LIMIT 300"))
        offt = sorted(r["t"] for r in q("SELECT decided_at-received_at AS t FROM claims WHERE decided_at>=? AND officer<>? ORDER BY decided_at DESC LIMIT 300", (h24, AUTO_OFFICER)))
        pct = lambda xs, p: xs[min(len(xs) - 1, int(p * (len(xs) - 1) + .5))] if xs else None
        chat = one("SELECT COUNT(*) AS n FROM intake_sessions WHERE updated>=?", (h24,))["n"]
        chat_sub = one("SELECT COUNT(*) AS n FROM claims WHERE source='chat' AND received_at>=?", (h24,))["n"]
        retries = int(one("SELECT COUNT(*) AS n FROM claims WHERE attempts>1 AND received_at>=?", (h24,))["n"])
        outbox = {r["state"]: int(r["n"]) for r in q("SELECT state, COUNT(*) AS n FROM outbox GROUP BY state")}
        feed = q("SELECT seq, ts, claim_id, actor, action FROM audit ORDER BY seq DESC LIMIT 14")
        recent = q("SELECT claim_id, patient, status, step, decision, final_decision FROM claims ORDER BY received_at DESC LIMIT 12")
        n_wait = int(wait["n"] or 0)
        return {
            "now": now, "sla_h": sla_h, "inflight": inflight, "failed": failed, "stuck": stuck, "active_workers": workers,
            "awaiting": {"n": n_wait, "oldest_age_s": (now - wait["oldest"]) if wait["oldest"] else 0,
                         "breached": int(wait["breached"] or 0), "at_risk": int(wait["at_risk"] or 0)},
            "lanes": lanes, "minutes": minutes,
            "rate_per_min": round(rate10, 2), "backlog": sum(inflight.values()),
            "eta_s": round(sum(inflight.values()) / rate10 * 60) if rate10 > 0 else None,
            "day": {"claims": int(day["n"] or 0), "billed": float(day["billed"]), "payable": float(day["payable"]), "cost_inr": float(day["cost"]),
                    "exposure": exposure, "decisions": dec},
            "flags": flags, "deductions": ded,
            "agreement": {"decided": int(agree["n"] or 0), "overrides": int(agree["ov"] or 0)},
            "machine_s": {"p50": pct(mach, .5), "p95": pct(mach, .95)}, "officer_s": {"p50": pct(offt, .5), "p95": pct(offt, .95)},
            "chat": {"sessions": int(chat or 0), "submitted": int(chat_sub or 0)}, "retries": retries, "outbox": outbox,
            "feed": [dict(r) for r in feed], "recent": [dict(r) for r in recent],
        }

    def find_by_patient(self, name: str, limit: int = 8, window_days: int = 400) -> list[dict]:
        """Claims for a patient by (first-)name prefix: an index range scan. A surname or mid-name match falls back to a
        bounded scan of the recent window, so it stays cheap at millions of rows."""
        n = " ".join(name.lower().split())
        cols = "claim_id, patient, status, decision, final_decision, lane, received_at, billed"
        rows = self._q(f"SELECT {cols} FROM claims WHERE lower(patient) LIKE ? ORDER BY received_at DESC LIMIT ?", (n + "%", limit))
        if len(rows) < limit:
            seen = {r["claim_id"] for r in rows}
            more = self._q(f"SELECT {cols} FROM claims WHERE received_at>=? AND lower(patient) LIKE ? ORDER BY received_at DESC LIMIT ?",
                           (time.time() - window_days * 86400, "% " + n + "%", limit))
            rows += [r for r in more if r["claim_id"] not in seen]
        return rows[:limit]

    # ------------------------------------------------------------------ blobs (used by DbStore)
    def blob_put(self, key: str, data: bytes, content_type: str = "") -> None:
        self._x("INSERT INTO blobs(key, data, content_type, size, created) VALUES(?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                "data=excluded.data, content_type=excluded.content_type, size=excluded.size, created=excluded.created",
                (key, data, content_type, len(data), time.time()))

    def blob_get(self, key: str) -> bytes | None:
        r = self._q("SELECT data FROM blobs WHERE key=?", (key,))
        return bytes(r[0]["data"]) if r else None

    def blob_exists(self, key: str) -> bool:
        return bool(self._q("SELECT 1 AS x FROM blobs WHERE key=?", (key,)))

    def blob_delete(self, key: str) -> bool:
        return self._x("DELETE FROM blobs WHERE key=?", (key,)) > 0

    def blob_iter(self, prefix: str):
        like = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        for r in self._q("SELECT key, created, size FROM blobs WHERE key LIKE ? ESCAPE '\\'", (like,)):
            yield r["key"], r["created"], r["size"]

    def find_by_policy(self, policy: str, limit: int = 20) -> list[dict]:
        return self._q("SELECT claim_id, patient, status, decision, final_decision, lane, received_at, billed, policy_number FROM claims "
                       "WHERE policy_number=? ORDER BY received_at DESC LIMIT ?", (policy.upper(), limit))

    def find_by_patient_policy(self, name: str, policy: str) -> list[dict]:
        return self._q("SELECT claim_id, patient, status, final_decision, officer FROM claims "
                       "WHERE policy_number=? AND lower(patient)=? ORDER BY received_at DESC LIMIT 5", (policy.upper(), " ".join(name.lower().split())))

    def patient_names(self, limit: int = 20000) -> list[str]:
        """Distinct recent patient names (lower-case) for typo-tolerant matching; cached for 30 s."""
        now = time.time()
        c = getattr(self, "_names_cache", None)
        if c and now - c[0] < 30:
            return c[1]
        rows = self._q("SELECT DISTINCT lower(patient) AS n FROM (SELECT patient FROM claims WHERE patient IS NOT NULL ORDER BY received_at DESC LIMIT ?) t", (limit,))
        names = [r["n"] for r in rows if r["n"]]
        self._names_cache = (now, names)
        return names

    # ------------------------------------------------------------------ intake sessions
    def intake_put(self, session_id: str, claim_id: str, state_json: str) -> None:
        self._x("""INSERT INTO intake_sessions(session_id, claim_id, state, updated) VALUES(?,?,?,?)
                   ON CONFLICT(session_id) DO UPDATE SET state=excluded.state, updated=excluded.updated""",
                (session_id, claim_id, state_json, time.time()))

    def intake_get(self, session_id: str, max_age_days: int = 0) -> str | None:
        """A chat, unless its last message is older than `max_age_days` (0 = no limit)."""
        oldest = time.time() - max_age_days * 86400 if max_age_days > 0 else 0
        r = self._q("SELECT state FROM intake_sessions WHERE session_id=? AND updated>=?", (session_id, oldest))
        return r[0]["state"] if r else None

    def chat_delete(self, session_id: str) -> None:
        self._x("DELETE FROM intake_sessions WHERE session_id=?", (session_id,))

    def chats_purge(self, max_age_days: int, dry_run: bool = False) -> int:
        """Delete expired chats. A chat that became a claim stays: it holds what the claimant declared."""
        if max_age_days <= 0:
            return 0
        where = "updated<? AND NOT EXISTS (SELECT 1 FROM claims c WHERE c.claim_id=intake_sessions.claim_id)"
        cutoff = (time.time() - max_age_days * 86400,)
        n = int(self._q(f"SELECT COUNT(*) AS n FROM intake_sessions WHERE {where}", cutoff)[0]["n"])
        if n and not dry_run:
            self._x(f"DELETE FROM intake_sessions WHERE {where}", cutoff)
        return n

    def intake_for_claim(self, claim_id: str) -> str | None:
        r = self._q("SELECT state FROM intake_sessions WHERE claim_id=? ORDER BY updated DESC LIMIT 1", (claim_id,))
        return r[0]["state"] if r else None

    # ------------------------------------------------------------------ event relay (the audit log IS the outbox)
    def relay_cursor(self, name: str) -> int:
        r = self._q("SELECT seq FROM relay_cursor WHERE name=?", (name,))
        return int(r[0]["seq"]) if r else 0

    def audit_after(self, seq: int, limit: int = 500) -> list[dict]:
        return self._q("SELECT seq, ts, claim_id, actor, action, hash FROM audit WHERE seq>? ORDER BY seq LIMIT ?", (seq, limit))

    def relay_lease(self, name: str, owner: str, ttl: float = 30.0) -> bool:
        """Only one relay process per sink publishes at a time; the others stand by and take over when the lease lapses."""
        now = time.time()
        with self._tx() as t:
            t.x("INSERT INTO relay_cursor(name, seq, updated) VALUES(?,0,?) ON CONFLICT(name) DO NOTHING", (name, now))
            return t.x("UPDATE relay_cursor SET owner=?, lease_until=? WHERE name=? AND (owner=? OR lease_until<?)",
                       (owner, now + ttl, name, owner, now)) == 1

    def relay_advance(self, name: str, seq: int, sent: int = 0, failed: int = 0) -> None:
        self._x("""INSERT INTO relay_cursor(name, seq, updated, sent, failed) VALUES(?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET seq=excluded.seq, updated=excluded.updated,
                     sent=relay_cursor.sent+excluded.sent, failed=relay_cursor.failed+excluded.failed""",
                (name, seq, time.time(), sent, failed))

    def relay_stats(self, name: str) -> dict:
        r = self._q("SELECT seq, updated, sent, failed FROM relay_cursor WHERE name=?", (name,))
        head = self._q("SELECT COALESCE(MAX(seq),0) AS m FROM audit")[0]["m"]
        c = r[0] if r else {"seq": 0, "updated": None, "sent": 0, "failed": 0}
        return {"cursor": int(c["seq"]), "head": int(head), "lag": int(head) - int(c["seq"]), "sent": int(c["sent"] or 0),
                "failed": int(c["failed"] or 0), "updated": c["updated"]}

    # ------------------------------------------------------------------ SOAP outbox
    def outbox_get(self, request_id: str) -> dict | None:
        r = self._q("SELECT * FROM outbox WHERE request_id=?", (request_id,))
        return r[0] if r else None

    def outbox_put(self, request_id: str, claim_id: str, decision: str, amount: int) -> None:
        now = time.time()
        self._x("INSERT INTO outbox(request_id, claim_id, decision, amount, state, created, updated) VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (request_id, claim_id, decision, amount, "pending", now, now))

    def outbox_update(self, request_id: str, **cols: Any) -> None:
        cols["updated"] = time.time()
        keys = ", ".join(f"{k}=?" for k in cols)
        self._x(f"UPDATE outbox SET {keys} WHERE request_id=?", (*cols.values(), request_id))

    # ------------------------------------------------------------------ aggregates
    # Dashboards never scan the claims table. Closed days come from `stats_daily` (one small row per day x decision x lane,
    # rebuilt idempotently); today is aggregated live from the `day` index. Missing days are built on first use.
    HIST_EDGES = (1, 2, 5, 10, 30, 60)
    _STAT_COLS = ("n", "billed", "payable", "cost", "b0", "b1", "b2", "b3", "b4", "b5", "b6", "decided", "overrides")

    @staticmethod
    def _day(ts: float) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(ts))

    def _stats_select(self) -> str:
        e = self.HIST_EDGES
        b = [f"SUM(CASE WHEN t<{e[0]} THEN 1 ELSE 0 END)"] + \
            [f"SUM(CASE WHEN t>={e[i - 1]} AND t<{e[i]} THEN 1 ELSE 0 END)" for i in range(1, len(e))] + \
            [f"SUM(CASE WHEN t>={e[-1]} THEN 1 ELSE 0 END)"]
        return ("SELECT day, COALESCE(decision,'') AS decision, COALESCE(lane,'') AS lane, COUNT(*) AS n, COALESCE(SUM(billed),0) AS billed, "
                "COALESCE(SUM(payable),0) AS payable, COALESCE(SUM(cost_inr),0) AS cost, "
                + ", ".join(f"COALESCE({x},0) AS b{i}" for i, x in enumerate(b)) +
                ", SUM(CASE WHEN final_decision IS NOT NULL AND officer<>'" + AUTO_OFFICER + "' THEN 1 ELSE 0 END) AS decided, "
                "SUM(CASE WHEN final_decision IS NOT NULL AND (final_decision<>decision OR final_payable<>payable) THEN 1 ELSE 0 END) AS overrides "
                "FROM (SELECT day, decision, lane, billed, payable, cost_inr, final_decision, final_payable, officer, "
                "COALESCE(finished_at-received_at, 0) AS t FROM claims WHERE status='ready' AND day{DAYCOND}) x GROUP BY day, decision, lane")

    def rebuild_stats_day(self, day: str) -> int:
        rows = self._q(self._stats_select().replace("{DAYCOND}", "=?"), (day,))
        now = time.time()
        with self._tx() as t:
            if self.pg:                                            # two people opening the screen at once must not both insert the day
                t.q("SELECT pg_advisory_xact_lock(hashtext(?))", ("stats:" + day,))
            t.x("DELETE FROM stats_daily WHERE day=?", (day,))
            if not rows:                                           # remember "this day is empty" so it is not rebuilt on every view
                rows = [{"day": day, "decision": "", "lane": "", **{c: 0 for c in self._STAT_COLS}}]
            t.xmany(f"INSERT INTO stats_daily VALUES(?,?,?,{','.join('?' * (len(self._STAT_COLS)))},?)",
                    [(r["day"], r["decision"], r["lane"], *[r[c] or 0 for c in self._STAT_COLS], now) for r in rows])
        return len(rows)

    def refresh_recent_stats(self, days: int = 7) -> None:
        """Housekeeping: rebuild the last few days (late decisions, retries) so closed-day rollups stay current."""
        for i in range(days):
            self.rebuild_stats_day(self._day(time.time() - i * 86400))

    MAX_WINDOW_DAYS = 400

    def _window_stats(self, since: float) -> list[dict]:
        from datetime import date, timedelta
        since = max(since, time.time() - self.MAX_WINDOW_DAYS * 86400)
        first, today = self._day(since), self._day(time.time())
        d0, d1 = date.fromisoformat(first), date.fromisoformat(today)
        days = [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
        closed = [d for d in days if d != today]
        have = {r["day"] for r in self._q(f"SELECT DISTINCT day FROM stats_daily WHERE day>=? AND day<?", (first, today))}
        for d in closed:
            if d not in have:
                self.rebuild_stats_day(d)
        rows = self._q("SELECT * FROM stats_daily WHERE day>=? AND day<?", (first, today)) if closed else []
        rows += self._q(self._stats_select().replace("{DAYCOND}", "=?"), (today,))
        return [r for r in rows if r["decision"] or r["lane"] or r["n"]]

    def analytics(self, since: float) -> dict:
        rows = self._window_stats(since)
        sum_ = lambda k: sum(float(r[k] or 0) for r in rows)
        grp = lambda col: {k: int(sum(r["n"] for r in rows if r[col] == k)) for k in {r[col] for r in rows} if k}
        daily: dict[str, int] = {}
        for r in rows:
            daily[r["day"]] = daily.get(r["day"], 0) + int(r["n"])
        e = self.HIST_EDGES
        labels = [f"<{e[0]}s"] + [f"<{x}s" for x in e[1:]] + [f">={e[-1]}s"]
        hist = [{"label": labels[i], "n": int(sum(r[f"b{i}"] or 0 for r in rows))} for i in range(len(labels))]
        first = self._day(since)
        flags = {r["code"]: int(r["n"]) for r in self._q(
            "SELECT code, COUNT(*) AS n FROM claim_flags WHERE received_at>=? GROUP BY code", (since,))}
        clauses = [{"clause": r["clause"], "amount": round(r["amount"]), "lines": int(r["lines"])} for r in self._q(
            "SELECT clause, SUM(amount) AS amount, SUM(lines) AS lines FROM claim_deductions WHERE received_at>=? "
            "GROUP BY clause ORDER BY SUM(amount) DESC LIMIT 10", (since,))]
        recent = self._q("SELECT timings FROM claims WHERE status='ready' AND received_at>=? ORDER BY received_at DESC LIMIT 1000", (since,))
        return {"totals": {"n": int(sum_("n")), "billed": sum_("billed"), "payable": sum_("payable"), "cost": sum_("cost")},
                "decisions": grp("decision"), "lanes": grp("lane"), "flags": flags, "clauses": clauses, "time_hist": hist,
                "daily": dict(sorted(daily.items())), "timings_sample": [json.loads(r["timings"]) for r in recent if r["timings"]]}

    def metrics(self, since: float) -> dict:
        rows = self._window_stats(since)
        times = [r["t"] for r in self._q("SELECT finished_at-received_at AS t FROM claims WHERE status='ready' AND received_at>=? "
                                         "ORDER BY received_at DESC LIMIT 20000", (since,))]       # recent sample for percentiles
        dec = [r["t"] for r in self._q("SELECT decided_at-finished_at AS t FROM claims WHERE final_decision IS NOT NULL AND officer<>? AND received_at>=? "
                                       "ORDER BY received_at DESC LIMIT 20000", (AUTO_OFFICER, since))]
        auto = int(self._q("SELECT COUNT(*) AS n FROM claims WHERE officer=? AND received_at>=?", (AUTO_OFFICER, since))[0]["n"])
        grp = lambda col: {k: int(sum(r["n"] for r in rows if r[col] == k)) for k in {r[col] for r in rows} if k}
        by_status = {"ready": int(sum(r["n"] for r in rows))}
        for st in ("queued", "processing", "failed"):
            c = int(self._q("SELECT COUNT(*) AS n FROM claims WHERE status=?", (st,))[0]["n"])
            if c:
                by_status[st] = c
        return {"claims": sum(by_status.values()), "by_status": by_status, "by_decision": grp("decision"), "by_lane": grp("lane"),
                "queue_depth": self.queue_depth(), "auto_decided": auto, "times": times, "decision_times": dec,
                "decided": int(sum(r["decided"] or 0 for r in rows)), "overrides": int(sum(r["overrides"] or 0 for r in rows))}
