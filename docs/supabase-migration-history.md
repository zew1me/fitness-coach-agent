# Supabase Migration History

## Canonical migration sequence

- `0001_schema.sql` — initial application schema
- `0002_nutrition.sql` — nutrition tracking
- `0003_fitness_thresholds.sql` — threshold provenance
- `0004_chat_messages_parts.sql` — AI SDK message-parts persistence
- `20260624055541_specialization_pct_nullable.sql` — nullable sport specialization for multi-sport athletes
- `20260625172251_chat_model_state.sql` — private, versioned Agents SDK replay state and turn leases
- `20260626000000_activity_summary.sql` — rich activity summary persistence
- `20260702000000_agent_emails.sql` — inbound agent email storage for autonomous preview testing
- `20260703000000_plan_workout_completion.sql` — `plan_workouts.completion_source` provenance plus a partial index for unconfirmed (past, still `scheduled`) workout lookups
- `20260703090000_remove_pending_tool_outputs_from_model_state.sql` — one-time cleanup of alpha placeholder tool outputs from durable replay state
- `20260703094500_remove_tool_calls_from_model_state.sql` — one-time cleanup of all alpha tool-call items from durable replay state
- `20260703110000_plan_workout_atomic_rpc.sql` — service-role RPCs that atomically maintain plan workout/activity links
- `20260706000000_create_training_plan_atomic.sql` — service-role RPC for atomic active training plan creation
- `20260707000000_threshold_recalibration_candidates.sql` — athlete-reviewed threshold candidates and atomic candidate creation
- `20260708000000_intervals_connections.sql` — encrypted Intervals.icu OAuth connection storage
- `20260714120000_remove_lingering_superseded_plan_workouts.sql` — one-time cleanup of lingering future scheduled workouts on non-active plans (pre-#312)
- `20260714130000_activities_intervals_source.sql` — adds `'intervals_sync'` to `activities_source_check` for intervals.icu activity sync (#338)
- `20260715035133_atomic_recalibration_candidate_decision.sql` — service-role RPC for atomic candidate decisions and threshold replacement
- `20260716000000_intervals_sync_idempotency.sql` — unique generated key for idempotent Intervals activity imports (#338)
- `20260719000000_replace_intervals_connection_atomic.sql` — service-role RPC for atomic Intervals.icu connection replacement
- `20260721000000_update_goal_course_profile_notes_atomic.sql` — service-role RPC for atomic course-profile note merging
- `20260806003910_unlink_plan_workout_from_activity_atomic.sql` — service-role RPC for atomic bidirectional workout/activity unlinking
- `20260816191358_rls_and_security.sql` — RLS coverage for public tables and a fixed search path for `set_updated_at`
- `20260920021259_restore_service_role_table_privileges.sql` — restores PostgREST DML privileges required by server-side repositories after a fresh bootstrap
- `20261011183239_load_snapshot_null_identity.sql` — deduplicates aggregate load snapshots and makes `(user_id, snapshot_date, sport)` unique with NULLs treated as equal
- `20261027190000_activity_sources.sql` — expand step for per-input activity evidence: `activity_ingest_formats`, `activity_sources`, `load_rebuild_pending`, new `activities` projection columns, a temporary legacy-insert trigger, and the `create_activity_with_source` shadow-writer RPC (#533 PR A)
- `20261028090000_plan_workout_link_one_to_one.sql` — makes the plan workout/activity link one-to-one: the link RPCs refuse an already-claimed activity, and partial unique indexes back it up (#467)
- `20261101120000_recovery_logs_source_free_form.sql` — replaces the vendor list in `recovery_logs_source_check` with a snake_case slug format check so wellness provenance is open-ended (#428)
- `20261104061335_activity_sources_backfill.sql` — restart-safe historical activity-source capture, with a service-role-only progress record and operator RPCs (#533 PR B)
- `20261106120000_drop_legacy_chat_content_and_attachments.sql` — drops `chat_messages.content` and `chat_attachments`; **deploy the application change first**, because earlier application code still sends `content` on every chat-message insert (#303)
- `20261110213928_revoke_client_table_writes.sql` — browser roles lose all direct table writes: `anon` loses every table privilege, `authenticated` loses INSERT/UPDATE/DELETE/TRUNCATE, the owner `for all` policies become `for select`, and default privileges stop granting browser roles access to future tables (#452)
- `20261115120000_oauth_device_codes.sql` — server-only `oauth_device_codes` table for the coach CLI's RFC 8628 device authorization grant (#568)
- `20261118061831_coach_data_changes.sql` — transactional, server-only activity/recovery change notices and per-conversation successful-reply receipts (#591)
- `20261126074815_activity_source_content_identity.sql` — accepts exact byte hashes for recorded upload evidence (#397 Phase 2a)
- `20261129231921_activity_sources_backfill_file_identity.sql` — makes backfill verification and replay compatible with Phase 2a file hashes (#533, #397)
- `20261206030000_activity_sources_contract.sql` — contract step: revokes direct `activities` INSERT from every application role, drops the legacy-insert capture trigger, and drops the completed backfill's RPCs, progress table and keyset index (#533 PR C)
- `20261212201630_queue_training_load_rebuilds.sql` — queues changed activity load in the existing pending table and adds service-only, generation-checked rebuild RPCs (#622)
- `20261212201631_record_cycling_ftp.sql` — service-only RPC to record athlete-reported cycling FTP with dated history (#622)
- `20261214101325_guard_plan_match_activity_revision.sql` — service-only rematch RPC that checks the corrected activity revision while holding the existing link locks (#604). Apply this additive migration before deploying the correction endpoint.
- `20261215012941_guard_unlink_activity_revision.sql` — service-only unlink wrapper rejects stale activity revisions under the link locks; apply before deploying the guarded correction endpoint.
- `20261215013114_guard_rematch_workout_eligibility.sql` — guarded rematching rechecks workout eligibility while locked; apply before deploying activity corrections.
- `20261221181134_serialize_image_workout_saves.sql` — service-only image activity batch RPC verifies the duplicate candidate snapshot and inserts under one per-athlete transaction lock (#700). The snapshot also includes previously confirmed or date-corrected rows that might need clarification when only one side has an image key; apply before deploying the image save endpoint. A preview ahead of the migration returns 503 rather than using an unserialized fallback.
- `20261222000000_workout_reminders.sql` — server-only `notification_preferences`, `push_subscriptions` and the once-per-day `workout_reminder_deliveries` ledger for opt-in morning workout reminders (#665). Additive; apply before deploying the reminder endpoints.
- `20261222120000_push_subscription_registered_at.sql` — tracks browser registration time (`registered_at`) separately from `updated_at` on `push_subscriptions` for cap eviction (#665).
- `20261222173644_reminder_workout_snapshot.sql` — service-only single-snapshot workout read RPC for reminder scheduler chunks (#665).
- `20261222175334_atomic_reminder_opt_in.sql` — service-only atomic opt-in RPC that locks an owned push subscription through preference update (#665).
- `20261226033000_reminder_active_plan_workout_snapshot.sql` — service-only single-snapshot RPC resolving active plans and their workouts together (#665).
- `20261226034500_atomic_reminder_claim.sql` — service-only atomic daily claim RPC verifying live consent, owned subscriptions and active-plan freshness (#665).

`20261011183239` requires PostgreSQL 15+ (the local configuration uses 17). It retains the
aggregate snapshot with the newest `created_at`, breaking ties by descending `id`, and removes
only older duplicate aggregate snapshots. Concrete sport series are preserved. Cleanup and
constraint replacement take an exclusive table lock in one transaction, so apply during an
appropriate migration window. Rebuilding the affected dates afterward can correct previously
computed values; this migration fixes row identity, not historical TSS calculations.

`20260625172251` deliberately stores compactable model context separately from
`chat_messages`. Applying or resetting model state must never rewrite the
athlete-visible transcript.

Supabase checks can fail with:

```text
Remote migration versions not found in local migrations directory.
```

when `supabase_migrations.schema_migrations` contains a version that does not
exist under `supabase/migrations/`.

## Preview repair from June 2026

The standalone Supabase Preview project had a remote-only version:

```text
20260426192302
```

That version came from a security migration created on 2026-04-26 that enabled
RLS and fixed the `set_updated_at` function search path. It was introduced on
the never-merged branch behind
[PR #122](https://github.com/zew1me/fitness-coach-agent/pull/122) (commit
[`e38d1b677ef73b2e06ea13d8169e3d24a7b50e7e`](https://github.com/zew1me/fitness-coach-agent/commit/e38d1b677ef73b2e06ea13d8169e3d24a7b50e7e),
file `supabase/migrations/0004_rls_and_security.sql`) and pushed directly to
preview from that branch — so `main` never contained a matching local migration
file, and `0004` later got reused by `0004_chat_messages_parts.sql`.

The repair path was operational, not a new committed migration:

- execute a one-off SQL script against the preview project that drops the 16
  RLS policies the orphan migration created, disables RLS on those tables, and
  restores `public.set_updated_at()` to its pre-#111 definition (matching the
  body in `supabase/migrations/0001_schema.sql`)
- mark the orphan version reverted with
  `supabase migration repair --status reverted 20260426192302`
- let `supabase db push` apply the real `0004_chat_messages_parts.sql` migration

The rollback script lived in-tree transiently as
`supabase/preview_rollback_20260426192302.sql` while it was applied to preview
and was then removed. If a similar repair is ever needed on another
environment, recover the script body from `main`'s history at commit
[`354a239643d72340c5df63cf869d52f68ee163ec`](https://github.com/zew1me/fitness-coach-agent/commit/354a239643d72340c5df63cf869d52f68ee163ec):

```bash
git show 354a239643d72340c5df63cf869d52f68ee163ec:supabase/preview_rollback_20260426192302.sql
```

Do not restore `20260426192302` as a local migration unless the RLS work from
PR #122 is being reintroduced intentionally as a new forward migration for
every environment.

Supabase Git preview branches have their own project refs. A branch can continue
to report stale remote-only versions even after the standalone preview project is
repaired. Check the Supabase PR comment or run:

```bash
supabase branches list --project-ref <parent-preview-project-ref> --experimental
```

If a Git preview branch contains stale history from an earlier failed migration
attempt, reset/recreate that branch or repair its branch database history. Do not
rename `0004_chat_messages_parts.sql` to match a stale branch-only remote
version; the canonical local migration sequence is `0001`, `0002`, `0003`,
`0004`.

## Verification

Use `migration list` to confirm local and remote history are aligned:

```bash
supabase link --project-ref <project-ref>
supabase migration list --linked --password <database-password>
```

Then dry-run the push:

```bash
supabase db push --linked --dry-run --password <database-password>
```

After this repair, the preview project should have no remote-only versions. If
`0004_chat_messages_parts.sql` is already applied, `db push --dry-run` should
report no pending migrations. Otherwise, the only expected pending migration is:

```text
0004_chat_messages_parts.sql
```

## If a future remote-only version appears

First identify whether the remote-only version is a real schema change or an
accidental history row.

- If it is a real schema change, restore it as a local migration file with the
  exact remote version.
- If it is only an accidental history row and the schema was never applied,
  repair the remote history with `supabase migration repair --status reverted`.

Do not add empty dummy migrations. Empty files hide drift instead of preserving
the schema change that actually reached the database.

## Deployments ahead of their migrations

Every pull-request preview on Vercel uses the shared preview project
(`psbteexygkspyotkyflc`), and the Supabase GitHub integration applies migrations from
`main`. Until a PR's own migrations reach the preview project, that PR's preview runs code
against a schema that lacks them. PostgREST then rejects the request: `PGRST202` for an
unknown function or argument names, `PGRST204`/`PGRST205` for a column or table missing
from its schema cache, or Postgres `42703`/`42883`/`42P01` for an undefined column,
function or table. An endpoint that lets the error reach the centralized handler returns a
generic 503 and logs `PostgREST error path=... code=... -> 503 (likely schema drift: ...)`.
A read that degrades instead logs the PostgREST error and carries on. For example, the
athlete summary leaves `current_load` unset and logs
`unable to refresh current training load`.

**Incident (#703, 2026-12-14).** From 03:54 to 03:58 UTC the #690 preview called
`record_cycling_ftp` and read `load_rebuild_pending.generation` before
`20261212201630`/`20261212201631` were on the preview project. Saving FTP returned 503
(Sentry `PYTHON-FASTAPI-1N`), and the athlete summary dropped its current load
(`PYTHON-FASTAPI-1M`). Both issues occurred only in the preview environment. The same reads
succeeded on preview from 04:44 UTC, and #690 merged at 04:47 UTC. A read-only check on
2026-12-19 UTC found that both hosted projects record both versions. Both have the column,
`record_cycling_ftp`, `request_load_rebuild`, `finish_load_rebuild` and the
`queue_activity_load_rebuild` trigger function, each with `service_role` EXECUTE, and both have PostgREST's `pgrst_ddl_watch`/`pgrst_drop_watch`
event triggers, which reload its schema cache after DDL. Production has served these reads
without errors since. No production step was needed.

**To test a migration-dependent PR in its preview,** expect these failures until the migration
reaches the preview project, or test against local Supabase (`bun run dev:local`). Apply a
PR's migration to the preview project early only once its file is final, with explicit
approval and a `--dry-run` first: a version that is already recorded is not applied again,
so a later edit to that file would never reach the database.

**If a hosted environment logs schema drift after a merge,** run
`supabase migration list --linked` against that project to find unapplied versions and
push them after review. If the objects exist but PostgREST still reports `PGRST202`,
`PGRST204` or `PGRST205`, reload its schema cache with `NOTIFY pgrst, 'reload schema';` in
the SQL editor.

`tests/python/test_rpc_migration_contract.py` checks in CI that every backend RPC call
matches a migrated function's name and named arguments. It cannot see which migrations a
hosted project has applied.

## 20260624055541 — specialization_pct nullable (2026-06-24)

**File:** `supabase/migrations/20260624055541_specialization_pct_nullable.sql`

**Change:** `ALTER TABLE athlete_profiles ALTER COLUMN specialization_pct DROP NOT NULL, ALTER COLUMN specialization_pct DROP DEFAULT`

**Why:** The multi-sport redesign (issue #254) allows athletes to have no single-sport
specialization (duathletes, triathletes, etc.). The old `NOT NULL DEFAULT 80` caused
a constraint violation when the AI omitted the field for multi-sport athletes and the
column default was missing on a drifted preview DB. `NULL` is now the correct sentinel
for "unspecialized"; the 0–100 check constraint is preserved.

**Version note:** This change was first applied directly to the preview DB on
2026-06-24, which recorded it under the timestamp version `20260624055541`. The
migration file therefore uses that exact version (not a `0005_` sequence number)
so local/production history converges on the already-applied remote version
instead of reporting drift.

**All environments:** Apply via `supabase db push` (or `bun run db:reset` locally).
Preview already has this version recorded, so it is a no-op there.

## 20260625172251 — chat model state (2026-06-25)

**File:** `supabase/migrations/20260625172251_chat_model_state.sql`

**Change:** creates `public.chat_model_states` (durable, versioned Agents SDK
replay state and turn leases). See the table definition in the migration file.

**Version note:** This migration was first committed as `0005_chat_model_state.sql`
([commit `514705c`](https://github.com/zew1me/fitness-coach-agent/commit/514705c))
and then renamed to the timestamp version `20260625172251`
([commit `8410b5c`](https://github.com/zew1me/fitness-coach-agent/commit/8410b5c))
to converge with the timestamp-based history. Do **not** rename it back to `0005`
to match a stale branch-only remote version — that is the anti-pattern called out
above.

### Preview branch repair (PR #258, 2026-06-26)

The rename left an orphaned `0005` version recorded in the PR #258 Git preview
branch DB (`algomspgrabvcosiwkqq`). Because `20260625172251` had not applied
there, two symptoms appeared together:

- The **Supabase Preview** check failed with
  `Remote migration versions not found in local migrations directory`, and the
  branch sat in `MIGRATIONS_FAILED`.
- The deployed app threw
  `PGRST205: Could not find the table 'public.chat_model_states'`
  (`backend/repos/supabase_repo.py`, `acquire_chat_turn_lease`), because the
  table was never created.

**Remedy:** reset the ephemeral preview branch via the Supabase API
(`reset_branch`, MCP) — **not** a new committed migration and **not** a local
rename. The reset recreates the branch DB and replays the current git migration
files (`0001`–`0004`, `20260624055541`, `20260625172251`, and later timestamp
migrations such as `20260626000000`) in order, which clears the `0005` orphan
and creates `chat_model_states`. For an ephemeral, `with_data:false` Git preview
branch, resetting is preferred over CLI `migration repair`: it replays the
canonical local files instead of hand-editing remote history, and there is no
branch data to lose.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). Production/parent never recorded the `0005` orphan, so the timestamp
migration applies cleanly there on merge.

## 20260626000000 — activity summary object (2026-06-26)

**File:** `supabase/migrations/20260626000000_activity_summary.sql`

**Change:** Adds `activities.summary_schema_version` and
`activities.activity_summary jsonb`, then refreshes the `activities.source`
check constraint to include `tcx_upload`.

**Why:** Activity ingest now stores a compact, rich summary object at ingest
time so GPX/FIT/text-derived activities can retain coaching-grade aggregates,
estimates, confidence scores, source quality, fueling, subjective notes, and
distribution summaries without retaining raw time-series files indefinitely.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally).

## 20260702000000 — agent email inbox rows (2026-07-02)

**File:** `supabase/migrations/20260702000000_agent_emails.sql`

**Change:** Creates `public.agent_emails` for signed Mailgun inbound email
payloads. Rows store recipient, sender, subject, text and HTML bodies, raw
Mailgun metadata, and `consumed_at` for reader tooling. The migration adds
recipient/time indexes for newest-first lookup and unconsumed inbox queries.

**Why:** Issue #264 needs agents to receive OTP, magic-link, and preview-test
emails autonomously. Storing the small inbound payloads in Supabase keeps the
flow on the existing Vercel/Supabase stack and avoids object storage for
messages that should be short-lived.

**Security note:** Row level security is enabled with no browser-facing
policies. Ingestion and reader tooling must use server-only or local trusted
service role credentials.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally).

## 20260703090000 — remove pending tool outputs from model state (2026-07-03)

**File:** `supabase/migrations/20260703090000_remove_pending_tool_outputs_from_model_state.sql`

**Change:** Removes stale `pending_implementation` tool-call outputs, plus their
matching `function_call` items, from `chat_model_states.items`. The migration
increments the model-state `version` and records
`removed_pending_tool_outputs_at` in `compaction_metadata`.

**Why:** Early alpha durable sessions could contain placeholder outputs from
tools that were advertised before implementation. The Agents SDK rejected one
such replay item on the `empty-bubble-fix` preview deployment with
`Unsupported item {"type":"function_call_output", ... "status":"pending_implementation"}`,
causing `/api/chat` to return the bounded `503` fallback. This is private model
replay state, not the athlete-visible transcript, so the correct alpha repair is
a data cleanup rather than retaining compatibility for obsolete placeholder
history forever.

**Preview before applying:**

```sql
select thread_id, user_id
from public.chat_model_states
where items::text like '%pending_implementation%';
```

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). This migration is a no-op where no stale placeholder tool outputs
exist. Because it increments `chat_model_states.version` on rewritten rows,
apply it during a maintenance or low-traffic window, or briefly pause durable
chat writes so in-flight optimistic-concurrency writes do not retry against the
rewrite.

## 20260703094500 — remove tool calls from model state (2026-07-03)

**File:** `supabase/migrations/20260703094500_remove_tool_calls_from_model_state.sql`

**Change:** Removes all historical `function_call`, `function_call_result`, and
`function_call_output` items from `chat_model_states.items`. The migration
increments the model-state `version` and records
`removed_tool_calls_from_model_state_at` in `compaction_metadata`.

**Why:** A narrower cleanup removed `pending_implementation` outputs, but a
subsequent preview turn still failed in the Agents SDK replay path on a stale
tool result whose output was `{"error":"Coach is unavailable right now. Please
try again."}`. Durable model state is private replay context; the visible chat
transcript and tool pills remain in `chat_messages`. During alpha, dropping
historical tool-call pairs from replay is safer than repeatedly chasing
obsolete tool-output payload variants.

**Preview before applying:**

```sql
select thread_id, user_id
from public.chat_model_states
where items::text like '%"function_call%';
```

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). This migration is a no-op where no historical function tool-call
items exist in durable model state. Because it increments
`chat_model_states.version` on rewritten rows, apply it during a maintenance or
low-traffic window, or briefly pause durable chat writes so in-flight
optimistic-concurrency writes do not retry against the rewrite.

## 20260703110000 — plan workout atomic RPCs (2026-07-03)

**File:** `supabase/migrations/20260703110000_plan_workout_atomic_rpc.sql`

**Change:** Adds two `security definer` RPCs, `match_plan_workout_to_activity`
and `resolve_plan_workout`, that update `plan_workouts` and the reciprocal
`activities.planned_workout_id` link inside one Postgres transaction, taking
row locks (`for update`) on both sides before writing.

**Why:** Compliance and calendar features (`backend/services/compliance.py`,
`backend/services/plan_composer.py`, `backend/services/goal_service.py`) all
read the bidirectional plan↔activity link, so it must never be observed
half-written. Before this migration, the FastAPI backend maintained the link
with separate read-then-write calls to `plan_workouts` and `activities`, which
left a race window: a concurrent request (e.g. re-matching the same activity,
or an adjust-plan run) could read a stale `actual_activity_id`/
`planned_workout_id` pair between the two writes and produce a dangling or
duplicate link. Moving the read-modify-write into a single locked transaction
on the database closes that window; the backend now calls these RPCs via
PostgREST instead of issuing the two writes itself.

**Security note:** Both functions are revoked from `public`, `anon`, and
`authenticated`, and granted only to `service_role` — they are the FastAPI
backend's write path, never called directly from the browser.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). Additive migration; no backfill or data rewrite required.

## 20260806003910 — atomic plan workout/activity unlink (2026-08-06)

**File:** `supabase/migrations/20260806003910_unlink_plan_workout_from_activity_atomic.sql`

**Change:** Adds the service-role-only `unlink_plan_workout_from_activity` RPC. It locks the
workout and activity in the same order as the existing match RPCs, verifies that they still point
to each other, and atomically resets the workout to scheduled while clearing both link columns.
Already-unlinked pairs are treated as an idempotent retry; mismatched pairs are rejected rather
than overwriting a concurrent reassignment.

**Why:** Activity-date corrections must unlink a prior workout before attempting to match the
corrected date. Separate REST updates could leave `plan_workouts.actual_activity_id` and
`activities.planned_workout_id` disagreeing if either write failed. The endpoint now saves other
activity edits while retaining the old link, then invokes this RPC, so a failed unlink leaves both
persisted references intact and skips rematching.

**All environments:** Apply via `supabase db push` (or `bun run db:reset` locally). Additive
migration; no backfill or data rewrite required.

## 20260707000000 — threshold recalibration candidates (2026-07-07)

**File:** `supabase/migrations/20260707000000_threshold_recalibration_candidates.sql`

**Change:** Creates `public.threshold_recalibration_candidates` for proposed
sport-threshold updates. Rows store the candidate threshold JSON, evidence
metadata, confidence, status, and optional manual-threshold decision payload.
The `(user_id, sport)` partial index over `status = 'pending'` is `unique`,
enforcing at most one pending candidate per athlete/sport. Adds
`create_recalibration_candidate_atomic(p_candidate jsonb)`, a
`security definer` RPC (mirrors `create_training_plan_atomic`) that locks the
athlete profile row, supersedes the prior pending candidate for that
athlete/sport, and inserts the replacement candidate in one transaction —
`backend/repos/supabase_repo.py`'s `create_recalibration_candidate` calls this
RPC instead of doing the supersede-then-insert as two round trips.

**Why:** Recalibration should queue athlete-reviewable threshold candidates
rather than silently overwriting athlete-confirmed or active thresholds from
daily automation/tool runs. The unique index and atomic RPC close a race where
concurrent recalibration requests for the same athlete/sport could each see
the prior candidate as pending and both insert, leaving two pending rows.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally).

## 20260706000000 — atomic active training plan creation (2026-07-06)

**File:** `supabase/migrations/20260706000000_create_training_plan_atomic.sql`

**Change:** Adds `create_training_plan_atomic(p_plan jsonb)`, a
`security definer` RPC that locks the athlete profile row, supersedes all prior
active `training_plans` for that athlete, and inserts the replacement active
plan in one database transaction.

**Why:** Plan generation used to insert a new active plan and then supersede
prior active plans in separate PostgREST calls. Concurrent chat-triggered
generation or unattended daily lifecycle work could interleave those writes and
leave multiple active plans. The per-athlete row lock serializes creation for
one athlete while allowing different athletes to generate plans independently.

**Security note:** The function is revoked from `public`, `anon`, and
`authenticated`, and granted only to `service_role` for the FastAPI backend.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). Additive migration; no backfill or data rewrite required.

## 20260708000000 — Intervals.icu OAuth connections (2026-07-08)

**File:** `supabase/migrations/20260708000000_intervals_connections.sql`

**Change:** Creates `public.intervals_connections` for per-user Intervals.icu
OAuth connections. Rows store the Intervals athlete id/name, granted scopes, an
encrypted access token ciphertext, timestamps, and `revoked_at` for local
disconnects. A partial unique index enforces one active connection per user.

**Why:** Coach Arden needs to connect athlete-owned Intervals.icu accounts using
the server-side OAuth code exchange. Access tokens must remain server-only and
encrypted before persistence.

**Security note:** Row level security is enabled and no browser-facing policies
are created. Grants are revoked from `public`, `anon`, and `authenticated`; only
the service-role backend receives table privileges.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). Additive migration; no backfill required.

## 20260714120000 — remove lingering superseded-plan workouts (2026-07-14)

**File:** `supabase/migrations/20260714120000_remove_lingering_superseded_plan_workouts.sql`

**Change:** Deletes future, `status='scheduled'`, unmatched `plan_workouts` rows
whose owning `training_plans` row is not `active`. The predicate is the exact
mirror of the `delete_future_scheduled_workouts` cleanup primitive and the new
calendar read-time filter, so completed/matched/past-dated history is never
touched.

**Why:** Before #312, superseding a plan did not clean up its future scheduled
workouts, so pre-#312 superseded plans can still carry lingering future rows.
Issue #315 scopes the calendar read to the active plan so these no longer render,
and this migration removes the stale data at the source so it cannot resurface
through another read path.

**Preview before applying:**

```sql
select pw.id, pw.user_id, pw.plan_id, pw.workout_date, pw.status
from public.plan_workouts as pw
join public.training_plans as tp on tp.id = pw.plan_id
where pw.status = 'scheduled'
  and pw.actual_activity_id is null
  and pw.workout_date >= current_date
  and tp.status <> 'active';
```

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). Preview and production are separate Supabase projects and must each be
linked and applied independently. The migration is a no-op in an already-clean
environment and only removes rows the app no longer surfaces, so no maintenance
window is required.

## 20260714130000 — Intervals.icu activity source (2026-07-14)

**File:** `supabase/migrations/20260714130000_activities_intervals_source.sql`

**Change:** Recreates `activities_source_check` with the existing allowed values
plus `intervals_sync`, adding it as `NOT VALID` before separately validating it.
This permits ordinary writes while PostgreSQL scans existing rows.

**Why:** Intervals.icu activity sync persists activity summaries through the
existing `activities` table. Giving synced rows a dedicated source distinguishes
them from manual and file-upload imports without changing any existing rows.

**Preview before applying:**

```sql
select distinct source
from public.activities
order by source;
```

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). Preview and production are separate Supabase projects and must each be
linked and applied independently. The migration only widens the allowed source
values and requires no backfill or maintenance window.

## 20260716000000 — idempotent Intervals activity sync (2026-07-16)

**File:** `supabase/migrations/20260716000000_intervals_sync_idempotency.sql`

**Change:** Adds a generated `intervals_source_file_key` column plus a unique
constraint on `(user_id, intervals_source_file_key)`. The generated key is only
non-null for `source = 'intervals_sync'`, so the constraint is scoped to
Intervals imports.

**Why:** Concurrent overlapping sync requests can both observe the same stale
key list before inserting. The database constraint and `ON CONFLICT DO NOTHING`
write path make the insert idempotent. Other sources remain unconstrained:
multiple activities extracted from one ZIP archive legitimately share its
`source_file_key`.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). The generated column is backfilled from existing rows automatically;
no application data backfill is required.

## 20260715035133 — atomic recalibration candidate decisions (2026-07-15)

**File:** `supabase/migrations/20260715035133_atomic_recalibration_candidate_decision.sql`

**Change:** Adds `decide_recalibration_candidate_atomic(p_user_id,
p_candidate_id, p_status, p_threshold)`, a service-role-only RPC that locks a
pending `threshold_recalibration_candidates` row, conditionally supersedes the
active threshold for that athlete and sport, inserts the accepted/manual
replacement, and records the candidate decision in one transaction. The RPC
returns both the decided candidate and persisted threshold as one JSON object.

**Why:** The previous endpoint saved a threshold before conditionally changing
the candidate from `pending`. Two concurrent accepts could both insert threshold
history before one lost the candidate-status update. The row lock turns pending
status into a single-winner claim; after the winner commits, a waiting caller
observes a non-pending candidate and returns a conflict without writing.

**Security note:** The function uses an empty `search_path`, fully qualifies all
relations, revokes execution from `public`, `anon`, and `authenticated`, and
grants execution only to `service_role`.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). Additive migration; no backfill or data rewrite required.

## 20260719000000 — atomic Intervals.icu connection replacement (2026-07-19)

**File:** `supabase/migrations/20260719000000_replace_intervals_connection_atomic.sql`

**Change:** Adds `replace_intervals_connection(p_user_id,
p_intervals_athlete_id, p_intervals_athlete_name, p_scopes,
p_access_token_ciphertext, p_token_type)`, a service-role-only RPC that revokes
the athlete's active `intervals_connections` row and inserts the replacement in
one transaction, returning the new connection as a single composite row. A
per-user transaction-scoped advisory lock serializes concurrent replacements.

**Why (issue #345):** `IntervalsRepository.replace_connection` previously
performed the revoke UPDATE and the INSERT as two independent PostgREST calls.
A crash or timeout between them left the athlete with zero active connections,
and two interleaved replaces raced the partial unique index
(`intervals_connections_user_active_idx`), failing one caller with a unique
violation. Inside one transaction the swap is all-or-nothing, and the advisory
lock makes concurrent replaces last-committer-wins instead of erroring.

**Security note:** The function uses an empty `search_path`, fully qualifies
all relations, revokes execution from `public`, `anon`, and `authenticated`,
and grants execution only to `service_role`.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). Additive migration; no backfill or data rewrite required. The
application change that calls the RPC must not be deployed before the
migration is applied.

## 20260816191358 — RLS and function search-path hardening (2026-08-16)

**File:** `supabase/migrations/20260816191358_rls_and_security.sql`

**Change:** Recreates `public.set_updated_at()` as a security-invoker trigger
function with an empty `search_path`, enables RLS across the application tables,
and gives authenticated athletes owner-scoped access to the existing user-facing
tables. OAuth authorization codes, OAuth refresh tokens, threshold recalibration
candidates, and durable chat model state remain server-only with no client RLS
policies. Tables already locked down by their introducing migrations retain that
access model.

**Why (issues #111 and #112):** Supabase's database advisors reported a mutable
function search path and public tables without RLS. The forward migration closes
those gaps without changing stored application data. Its timestamped version
also avoids the canonical `0004_chat_messages_parts.sql` version that was added
while the original PR #122 remained open.

**All environments:** Apply via `supabase db push` after confirming migration
history is aligned. This is the intentional forward reintroduction of the RLS
work described in the preview-repair section above; do not restore or mark the
old remote-only `20260426192302` version as applied. Enabling RLS takes brief
table locks, but the migration performs no backfill or data rewrite.

## 20260920021259 — restore service-role table privileges (2026-09-20)

**File:** `supabase/migrations/20260920021259_restore_service_role_table_privileges.sql`

**Change:** Grants `service_role` schema usage plus `SELECT`, `INSERT`, `UPDATE`,
and `DELETE` on every existing application table, grants sequence usage, and
sets matching `postgres` default privileges for tables created by later
migrations. It does not grant browser roles any additional access.

**Why:** RLS bypass and ordinary SQL privileges are independent. A clean local
Supabase bootstrap created the application tables without PostgREST DML grants
for `service_role`, so both the existing live-DB suite and the async OAuth
repository lifecycle failed with SQLSTATE `42501` immediately after
`bun run db:reset`. The application already treats its service-role credential
as the server-only persistence identity; this migration makes that declared
access model explicit and reproducible instead of relying on environment drift.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). This is privilege metadata only; it does not rewrite application data
or weaken RLS/browser policies.

## 20261027190000 — activity sources: expand migration and shadow writer (2026-10-27)

**File:** `supabase/migrations/20261027190000_activity_sources.sql`

**Change:** Creates `activity_ingest_formats` (eight seeded fidelity ranks),
`activity_sources` (one row per ingested input, evidence columns immutable by
trigger, composite `(activity_id, user_id)` foreign keys, content-hash and
known-provider external-id partial unique indexes, a non-unique fingerprint
index, and a one-live-override index) and `load_rebuild_pending` (unused until a
later phase). Adds `activities.unique (id, user_id)` plus the defaulted
projection columns `source_count`, `field_provenance`, `presentation_state`,
`superseded_by_activity_id` and `materialized_at`. Adds shared SQL helpers (a
total legacy-source mapper that raises on any unmapped value, an Intervals
external-id parser, the payload fingerprint, the projection-fields extractor and
the bootstrap-source builder), a temporary `AFTER INSERT` trigger on `activities`
that captures a bootstrap source for any legacy direct insert (logging a fixed
`RAISE LOG` line), and the `create_activity_with_source(p_user_id, p_activity,
p_source)` service-role RPC that inserts an activity and its bootstrap source
atomically (returning NULL for an Intervals duplicate).

**Why (issue #533, design #397/#445):** Activities are stored exactly as
ingested, so one workout arriving twice is two rows. Phase 1 of
`docs/ACTIVITY_MATERIALIZATION_DESIGN.md` makes every activity carry exactly one
live source before any reader depends on it. This is PR A of three: the
resumable backfill (PR B) and the contract step (PR C) are separate and ordered.
Presentation behaviour is unchanged and shadow sources have a NULL
`content_hash`, so nothing introduced here can reject an upload.

**Security note:** `activity_sources` and `load_rebuild_pending` have owner-read
RLS and `SELECT` for `authenticated`; all writes are `service_role` only.
`activity_ingest_formats` is readable by `authenticated` and `service_role` and
has `INSERT`/`UPDATE`/`DELETE` revoked from every application role, so the
mapping changes only by migration. The helper functions and
`create_activity_with_source` are revoked from `public`, `anon` and
`authenticated` and granted to `service_role`. The legacy trigger function is
`security definer` because browser roles can still insert into `activities`
through RLS but cannot write `activity_sources`. The transaction-local marker the
RPC sets is cutover coordination, not an authorization boundary.

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally), preview then production; requires PostgreSQL 15+ (column-list
`ON DELETE SET NULL`, `NULLS NOT DISTINCT`). Adding `unique (id, user_id)` builds
an index on `activities` and briefly blocks writes; the new columns have constant
defaults and do not rewrite the table. The migration does not backfill existing
rows: until PR B runs, historical activities have no source. Do not deploy
application code that calls `create_activity_with_source` before this migration
is applied. Per-environment backfill and contract status will be recorded here by
PR B and PR C.

**Preview deployment repair (2026-11-01, PR #534):** Sentry issue `7822499376`
reported `PGRST202` from `/api/engine/process-uploaded-file` on the PR preview.
The preview project `psbteexygkspyotkyflc` (`fitness-coach-agent-preview`) was
missing this migration; the CLI migration list and push dry run confirmed it was
the only pending migration. Applied it with `supabase db push --linked
--skip-vault` after verifying the linked project and obtaining approval. The
remote migration list now includes `20261027190000`, and a subsequent dry run
reports no pending migrations. Catalog checks confirmed the RPC's named arguments
and service-role-only execution grants; the live PostgREST OpenAPI schema also
exposes the RPC and `activity_sources`. No activity was inserted for verification.
Production was not inspected or changed; this is not a production-apply record.
Historical-source backfill and the contract step remain pending.

For a recurrence, first verify the failing deployment's Supabase target, then
check that environment's migration list and the catalog signature
`public.create_activity_with_source(text,jsonb,jsonb)`. Apply a missing migration
only after reviewing the dry run and approving the target. If the function exists
but PostgREST still cannot find it, investigate its grants and schema cache rather
than replaying the migration. Do not fall back to an untracked direct activity
insert: that would discard source capture on an unmigrated database.

## 20261028090000 — one-to-one plan workout/activity link (2026-10-28)

**File:** `supabase/migrations/20261028090000_plan_workout_link_one_to_one.sql`

**Change:** Replaces `match_plan_workout_to_activity` and `resolve_plan_workout`:

- Both refuse with SQLSTATE `22023` to link an activity that a different workout already claims,
  whether the claim is held by `plan_workouts.actual_activity_id` or by
  `activities.planned_workout_id`. Nothing is written.
- The clear-prior branches only null a prior activity's `planned_workout_id` while it still
  points at this workout, and they now run before the new link is written.
- `resolve_plan_workout(..., 'skipped', p_activity_id)` no longer writes the activity's reverse
  link. Before this, a skip that named an activity pointed the activity at a workout whose
  `actual_activity_id` had just been cleared.

It also adds partial unique indexes `plan_workouts_actual_activity_unique` and
`activities_planned_workout_unique` (each `where ... is not null`). Grants are restated
unchanged: `service_role` only.

**Why:** Issue #467. Neither link column had a uniqueness constraint, and the RPCs did not check
the target activity. `resolve_plan_workout` is model-facing, so linking an already-linked activity
to a second workout credited two completed workouts for one activity. It also left the first
workout stuck: `unlink_plan_workout_from_activity` correctly refuses a pair whose reverse link has
moved on. The only remaining fix, skipping the first workout, then cleared the other workout's
reverse link. The auto-matcher was never affected because it skips linked rows on both sides.

**Ordering note:** With the unique index on `activities.planned_workout_id`, reassigning a
workout to a new activity must clear the old activity's link before setting the new one, or the
statement fails with `23505`. Both RPCs do this.

**All environments:** Apply via `supabase db push` (or `bun run db:reset` locally). No data
rewrite. Hosted data was checked on 2026-09-01: neither link was claimed twice in preview or
production. Before applying, re-run these checks. Both must return no rows:

```sql
select actual_activity_id from plan_workouts
where actual_activity_id is not null group by 1 having count(*) > 1;
select planned_workout_id from activities
where planned_workout_id is not null group by 1 having count(*) > 1;
```

If a duplicate exists, index creation fails and the whole migration rolls back. Repair that pair
by hand first; do not weaken the index.

## 20261101120000 — free-form recovery log source (2026-11-01)

**File:** `supabase/migrations/20261101120000_recovery_logs_source_free_form.sql`

**Change:** Replaces `recovery_logs_source_check`, which enumerated `manual`,
`garmin_api`, `apple_health` and `screenshot_extract`, with a format check: a
lowercase `snake_case` slug (`^[a-z0-9]+(_[a-z0-9]+)*$`) of at most 64 characters.
The constraint is added `NOT VALID` and then validated separately, mirroring
`20260714130000`. Every previously allowed value already matches the new shape.

**Why:** Daily wellness data arrives from an open-ended set of sources: the
athlete's own words, screenshots, the Garmin sidecar CLI, intervals.icu, and any
device or app an athlete exports from (Whoop, Oura, Polar, Fitbit, Withings,
Eight Sleep, ...). The coach's `save_recovery_data` tool now passes a free-form
per-entry `source`. The API normalizes it to a slug (`"Eight Sleep"` →
`eight_sleep`), so the database only guards the shape and needs no new migration
for each new vendor (#428).

**Preview before applying:**

```sql
select distinct source
from public.recovery_logs
order by source;
```

**All environments:** Apply via `supabase db push` (or `bun run db:reset`
locally). Preview and production are separate Supabase projects and must each be
linked and applied independently. Existing values all satisfy the new check, so
no backfill or maintenance window is needed.

## 20261104061335 — resumable activity-source backfill (2026-11-04)

**File:** `supabase/migrations/20261104061335_activity_sources_backfill.sql`

**Change:** Adds the service-role-only `activity_sources_backfill_progress` singleton and
three RPCs: `activity_sources_backfill_preflight()`,
`activity_sources_backfill_batch(integer)`, and
`activity_sources_backfill_verify()`. They create a restart-safe historical
activity-source backfill with preflight validation, a checkpointed batch cursor,
and two clean verification passes.

**Why:** The migration was applied to preview and production during the
activity-sources rollout, but its file was accidentally omitted when the
application changes merged. Production therefore recorded remote version
`20261104061335` with no matching file in `main`, which blocks the Supabase
GitHub integration. This restores the exact applied migration; it is not an
empty placeholder or a new schema change.

**All environments:** The migration must remain in the canonical local history.
It is already applied to the hosted preview and production databases. A fresh
local reset applies it after `20261027190000_activity_sources.sql`; it does not
run a backfill automatically.

**Operator tooling (#533 PR B):** See [the backfill runbook](activity-sources-backfill.md)
for the `activity-sources-backfill` uv workspace CLI, explicit-target confirmation, resumable
batch execution, two-pass verification, and conflict handling. All three commands update
progress state; none is a read-only dry run. No application presentation behaviour changes.

**Security note:** The progress table has RLS enabled and no browser-role grants. All three
RPCs are `security definer`, use an empty search path, and grant execution only to
`service_role`. The CLI requires an operator credential from the environment; it does not
accept keys on argv or echo raw row/error payloads.

**Rollout status (read-only snapshot, 2026-11-26 07:56 UTC):** collected with the
[runbook's read-only status check](activity-sources-backfill.md#read-only-status-check-completed-environments)
inside `begin read only … rollback`. No CLI command, RPC, or write was executed against either
hosted project. Both projects' latest applied migration was `20261118061831`, and
`20261104061335` is recorded in `supabase_migrations.schema_migrations`.

| Check                                                     | Preview (`psbteexygkspyotkyflc`) | Production (`ejogxwyxmjbnnlvxzmji`) |
| --------------------------------------------------------- | -------------------------------- | ----------------------------------- |
| Backfill `completed_at`                                   | 2026-11-04 06:21:50 UTC          | 2026-11-04 06:22:44 UTC             |
| `clean_passes` / `drained_at` set                         | 2 / yes                          | 2 / yes                             |
| `processed_rows` / `rows_after_checkpoint` / `activities` | 54 / 7 / 61                      | 180 / 32 / 212                      |
| Holes / live-source errors / capture errors               | 0 / 0 / 0                        | 0 / 0 / 0                           |
| `rerun_conflicts` (rows a re-run of `run` would abort on) | 0                                | 0                                   |
| Legacy-insert trigger present                             | yes (expected until PR C)        | yes (expected until PR C)           |
| Legacy-capture log lines, 2026-11-25 04:00 → 11-26 04:00Z | 0 (of 9 `postgres_logs` rows)    | 0 (of 41 `postgres_logs` rows)      |

The status query does not identify whether the shadow writer or the legacy trigger captured
any row. The zero-hole check is evidence of source coverage at the time of the snapshot;
`processed_rows` can count a row more than once after a rewind, so the row counts are not
proof of coverage. Production received a new activity at 2026-11-25 05:05 UTC; its source
exists, and the log query returned no matching trigger message for that window.

**Gate status: PR C is still blocked.** The snapshot covers only one 24-hour window and
includes no positive capture example. A zero-capture window counts toward the gate only after
the trigger message has been shown to reach that environment's log pipeline, as required by
[the runbook](activity-sources-backfill.md#rollout-record--contract-gate). Then record a reviewed
multi-day window (one explicit 24-hour query per day, with the total log row count) in each
project and confirm every deployed ingestion writer uses `create_activity_with_source`.
Do not remove the legacy trigger or progress table based on migration presence alone.
If `completed_at` is set, use the read-only status check. Only re-run `run` to repair confirmed
holes, and only after the [recovery checks](activity-sources-backfill.md#interruption-and-recovery)
allow it. Local test results do not satisfy either hosted environment's gate.

**Update (2026-12-06):** The gate was evaluated with durable `pg_stat_statements` evidence and
PR C was written; see
[20261206030000](#20261206030000--activity-sources-contract-step-2026-12-06).

## 20261106120000 — drop legacy chat `content` column and `chat_attachments` (2026-11-06)

**File:** `supabase/migrations/20261106120000_drop_legacy_chat_content_and_attachments.sql`

**Change:** Drops `chat_messages.content` and the `chat_attachments` table (with its
RLS policy and index, via `cascade`). Both were kept by `0004_chat_messages_parts.sql`
for one release window after messages moved to the `parts` / `attachments` JSON
columns. Before dropping anything, a guard block aborts the migration if any message's
non-empty `content` differs from the in-order concatenation of its text parts, or if any
`chat_attachments` row's `object_key` is missing from its message's `attachments` JSON
(#303).

**Why:** Nothing reads either structure. The backend stopped writing `content` in the
same change, and nothing has written `chat_attachments` since `0004`.

**Deploy order (important):** Deploy the application change first, then apply this
migration. Earlier application code still sends `content` on every chat-message insert,
and PostgREST rejects that once the column is gone. The new code works against both the
old and the new schema.

**Preview before applying:**

```sql
-- Both must return 0, or the migration aborts.
select count(*) from public.chat_messages m
where coalesce(m.content, '') <> ''
  and m.content is distinct from (
    select coalesce(string_agg(coalesce(p.part ->> 'text', ''), '' order by p.ord), '')
    from jsonb_array_elements(m.parts) with ordinality as p(part, ord)
    where p.part ->> 'type' = 'text'
  );

select count(*) from public.chat_attachments a
join public.chat_messages m on m.id = a.message_id
where not exists (
  select 1 from jsonb_array_elements(m.attachments) as e(entry)
  where coalesce(e.entry ->> 'objectKey', e.entry ->> 'object_key') = a.object_key
);
```

**All environments:** Apply via `supabase db push` (or `bun run db:reset` locally) after
the application deploy. Preview and production are separate Supabase projects and must
each be linked and applied independently. The drop is irreversible; take a backup first
if you want the legacy rows retained.

## 20261110213928 — browser roles lose direct table writes (2026-11-10)

**File:** `supabase/migrations/20261110213928_revoke_client_table_writes.sql`

**Change:** encodes that no browser flow writes application tables. Every write goes
through the FastAPI backend or a Next.js server route using `service_role`, which bypasses RLS
and keeps its own grants; the browser and SSR Supabase clients only call `supabase.auth.*`. It
removes the "Users can manage their own ..." write policies, which checked only a row's own
`user_id` and so let an athlete attach a row to another athlete's thread, plan or goal.
Authenticated reads of an athlete's own rows are unchanged.

**Ordering:** it has no application-deploy requirement. It is independent of the
`20261106120000` deploy-first prerequisite above, but `supabase db push` applies pending
migrations in order, so a pending `20261106120000` still needs its application deploy first.

**Locks:** `CREATE POLICY` and `DROP POLICY` each take an `ACCESS EXCLUSIVE` lock on the table
(confirmed on PostgreSQL 16), held until the migration transaction ends, and the migration
touches 12 tables. A long-running transaction on any of them delays the migration, and the
migration in turn blocks application queries on those tables while it waits or runs. The work
is short, but apply it in a quiet window rather than "at any time".

- **Before applying to a hosted project:** confirm nothing outside this repository (a script,
  dashboard or integration) writes tables with an anon or user JWT. Writes with the service
  role key are unaffected.
- **Hosted default grants:** hosted projects grant browser roles DML on public tables by
  default, which is why the migration revokes privileges as well as dropping policies. The
  default-privileges revocation applies to objects created by `postgres`, the role migrations
  run as.
- **Exceptions:** a table that later needs client writes must grant the privilege explicitly,
  add a write policy that also verifies parent ownership, and be listed in
  `CLIENT_WRITABLE_TABLES` in `tests/python/test_rls_matrix_db.py`.
- **Rollback:** re-create the dropped policies and re-grant the privileges. Nothing is deleted.
  The migration also changes `postgres`'s default privileges for new public tables, which
  re-granting existing tables does not undo. Before applying to a hosted project, record the
  affected schema-specific table defaults (other schemas and global defaults are unchanged):

  ```sql
  select defaclrole::regrole, defaclnamespace::regnamespace, defaclobjtype, defaclacl
  from pg_default_acl
  where defaclrole = 'postgres'::regrole
    and defaclnamespace = 'public'::regnamespace
    and defaclobjtype = 'r';
  ```

  On rollback restore only the previously recorded browser grants with `alter default
privileges for role postgres in schema public grant ... on tables to anon, authenticated`,
  preserving any recorded grant options. No row (or no browser grants in the ACL) means there
  are no prior schema-specific browser defaults to re-grant; do not invent new ones.

- **Verification:** `bun run db:reset && bun run test:db` replays all migrations and runs the
  role matrix. Alongside the steady-state new-table probe, a regression seeds browser-role
  default grants, proves they reach a new table, then replays this actual migration after
  temporarily removing its conflicting owner-read policies. A second table must inherit no
  browser privileges. The existing local-only helper rolls back all grants, tables, and policy
  changes, so the regression needs neither a copied revoke statement nor a separate harness.

## 20261115120000 — OAuth device codes for the coach CLI (2026-11-15)

**File:** `supabase/migrations/20261115120000_oauth_device_codes.sql`

**Change:** Adds `public.oauth_device_codes`, one row per RFC 8628 device authorization
started by `POST /api/oauth/device/code`. Only the SHA-256 hex of the device code is
stored (`device_code_hash`, unique). `status` is checked to `pending`, `approved`,
`denied` or `consumed`; approved and consumed rows must carry `user_id` and `grant_id`
(`grant_id` references `oauth_grants` with `on delete cascade`). A partial unique index
keeps `user_code` unique among pending rows only, and `expires_at` is indexed for the
backend's opportunistic purge of rows that expired more than a day ago.

**Access:** Server-only, like `oauth_authorization_codes` and `oauth_refresh_tokens`:
RLS is enabled with no client policies. Table privileges are also revoked from
`public`, `anon` and `authenticated` and granted to `service_role`, so the table stays
closed even where a hosted project grants browser roles DML by default. The RLS role
matrix lists it under `SERVER_ONLY_TABLES`.

**Why:** `coach login` must work from a remote or headless agent harness: the CLI shows
a short code, the athlete approves it on `/device` in any signed-in browser, and the CLI
polls `/api/oauth/token` with the device-code grant (#568).

**All environments:** Apply via `supabase db push` (or `bun run db:reset` locally). The
migration only adds a table; deploy it before the application change that writes to it.
Preview and production are separate Supabase projects and must each be applied.

## 20261118061831 — Committed data-change context (2026-11-18)

**File:** `supabase/migrations/20261118061831_coach_data_changes.sql`

**Change:** Adds `coach_data_changes`, insert/update capture triggers on `activities` and
`recovery_logs`, the bounded `get_coach_data_changes(text, uuid)` reader, and a GIN index on
successful assistant-reply event receipts. Capture happens in the record transaction, including
existing activity/source RPCs, so a rollback cannot leave a success notice. No write path or activity
materialization behavior changes. Timestamp/plan-matching/summary bookkeeping and identical wellness
upserts (including legacy ID churn) do not generate extra events.

**Why (issue #591):** CLI/sync writes otherwise leave conversation history unaware of new training
data. The next coach turn receives coalesced created/updated counts and dates, not a fabricated
athlete message. Exact event IDs in a successfully persisted assistant reply acknowledge only that
turn's snapshot; failures, concurrent new writes, and events beyond the 256-event page remain pending.
Receipts are scoped to the owning conversation and independent of compactable model items.

**Security note:** The log has RLS and no browser policies or privileges; the reader is service-role
only and the API derives athlete/thread IDs on the server. Events contain identifiers, dates, closed
source/type labels, and operation only—no measurements, notes, filenames, tokens, or raw files.
Events remain until account deletion. Transcript receipts remain until conversation or account
deletion. A new conversation can therefore receive older events that the deleted conversation
already acknowledged.

**All environments:** Additive migration; apply before deploying the summary/prompt reader. There is
no historical backfill or remote apply in this PR. Existing records remain authoritative, but only
post-migration writes generate notices. Preview and production must be migrated independently. Local
transactional tests can exercise the migration on the existing local stack and roll back on exit,
without resetting personal local data.

## 20261126074815 — Exact activity file identity (2026-11-26)

**File:** `supabase/migrations/20261126074815_activity_source_content_identity.sql`

**Change:** Extends the existing `create_activity_with_source` RPC to persist optional
`p_source.content_hash`, validated as lowercase SHA-256 for recorded FIT, GPX and TCX uploads.
The existing partial unique index rejects equal live hashes per athlete. The transaction rolls
back both the losing activity and any change notice. Existing sources are not modified.

**Why (#397 Phase 2a):** Byte-identical replays should not create duplicate calendar entries or
inflate load. Archive members have independent identities; similarity is not a rejection key.

**Security note:** The RPC signature and service-role-only grants are unchanged. The app hashes
bytes read through the athlete-scoped storage proxy, not a digest supplied by a client. No new
permissions are granted.

**All environments:** Apply the migration before deploying the app writer that passes
`content_hash`. Older app versions can omit it; a newer app must not write against the old RPC,
which rejects unknown keys. No hosted backfill, trigger removal, or Intervals migration is needed.

## 20261129231921 — Backfill compatibility with exact file identity (2026-11-29)

**File:** `supabase/migrations/20261129231921_activity_sources_backfill_file_identity.sql`

**Change:** Replaces the batch and verification RPC bodies to accept a canonical lowercase
SHA-256 on a supported upload source. Batch replay still requires the locked activity's
bootstrap row to match in every other non-timestamp field; verification still checks the
original capture invariants. New bootstrap rows still have a null hash. No source or checkpoint
is rewritten by the migration.

**Why (#533, #397):** The legacy query flagged three capture errors and three rerun conflicts
on 2026-11-29 in production (215 activities, two clean passes recorded, zero holes and zero
live-source errors). A read-only diagnostic found three compatible hashes and no other capture
or batch mismatch. It did not rehash the files. Preview was complete and clean but did not
reproduce the hashed case. This explains the historical flags without rerunning the backfill.

**Security note:** Existing signatures, service-role-only execution, empty search paths, and
transaction/locking behavior are unchanged. A compatible digest is not proof of the original
bytes or of which writer inserted the row.

**Hosted status (2026-12-06 UTC):** Shared preview and production already record this version,
and their deployed batch and verifier bodies exactly matched the migration in #605. The old
status query flagged 11 capture errors and 11 rerun conflicts in production; the hash-aware
[read-only status query](activity-sources-backfill.md#read-only-status-check-completed-environments)
reported zero holes, live-source errors, capture errors, and rerun conflicts in both projects
(61 preview and 223 production activities). Both retained their November 4 completion markers
and two clean passes. This is migration-history reconciliation: do not reapply, repair the
migration history, or run backfill RPCs on these completed projects. PR C remains blocked on
independent telemetry and writer-deployment gates.

## 20261206030000 — activity sources contract step (2026-12-06)

**File:** `supabase/migrations/20261206030000_activity_sources_contract.sql`

**Change:** In this order:

1. Revokes INSERT on `public.activities` from `public`, `anon`, `authenticated` and
   `service_role`. UPDATE and DELETE are unchanged. `create_activity_with_source` is
   `SECURITY DEFINER` and owned by `postgres`, so it still inserts.
2. Drops the `activities_capture_legacy_source` trigger and its function.
3. Drops `activity_sources_backfill_preflight()`, `activity_sources_backfill_batch(integer)`,
   `activity_sources_backfill_verify()`, the `activity_sources_backfill_progress` table and
   the backfill-only `activities_backfill_keyset_idx` index. The functions are dropped
   explicitly because PL/pgSQL bodies are not dependency-tracked.

The RPC still sets the transaction-local `app.activity_source_bootstrap` marker. Nothing
reads it any more, so it is harmless.

**Why (#533 PR C, #397 Phase 1):** Phase 1's invariant is that every activity has exactly
one live source. Until now it relied on a trigger that silently patched up direct inserts.
After this migration the shadow writer is the only insert path, so any writer that was missed
fails with `42501` instead of writing an activity that has no source. The operator CLI
`tools/activity-sources-backfill/` and its DB tests are removed in the same change.
[The runbook](activity-sources-backfill.md) is kept as a historical record.

**Security note:** This only removes privileges. Application roles now reach `activities`
inserts solely through the service-role-only RPC. The RLS role matrix asserts that
`service_role` is denied a direct insert and can create an activity, with its source,
through the RPC.

**Gate evidence (read-only, collected 2026-12-06 ~03:00 UTC):** No hosted write, RPC call or
test insert was made. The runbook asked for a different telemetry route; it is replaced as
explained below.

| Evidence                                                   | Preview (`psbteexygkspyotkyflc`)                       | Production (`ejogxwyxmjbnnlvxzmji`)                    |
| ---------------------------------------------------------- | ------------------------------------------------------ | ------------------------------------------------------ |
| Backfill complete, two clean passes                        | yes (2026-11-04; rechecked hash-aware on 2026-12-06)   | yes (2026-11-04; rechecked hash-aware on 2026-12-06)   |
| Holes (activities with no source)                          | 0 of 61                                                | 0 of 223                                               |
| `pg_stat_statements` window (`stats_reset`, `dealloc`)     | since 2026-10-15 17:32 UTC, 0 evicted, `track=top`     | since 2026-10-14 16:02 UTC, 0 evicted, `track=top`     |
| Direct `INSERT INTO activities` calls (any role) in window | 4 = activities created 10-19, 10-22, 10-29 (pre-#534)  | 37 = activities created 10-18, 10-28, 10-29 (pre-#534) |
| Activities created after #534 vs RPC calls                 | 7 created; 12 RPC calls (includes rejected/duplicates) | 43 created; 43 RPC calls                               |
| `DELETE`/`TRUNCATE`/`COPY` on `activities` in window       | none                                                   | none                                                   |
| Functions that insert into `activities`                    | only `create_activity_with_source`                     | only `create_activity_with_source`                     |
| INSERT holders on `activities`                             | `service_role`, `postgres`                             | `service_role`, `postgres`                             |
| RPC `prosecdef` / owner                                    | true / `postgres`                                      | true / `postgres`                                      |

Every direct insert recorded since the statistics reset is accounted for by an activity
created before the RPC writer shipped in #534. With no deletes, no truncates and no evicted
statements, a later direct insert could not hide behind those counts. The counts are taken
inside the database, so they cover every writer, not just the Vercel app.

**Writer deployment:** Production on Vercel serves `694d6cd`. All 26 distinct preview
deployment commits from the last 30 days contain #534 (`16b542b`). In this repository, every
insert path (`create_activity` and `create_intervals_activity` in
`backend/repos/supabase_repo.py`) goes through the RPC. The Garmin sidecar and coach CLI
upload through the API.

**Substituted telemetry:** Hosted `postgres_logs` returned no rows before 2026-12-05, so it
keeps about a day of history. That is not enough to reconstruct the runbook's multi-day,
LOG-line zero-capture window after the fact, so the window was replaced by the durable
`pg_stat_statements` evidence above. On 2026-12-05 the log stream did carry `LOG`-severity
entries (checkpoint lines), with zero trigger captures. `log_min_messages` is `warning` in
both projects; `LOG` ranks above `WARNING`, so the trigger line would have been emitted.

**All environments:** Merging to `main` lets the Supabase GitHub integration apply this to
both projects; both default branches track `main`. Before merging, re-run the hole check and
the direct-insert count to confirm they still match. Deploy no application code that
inserts into `activities` directly; none exists. Rollback is to re-grant INSERT to
`service_role` and re-create the trigger from `20261027190000`. The backfill objects are not
needed again: shadow-written rows always have a source.

## 20261222000000 — workout reminder preferences, push subscriptions and delivery ledger (2026-12-22)

**File:** `supabase/migrations/20261222000000_workout_reminders.sql`

**Change:** Adds three server-only tables for the first slice of #665:

- `notification_preferences`: one row per athlete with `workout_reminders_enabled` (default
  off), `workout_reminder_time` (default `07:00`, athlete-local) and the browser-reported IANA
  `time_zone`. A check constraint refuses an enabled row without a time zone.
- `push_subscriptions`: one row per browser Web Push subscription, unique on `endpoint`, with
  the RFC 8291 receiver keys and success/failure bookkeeping. The backend deletes a row when
  the push service answers 404 or 410.
- `workout_reminder_deliveries`: the idempotency ledger, keyed by `(user_id, local_date)`. The
  scheduler inserts the row before sending, so overlapping or retried runs cannot send twice.

**Security note:** RLS is enabled with no client policies; `anon` and `authenticated` hold no
privileges and only `service_role` can read or write. The endpoint URL and receiver keys are
treated as secrets: the backend never logs them and never returns them to the browser.

**All environments:** Additive. Apply before deploying the application change, otherwise the
new `/api/notifications/*` endpoints return 503 (see
[Deployments ahead of their migrations](#deployments-ahead-of-their-migrations)). No backfill:
every athlete starts opted out. Local transactional tests apply the file inside a rolled-back
transaction, so they do not reset local data.

## 20261222120000 — track push subscription registration time separately (2026-12-22)

**File:** `supabase/migrations/20261222120000_push_subscription_registered_at.sql`

**Change:** Adds `registered_at timestamptz not null default timezone('utc', now())` to
`public.push_subscriptions` and backfills any existing rows from `created_at`. Send-result
bookkeeping (`record_push_success`, `record_push_failure`) updates `push_subscriptions` and
bumps `updated_at` through its trigger, so browser-cap eviction orders by `registered_at`
instead of `updated_at` to evict the least recently registered browser.

**All environments:** Additive. Apply alongside `20261222000000` before deploying the
application change. No new grants or RLS policies (inherits `push_subscriptions` table
permissions). Local transactional tests apply the file inside a rolled-back transaction when
the column is absent.

## 20261222173644 — snapshot reminder workouts (2026-12-22)

**File:** `supabase/migrations/20261222173644_reminder_workout_snapshot.sql`

**Change:** Adds a service-role-only, security-invoker function that returns each scheduler
chunk's workouts as a single JSON value. The query uses one database snapshot and is not
truncated by PostgREST's table row limit, even while workout dates change.

**All environments:** Additive; apply before deploying the scheduler change. A deployment
that precedes this migration cannot read reminder workouts and must retry after migration.

## 20261222175334 — atomic reminder opt-in (2026-12-22)

**File:** `supabase/migrations/20261222175334_atomic_reminder_opt_in.sql`

**Change:** Adds a service-role-only, security-invoker function that locks a currently owned
push subscription through the opt-in preference write. Transfers or deletions that win first
cause a 409 instead of acknowledging an opt-in with no browser. Omitted time zones remain
untouched, including during concurrent registration refreshes. A later transfer can still
remove the last device after opt-in; the scheduler never claims a day without a device.

**All environments:** Additive; apply before deploying the opt-in route. Until then, enabling
reminders cannot use the new function; opt-out remains available.

## 20261226033000 — include active-plan selection in reminder workout snapshot (2026-12-26)

**File:** `supabase/migrations/20261226033000_reminder_active_plan_workout_snapshot.sql`

**Change:** Adds a service-role-only, `security invoker` function
`public.reminder_active_plan_workout_snapshot(text[], date, date)` that resolves each
athlete's newest active plan and joins its `plan_workouts` in a single SQL statement (one
MVCC snapshot), returning `{"active_plans": {...}, "workouts": [...]}`. Previously the
scheduler read `training_plans` and `plan_workouts` in separate requests, so a concurrent
plan replacement could pair the old active-plan ID with the replacement workouts and record
a false `nothing_scheduled` decision for the day. Uses a separate function name so any older
deployment calling `reminder_workout_snapshot` keeps its existing JSON array contract during
migration-first rollout.

**All environments:** Additive; apply before deploying the updated scheduler read.
`anon` and `authenticated` hold no execute privilege; only `service_role` can execute it.

## 20261226034500 — atomic reminder claim with live consent, ownership and plan check (2026-12-26)

**File:** `supabase/migrations/20261226034500_atomic_reminder_claim.sql`

**Change:** Adds a service-role-only, `security invoker` function
`public.claim_workout_reminder_day(text, date, text, uuid[], integer, uuid, time, text)` that
locks the athlete's currently owned `push_subscriptions` (in `id` order, matching
`enable_workout_reminders` to avoid deadlocks) and `notification_preferences` (`for share`),
verifies `workout_reminders_enabled = true`, verifies `workout_reminder_time` and `time_zone`
still match the window the scheduler selected (returning `schedule_changed` without claiming
if edited mid-run), requires at least one owned subscription for every claim outcome, rechecks
after locking the athlete profile and active plan rows, in one statement snapshot, that the active plan and
the day's workout eligibility still match the snapshot (verifying open scheduled unmatched
non-rest workout IDs for `sending` (the ledger retains only the first 20), verifying all non-rest workouts are resolved for
`already_done`, and verifying no non-rest workouts appeared for `nothing_scheduled`), inserts
the `(user_id, local_date)` ledger row with `on conflict do nothing`, and returns the live
subscriptions to dispatch to. Rejects opt-outs, schedule edits, shared-browser takeovers, plan
replacements, and workout status/match edits committed before claim validation. Plan creation
serializes on the profile and direct active-plan updates on the plan row until the claim commits;
workout rows remain unlocked. Workout edits after the recheck and any changes after the claim
returns cannot cancel the claim or an already-authorized dispatch.

**All environments:** Additive; apply before deploying the updated scheduler claim call. If an
earlier version of this unmerged migration was applied locally, recreate the claim function from
the final migration before testing; migration history alone will not replay its changed body.
`anon` and `authenticated` hold no execute privilege; only `service_role` can execute it.
