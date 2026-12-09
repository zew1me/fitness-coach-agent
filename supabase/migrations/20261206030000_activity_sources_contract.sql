-- Activity materialization (#397), Phase 1 contract step (#533 PR C).
--
-- After this migration, create_activity_with_source() is the only way to create an activity
-- row from an application role, so every new activity is written together with its
-- bootstrap source. The order matters: revoke first, so a writer that was missed fails
-- loudly with 42501 instead of silently writing an activity with no source once the capture
-- trigger is gone. Then drop the temporary legacy-insert trigger, then the one-shot
-- historical backfill state.
--
-- Gate evidence (both hosted projects, recorded in docs/supabase-migration-history.md):
-- the backfill completed with two clean passes and zero holes, and pg_stat_statements, which
-- had not been reset or evicted any statements since mid-October, showed no direct
-- `insert into activities` after the RPC writer shipped. Hosted postgres_logs keeps only about
-- a day of history, so the LOG-line telemetry could not cover a multi-day window. Do not apply
-- this migration to an environment whose gate evidence has not been reviewed.
--
-- create_activity_with_source() is SECURITY DEFINER and owned by postgres. It inserts with
-- its owner's privileges, so the revoke does not affect it. It still sets the
-- transaction-local app.activity_source_bootstrap marker. With the trigger gone, nothing
-- reads that marker, so leaving it is harmless; changing the RPC is out of scope here.

-- (1) No application role may insert activities directly. UPDATE and DELETE are unchanged.
revoke insert on table public.activities from public, anon, authenticated, service_role;

-- (2) The legacy-insert capture trigger has nothing left to capture.
drop trigger activities_capture_legacy_source on public.activities;
drop function public.activities_capture_legacy_source();

-- (3) The historical backfill is complete in every environment. Its PL/pgSQL bodies are not
-- dependency-tracked, so the RPCs are dropped explicitly before the table they read.
drop function public.activity_sources_backfill_preflight();
drop function public.activity_sources_backfill_batch(integer);
drop function public.activity_sources_backfill_verify();
drop table public.activity_sources_backfill_progress;
-- This index existed only for the backfill's (created_at, id) keyset cursor.
drop index public.activities_backfill_keyset_idx;
