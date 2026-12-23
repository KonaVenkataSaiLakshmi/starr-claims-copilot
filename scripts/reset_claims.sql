-- Empties every claim, document, chat and audit record; the tables and schema version stay. Used by .github/workflows/reset-data.yml.
-- psql -v ON_ERROR_STOP=1 -v expected='CLM004 CLM008' -f scripts/reset_claims.sql
-- Stops without changing anything if the claims are not exactly the ones named, or if one has an officer's decision or a legal hold.
\set QUIET on
BEGIN;
LOCK TABLE claims, intake_sessions IN ACCESS EXCLUSIVE MODE;
SELECT set_config('reset.expected', :'expected', true) \g /dev/null
DO $$
DECLARE named text[] := regexp_split_to_array(trim(current_setting('reset.expected')), '\s+'); odd text;
BEGIN
  SELECT string_agg(id, ' ') INTO odd FROM (
    (SELECT claim_id AS id FROM claims EXCEPT SELECT unnest(named)) UNION (SELECT unnest(named) EXCEPT SELECT claim_id FROM claims)) d;
  IF odd IS NOT NULL THEN RAISE EXCEPTION 'nothing deleted: the named claims and the claims in the database differ: %', odd; END IF;
  SELECT string_agg(claim_id, ' ') INTO odd FROM claims WHERE final_decision IS NOT NULL OR coalesce(legal_hold, 0) <> 0;
  IF odd IS NOT NULL THEN RAISE EXCEPTION 'nothing deleted: decided or on legal hold: %', odd; END IF;
END $$;
TRUNCATE claims, pages, claim_files, bills, bill_pages, claim_flags, claim_deductions, outbox, stats_daily, audit_checkpoints, audit,
  intake_sessions, relay_cursor, kb_prescriptions, kb_pages, blobs, tickets RESTART IDENTITY;
COMMIT;
\echo cleared
