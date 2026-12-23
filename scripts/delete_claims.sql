-- Deletes the named claims with their documents, tickets and chats, and keeps the others. Used by .github/workflows/reset-data.yml.
-- psql -v ON_ERROR_STOP=1 -v expected='CLM004 CLM008' -v keep='CLM031' -f scripts/delete_claims.sql
-- Stops without changing anything if the two lists together are not exactly the claims in the database, if a claim is in both,
-- or if one to delete was decided by a person, is being processed or is on legal hold.
-- The audit log is kept whole: it is a hash chain, and removing entries would break it.
\set QUIET on
BEGIN;
LOCK TABLE claims, claim_files, pages, blobs, intake_sessions IN ACCESS EXCLUSIVE MODE;
CREATE TEMP TABLE gone ON COMMIT DROP AS SELECT unnest(regexp_split_to_array(trim(:'expected'), '\s+')) AS id;
CREATE TEMP TABLE kept ON COMMIT DROP AS SELECT unnest(regexp_split_to_array(trim(:'keep'), '\s+')) AS id;
DO $$
DECLARE odd text;
BEGIN
  SELECT string_agg(id, ' ') INTO odd FROM (SELECT id FROM gone INTERSECT SELECT id FROM kept) d;
  IF odd IS NOT NULL THEN RAISE EXCEPTION 'nothing deleted: in both lists: %', odd; END IF;
  SELECT string_agg(id, ' ') INTO odd FROM (
    (SELECT claim_id AS id FROM claims EXCEPT (SELECT id FROM gone UNION SELECT id FROM kept)) UNION
    ((SELECT id FROM gone UNION SELECT id FROM kept) EXCEPT SELECT claim_id FROM claims)) d;
  IF odd IS NOT NULL THEN RAISE EXCEPTION 'nothing deleted: the named claims and the claims in the database differ: %', odd; END IF;
  SELECT string_agg(claim_id, ' ') INTO odd FROM claims WHERE claim_id IN (SELECT id FROM gone)
    AND ((final_decision IS NOT NULL AND officer IS DISTINCT FROM 'Officer agent') OR coalesce(legal_hold, 0) <> 0 OR status IN ('queued', 'processing'));
  IF odd IS NOT NULL THEN RAISE EXCEPTION 'nothing deleted: decided by a person, in progress or on legal hold: %', odd; END IF;
END $$;
DELETE FROM pages WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM claim_files WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM bills WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM bill_pages WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM claim_flags WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM claim_deductions WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM kb_prescriptions WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM kb_pages WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM outbox WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM tickets WHERE claim_id IN (SELECT id FROM gone);
DELETE FROM intake_sessions WHERE claim_id IS NULL OR claim_id NOT IN (SELECT id FROM kept);
DELETE FROM stats_daily;                                                  -- built again from the claims that are left
DELETE FROM claims WHERE claim_id IN (SELECT id FROM gone);
-- files are shared by content: one goes only when no claim that is left uses it. Reading results (ocr/) are a cache.
DELETE FROM blobs WHERE (key LIKE 'originals/%' AND key NOT IN (SELECT key FROM claim_files))
  OR (key LIKE 'pages/%' AND key NOT IN (SELECT image_key FROM pages WHERE image_key IS NOT NULL))
  OR (key LIKE 'analysis/%' AND key NOT IN (SELECT analysis_key FROM claims WHERE analysis_key IS NOT NULL))
  OR key LIKE 'ocr/%' OR key LIKE 'parts/%';
SELECT 'claims left: ' || count(*) FROM claims;
COMMIT;
\echo deleted
