"""Retention. Three classes of data with different rules:

  originals   immutable, content-addressed uploads. The legal record: kept RETAIN_ORIGINALS_DAYS after the claim is
              decided (default about 7 years), unless a legal hold is set. A blob shared by several claims (the same
              file submitted twice) is deleted only when no unpurged claim still references it.
  derived     page JPEGs and OCR results. Regenerable from the original, so they are a cache with a short TTL
              (pages 90 days, OCR 14 days). A page that is needed again is re-rendered on demand.
  chats       claimant and assistant conversations: CHAT_HISTORY_DAYS after the last message (default 30), except a chat that
              became a claim, which is part of that claim's record.
  evidence    results, analysis documents, audit chain. Never deleted by this job.

Run `python -m app.retention [--dry-run]` from cron / a scheduled container, or set RETENTION_INTERVAL_H on workers.
On S3 the derived-data TTLs can equally be bucket lifecycle rules (see docs/OPERATIONS.md); this job is the portable form.
"""
from __future__ import annotations

import argparse
import json
import time

DAY = 86400.0


def run_retention(ctx, now: float | None = None, dry_run: bool = False) -> dict:
    now = now or time.time()
    repo, blobs, st = ctx.repo, ctx.blobs, ctx.settings
    out = {"dry_run": dry_run, "derived_deleted": {}, "originals_deleted": 0, "claims_purged": 0, "kept_by_hold_or_reference": 0}

    for prefix, days in (("pages/", st.retain_pages_days), ("ocr/", st.retain_ocr_days)):
        n = 0
        if days > 0:
            cutoff = now - days * DAY
            for key, mtime, _size in list(blobs.iter(prefix)):
                if mtime < cutoff:
                    n += 1
                    if not dry_run:
                        blobs.delete(key)
        out["derived_deleted"][prefix] = n

    if st.retain_originals_days > 0:
        cutoff = now - st.retain_originals_days * DAY
        while True:
            batch = repo._q(
                "SELECT claim_id FROM claims WHERE purged_at IS NULL AND legal_hold=0 AND "
                "((final_decision IS NOT NULL AND decided_at<?) OR (status='failed' AND finished_at<?)) "
                "ORDER BY received_at LIMIT 500", (cutoff, cutoff))
            if not batch:
                break
            for r in batch:
                cid = r["claim_id"]
                keys = [k["key"] for k in repo._q("SELECT key FROM claim_files WHERE claim_id=?", (cid,))]
                deleted = 0
                for key in keys:
                    shared = repo._q(
                        "SELECT 1 AS x FROM claim_files f JOIN claims c ON c.claim_id=f.claim_id "
                        "WHERE f.key=? AND f.claim_id<>? AND (c.purged_at IS NULL OR c.legal_hold=1) LIMIT 1", (key, cid))
                    if shared:
                        out["kept_by_hold_or_reference"] += 1
                        continue
                    if not dry_run:
                        blobs.delete(key)
                    deleted += 1
                out["originals_deleted"] += deleted
                out["claims_purged"] += 1
                if not dry_run:
                    repo.update(cid, purged_at=now)
                    repo.audit(cid, "retention", "retention.purged", {"originals": deleted, "older_than_days": st.retain_originals_days})
            if dry_run:
                break                        # a dry run would loop forever on the same batch

    out["chats_deleted"] = repo.chats_purge(st.chat_history_days, dry_run)

    if not dry_run:
        out["audit_checkpoint"] = repo.audit_checkpoint()
        repo.audit(None, "retention", "retention.run", {k: v for k, v in out.items() if k != "audit_checkpoint"})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Apply the data-retention policy")
    ap.add_argument("--dry-run", action="store_true", help="count what would be deleted, delete nothing")
    a = ap.parse_args()
    from .config import get_settings
    from .pipeline import build_context

    ctx = build_context(get_settings())
    print(json.dumps(run_retention(ctx, dry_run=a.dry_run), indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
