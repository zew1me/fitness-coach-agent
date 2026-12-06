# Activity-source backfill operator runbook

> **Historical.** The backfill completed in both hosted environments. #533 PR C
> (`20261206030000_activity_sources_contract.sql`) dropped the backfill RPCs, the progress table
> and the legacy-insert trigger, and removed the `tools/activity-sources-backfill/` CLI. The
> commands and queries below no longer run against a migrated database. This page is kept for
> the record of how the gate was evaluated; see
> [migration history](supabase-migration-history.md#20261206030000--activity-sources-contract-step-2026-12-06).

Issue #533, Phase 1 / PR B of [the materialization design](ACTIVITY_MATERIALIZATION_DESIGN.md).
This tool captures historical inputs; it does **not** merge activities, recompute load, download
files, change presentation, or perform the gated PR C contract step.

## Current boundary

- PR A (#534) installed the shadow writer and temporary legacy-insert capture trigger.
- Migration `20261104061335_activity_sources_backfill.sql` defines the progress singleton and
  preflight/batch/verify RPCs. Its exact applied SQL was restored to `main` in `998e52e`; do not
  modify that historical migration to change an already-deployed function.
- Forward migration `20261129231921_activity_sources_backfill_file_identity.sql` updates the
  batch and verifier rules for Phase 2a without running either RPC or changing stored state.
- This CLI invokes those RPCs. SQL, not local files, owns the checkpoint. Each Supabase project
  has independent progress. Migration installation is **not** evidence that the backfill ran.
- PR C remains gated on separately recorded completion and absence of legacy-trigger captures
  in **both** environments. The trigger, direct-insert privileges, and progress table remain intact.

## Installation and target selection

```bash
uv sync --package fitness-coach-activity-sources-backfill
uv run --package fitness-coach-activity-sources-backfill activity-sources-backfill --help
```

Use an operator service-role credential, never an athlete JWT or a browser key. Load
`BACKFILL_SERVICE_ROLE_KEY` from your private environment/secret manager; do not put its value on
the command line, in a ticket, or in a transcript. The tool does not load `.env.local`, infer a
linked project, or accept a credential flag.

Set `BACKFILL_SUPABASE_URL` to the **reviewed** Supabase origin, or supply `--url`. Every command
requires `--confirm-target` matching its exact host (including port when present):

```bash
# Replace the placeholder after reviewing the environment; no key is shown here.
export BACKFILL_SUPABASE_URL=https://REVIEWED_PROJECT_REF.supabase.co
uv run --package fitness-coach-activity-sources-backfill activity-sources-backfill \
  --confirm-target REVIEWED_PROJECT_REF.supabase.co preflight
```

HTTPS is required except for loopback local testing. Redirects and ambient HTTP proxies are
not followed, so the service-role credential is sent only to the explicitly selected origin.
Preview and production must be reviewed and operated separately. Before any remote migration,
follow [the Supabase brief](cli-tools/supabase.md), inspect migration history and a dry run, and
obtain approval for that environment. This CLI never applies migrations.

**All three commands write state.** `preflight` records `preflight_at`; `verify` can rewind the
cursor and change completion markers. Neither is a read-only/dry-run command. Target confirmation
acknowledges the selected database; it does not replace the human rollout approval.

## Preflight, run, verify

`preflight` checks all legacy source mappings and Intervals identities. Unknown sources (including
`file_upload`), malformed `intervals:{id}` keys, or duplicate parsed identities per user abort.
Investigate the data privately; do not relabel unknown values or delete rows just to pass.

```bash
uv run --package fitness-coach-activity-sources-backfill activity-sources-backfill \
  --confirm-target REVIEWED_PROJECT_REF.supabase.co run --batch-size 500 --max-batches 10000

uv run --package fitness-coach-activity-sources-backfill activity-sources-backfill \
  --confirm-target REVIEWED_PROJECT_REF.supabase.co verify
```

`run` always repeats preflight before starting a batch, even on a resumed invocation. It:

1. Locks and captures activity rows in `(created_at, id)` order in bounded transactions.
2. Lets SQL commit each batch's sources and checkpoint together; deterministic source IDs and
   conflict comparisons prevent duplicate capture. A conflicting existing source stops the run
   rather than overwriting immutable evidence.
3. Calls global verification after the cursor drains, requiring two clean verification passes.
4. Resumes batching if verification finds a historical hole and rewinds the checkpoint. Missing
   sources also count as live-source errors; they are repaired by capture, not source deletion.
5. Stops on conflicting evidence, RPC failure, or the batch budget. It never silently clears a
   checkpoint, changes privileges, or removes the legacy trigger.

### Phase 2a file identity

Historical bootstrap inserts still write `content_hash = NULL`. An existing non-null hash is
compatible only if it is 64 lowercase hexadecimal characters and `activities.source` is
`fit_upload`, `gpx_upload`, or `tcx_upload`. This matches the deployed writer's hash contract:
it builds the same bootstrap row and adds the optional hash. The database can check the stored
source label, matching source mapping, and evidence consistency. It cannot prove that the writer
created the row, that the upload was parsed as a recording, or that the hash matches the original
bytes. The app distinguishes recordings from courses before writing; the database has no separate
proof of that classification. Neither timestamps nor an object key prove provenance.

Verification still checks ownership, attachment to the original activity, source mapping, object
key, external ID, captured-field round trip, recording time, and fingerprint. It uses captured
fields rather than today's mutable projection. The batch RPC is stricter: it compares every
non-timestamp field to the bootstrap row derived from the locked activity, allowing a writer-valid
hash as the only difference. It leaves the existing source unchanged. A projection edit or any
other mismatch still aborts the whole batch. Do not rewrite captured fields or reset progress to
bypass this guard; later projection drift belongs to Phase 3.

Output is JSONL with aggregate preflight counts, batch counts, and verification results. Row
payloads, raw RPC error bodies, cursor IDs, and credentials are not printed. Treat even aggregate
operator logs as private. Exit codes: **0** successful command/completed run; **1** RPC failure,
incomplete verification, conflict, or batch-budget exhaustion; **2** invalid configuration/options.
A standalone first clean `verify` can return 1 because completion needs a second clean pass.

## Read-only status check (completed environments)

The CLI has no read-only command. To collect gate evidence without mutating anything, run
this query in a `begin read only` transaction (Supabase SQL editor or the reviewed project's
MCP `execute_sql`). It mirrors the verifier's hole, live-source, and capture checks without
running preflight or touching the progress row. `rerun_conflicts` counts rows in the current batch
scan range whose existing sources the batch would reject. A zero count does not rule out conflicts
on earlier rows that verification may bring back into range by rewinding the checkpoint.

The query uses the Phase 2a-compatible rules even before `20261129231921` is applied. Until then,
the deployed RPCs still reject any existing non-null hash. `phase_2a_compatibility_installed` checks
for that exact migration, not just the latest version.

```sql
begin read only;
select
  clock_timestamp() as observed_at,
  (select jsonb_build_object('drained_at', drained_at, 'clean_passes', clean_passes,
     'completed_at', completed_at, 'processed_rows', processed_rows)
     from public.activity_sources_backfill_progress) as progress,
  (select count(*) from public.activities) as activities,
  (select count(*) from public.activities a, public.activity_sources_backfill_progress p
     where p.last_created_at is null or (a.created_at, a.id) > (p.last_created_at, p.last_id))
     as rows_after_checkpoint,
  (select count(*) from public.activities a left join public.activity_sources s on s.id = a.id
     where s.id is null) as holes,
  (select count(*) from (select a.id from public.activities a
     left join public.activity_sources s on s.activity_id = a.id and s.retired_at is null
     group by a.id having count(s.id) <> 1) x) as live_source_errors,
  (select count(*) from public.activities a join public.activity_sources s on s.id = a.id
     cross join lateral public.activity_legacy_source_mapping(a.source) m
     cross join lateral jsonb_populate_record(null::public.activities, s.fields) captured
     where s.user_id is distinct from a.user_id
       or s.activity_id is distinct from a.id or s.origin_activity_id is distinct from a.id
       or s.retired_at is not null
       or (s.content_hash is not null
           and (a.source in ('fit_upload', 'gpx_upload', 'tcx_upload')
                and s.content_hash ~ '^[0-9a-f]{64}$') is not true)
       or s.provider is distinct from m.provider or s.ingest_format is distinct from m.ingest_format
       or s.object_key is distinct from a.source_file_key
       or s.external_id is distinct from case when a.source = 'intervals_sync'
            then public.activity_intervals_external_id(a.source_file_key) end
       or s.fields is distinct from public.activity_projection_fields(captured)
       or s.recorded_at is distinct from captured.started_at
       or s.payload_fingerprint is distinct from public.activity_payload_fingerprint(
            captured.sport, captured.started_at, captured.duration_seconds,
            captured.distance_meters)) as capture_errors,
  (select count(*) from public.activities a
     join public.activity_sources s on s.id = a.id
     cross join public.activity_sources_backfill_progress p
     -- Same cursor predicate as the batch RPC: a rerun only re-scans rows after the checkpoint.
     where (p.last_created_at is null or (a.created_at, a.id) > (p.last_created_at, p.last_id))
       and ((s.content_hash is not null
             and (a.source in ('fit_upload', 'gpx_upload', 'tcx_upload')
                  and s.content_hash ~ '^[0-9a-f]{64}$') is not true)
            or (to_jsonb(s) - 'created_at' - 'updated_at' - 'content_hash') is distinct from
               (to_jsonb(public.activity_bootstrap_source(a))
                - 'created_at' - 'updated_at' - 'content_hash'))) as rerun_conflicts,
  exists (select 1 from supabase_migrations.schema_migrations
     where version = '20261129231921') as phase_2a_compatibility_installed,
  (select max(version) from supabase_migrations.schema_migrations) as latest_migration;
rollback;
```

`rows_after_checkpoint` can be non-zero in a completed environment: rows created after the
backfill drained may already have been captured by the shadow writer or legacy trigger.
`processed_rows` counts rows processed by batches, not distinct activities. Verification can
rewind the checkpoint without resetting that count, so replay can count rows again. Do not
require `processed_rows + rows_after_checkpoint` to equal `activities`. Check for zero holes,
live-source errors, and capture errors instead.

On 2026-11-29, the old production query reported three capture errors and three rerun conflicts
with 215 activities, two clean passes recorded, and no holes or live-source errors. The read-only
diagnostic found three canonical hashes on supported file sources with no other capture or batch
comparison mismatch. This explains the flags under the old rules; the diagnostic did not rehash
original files. Shared preview was complete and clean but did not exercise the hashed case.

A 2026-12-06 read-only recheck found 11 production rows flagged by the old rules and zero
errors under the hash-aware rules. Both hosted projects already had `20261129231921` installed
and retained their original completion markers. No row repair or hosted backfill rerun is needed.
See the [migration history](supabase-migration-history.md#20261129231921--backfill-compatibility-with-exact-file-identity-2026-11-29).

For legacy-capture telemetry, query the project's `postgres_logs` with an **explicit**
`iso_timestamp_start`/`iso_timestamp_end` (each query covers at most 24 hours; repeat per day
of the observation window). Include the total `postgres_logs` row count as a stream-health
check. A nonzero total shows the stream contains logs, not that it captures the trigger's
`LOG` message:

```sql
select count(*) as all_postgres_logs,
  countIf(positionCaseInsensitive(toString(event_message),
    'legacy activities insert captured by bootstrap trigger') > 0) as legacy_captures
from logs where source = 'postgres_logs'
```

### Do not re-run `run` in a completed environment

Once `completed_at` is set, use the read-only check above instead of `run` or `verify`. A
re-run re-scans rows after the old checkpoint. A later projection edit (RPE, notes, TSS) can
still make the batch's deterministic-source comparison fail closed with `Backfill source conflict`. The abort is
atomic (the progress row, including `completed_at`, is unchanged — covered by
`test_rerun_after_completion_aborts_atomically_on_edited_shadow_row`), but it is noise, and a
batch that _does_ process rows clears `completed_at` until two new clean passes. Even a healthy
`verify` can refresh `completed_at`. For actual hole repair, follow the recovery rules below.

## Interruption and recovery

Ctrl-C, process termination, or a request timeout does not invalidate the database checkpoint.
An interrupted transaction rolls back both source inserts and the cursor. A response lost after
commit leaves the advanced cursor in the database. The tool does not blindly retry an
ambiguous RPC within the current process. **Before resuming, run the
[read-only status check](#read-only-status-check-completed-environments)**. The counts alone do
not authorize a retry: if `phase_2a_compatibility_installed` is false, stop and follow the rollout
checklist rather than retrying against the old RPCs. Otherwise use the first matching rule:

1. `capture_errors` non-zero, or `live_source_errors` non-zero with no holes: **do not rerun**.
   Investigate privately. `run` checks for these errors only after batching drains, so it may
   write before it reports them. Capture errors take priority even when holes remain.
2. `completed_at` set and no holes: **stop**. Final verification may have committed even if
   its response was lost.
3. `rerun_conflicts` non-zero: **do not rerun**. Investigate privately before resuming, even
   if holes remain. A batch that reaches a conflicting row will abort rather than overwrite it.
4. `holes` non-zero: **start or resume `run`**, even if `completed_at` is still set. Use `run`
   even if the interrupted command was `verify` or `preflight`: neither processes batches to
   capture holes. A hole repair that timed out before its first batch committed can leave
   completion set while the holes still need capturing.
5. Interrupted `verify` and `drained_at` unset: **start or resume `run`**, even with no holes.
   Only a batch that finds no more rows sets `drained_at`; repeating `verify` cannot finish.
6. Otherwise: **retry the interrupted command**. If the scan is already drained, standalone
   `verify` can finish the remaining clean passes without running another batch.

`--timeout` (global option, default 60 seconds) controls each RPC; reduce `--batch-size` if
transactions exceed it. Source inserts and checkpointing remain atomic regardless of the client timeout.

`--max-batches` bounds work per invocation; continuously arriving/backdated rows cannot make one
invocation run forever. Hitting the budget exits 1 with progress preserved. Resume after review.

## Rollout record / contract gate

### Phase 2a compatibility rollout

1. Rehearse on disposable local data: a completed checkpoint, at least one null-hash bootstrap
   source, and hashed FIT/GPX/TCX sources created through the real writer. Run the updated status
   query before and after applying the migration locally. Check zero errors and unchanged source
   rows and completion marker; exercise verification and hole repair separately. Shared preview's
   clean result alone does not prove this case.
2. Before publishing a migration branch, confirm the GitHub integration will not auto-apply it
   to a hosted database. After review, obtain separate approval for the preview migration. Check
   the target and migration dry run. Capture read-only status, apply only the reviewed migration,
   and repeat the query. Confirm `phase_2a_compatibility_installed` is now true.
3. After preview passes, obtain separate production approval and repeat the same read-only
   before/after checks. Confirm zero holes, live-source errors, capture errors, and rerun conflicts;
   confirm the previously flagged hash-only rows are accepted and `completed_at` is unchanged.
   Stop and investigate unexpected differences. Do not run any backfill RPC on completed targets.

### PR C remains separately gated

Record each environment's actual results in [migration history](supabase-migration-history.md):

| Evidence                                            | Required before PR C                                                                                                                |
| --------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| Correct linked project / applied migration versions | Explicitly checked per environment                                                                                                  |
| Backfill checkpoint                                 | `completed_at` is non-null                                                                                                          |
| Global verification                                 | Zero holes, zero live-source errors, zero capture errors; two clean passes                                                          |
| Legacy-insert telemetry                             | Trigger message shown to reach each hosted log pipeline, then zero captures over a reviewed multi-day deployment observation window |
| Writer deployment                                   | Every deployed ingestion writer uses the shadow RPC                                                                                 |
| Direct-insert test fixtures                         | Converted to the RPC before revocation                                                                                              |

Before counting a zero-capture window, confirm the logging configuration in **each** hosted
project and find a known `activity_sources: legacy activities insert captured by bootstrap trigger`
message through the same query, or provide equivalent end-to-end evidence that the pipeline
captures that message. Then review a separate multi-day observation window with no captures.
A local positive test or a nonzero total log count does not satisfy the hosted check. If evidence
is missing, keep PR C blocked; do not generate a hosted test write without separate approval.

Do not substitute “migration applied” or “deploy requested” for these checks. PR C must revoke
application direct INSERT first, then drop the trigger and progress table, in a separately
reviewed migration. Keep #533 open until its independently gated phases and rollout are complete.

## Local tests

Use a disposable local Supabase stack, not a hosted project. The direct-Postgres test helper
refuses non-loopback targets; `LOCAL_SUPABASE_DB_URL` can select a separate local test port.
The normal `bun run db:reset` **destroys local data**: check which local stack is selected first.
Export local-only `SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` for the live API tests.

```bash
uv run pytest tools/activity-sources-backfill/tests/
bun run db:reset
bun run test:db
uv run pytest
uv run ruff check .
uv run ty check
uv run vulture
bun run check
```

Workspace registration puts CLI tests and type/lint checks under the existing root CI and hooks.
The dedicated backfill suite exercises PostgreSQL transactions, grants, and row-lock races; mocks
alone cannot establish the backfill invariants.
