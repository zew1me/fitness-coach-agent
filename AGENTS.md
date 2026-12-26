# AI Agent Based Endurance Coaching

This file provides guidance to agents when working with code in this repository.

## What This App Is

A ChatGPT like experience for endurance coaching. Athletes log in via magic link, manage their fitness profiles, and submit check-ins, and get plans.

## Commands

### Package manager: Bun

```bash
# Local dev (local Supabase + Next.js in one command)
bun run dev:local   # starts local Supabase if needed, then next dev against it
bun run db:start    # start local Supabase stack only
bun run db:stop     # stop local Supabase stack
bun run db:reset    # wipe + replay all migrations locally

# Remote dev (uses .env.local which points to the hosted Supabase project)
bun dev          # Next.js dev server
bun run build    # Production build
bun run lint     # ESLint (zero warnings)
bun run lint:css  # Stylelint on CSS
bun run lint:actions  # actionlint (pinned zew1me fork) on GitHub workflows
bun run typecheck  # tsc + Next.js typegen
bun run test     # Vitest unit tests (tests/web/)
bun run check    # lint + lint:css + lint:actions + typecheck + test + ast-grep:check + react-doctor
bun run cpd      # jscpd copy-paste detection over app/ components/ lib/ api/ backend/
bun run knip     # unused files, exports and dependencies
bun run react-doctor  # React Doctor: React correctness, a11y and security diagnostics
bun run eval     # golden coach scenarios against local Supabase + real models (docs/evals.md)
bun run eval:private -- pull   # fetch private eval fixtures into .evals-private/ (docs/evals.md)

# Python backend and uv workspace tools
uv run pytest                         # all Python and workspace-tool tests
uv run pytest tests/python/test_api.py  # single application test file
uv run pytest tools/garmin-sidecar/tests/  # Garmin workspace tool
uv run pytest tools/self-data-backup/tests/  # backup workspace tool
uv run pytest tools/reachability-check/tests/  # reachability workspace tool
uv run pytest tools/coach-cli/tests/  # coach CLI workspace tool (docs/coach-cli.md)
uv run pytest tools/eval-backend/tests/  # clock-shifted backend for evals (docs/evals.md)
uv run pytest -k "test_name"         # single test
uv run ruff check .                  # lint
uv run ruff format .                 # format
uv run ty check                      # type checking
uv run vulture                       # dead-code detection
uv run reachability-check check      # unreachable routes, client paths, backend modules
```

## Scripts and local tools

Before adding or expanding repository automation, read [SCRIPTS.md](SCRIPTS.md). Keep narrow,
one-shot repository glue in `scripts/`; build durable, configurable, dependency-owning, or
user-facing Python CLIs as Typer packages under `tools/` in the uv workspace. Update the shared
lockfile and root checks whenever a workspace tool is added.

### Agent preview E2E credentials

Agents that test Vercel preview deployments (throwaway inbox, invite code, automation bypass,
preview Supabase) read a gitignored `.env.agent`. A human creates it once with
`scripts/setup-agent-e2e.sh`; run `scripts/setup-agent-e2e.sh --check` to see which gates are
missing. Keys and their sources are documented in `.env.agent.example`. A linked worktree has its
own `.env.agent`, so copy it in or set `AGENT_ENV_FILE`. Never point it at the production
Supabase project.

### Private eval fixtures

Real athlete data for evals lives in private R2 buckets, never in the repo. With credentials in
the shell or in the file named by `PRIVATE_FIXTURES_ENV_FILE`, `bun run eval:private -- pull`
fills the gitignored `.evals-private/`; without them it prints a skip notice and exits 0 (nothing
is pulled). Scenarios that `require` `private_data` are skipped whenever `EVAL_PRIVATE_PREFIX` is
unset or `.evals-private/.manifest.json` is missing, so fixtures left by an earlier pull still
count after the credentials are removed. Never commit `.evals-private/`, paste its
contents into issues or PRs, or pass `PRIVATE_FIXTURES_*` values to an eval process. Setup and
rotation: [docs/evals.md](docs/evals.md#private-fixture-store) and
[BOOTSTRAP.md](BOOTSTRAP.md#private-eval-fixture-store).

## ast-grep guardrails

Use the locally pinned `ast-grep` CLI to discover and preserve repository-specific structural
contracts; it complements, but does not replace, ESLint, Ruff, or type checking.

- Before an unfamiliar change, use an AST query from [`docs/ast-grep.md`](docs/ast-grep.md) to find
  existing implementation patterns rather than relying on text matches.
- After an edit, run `bun run ast-grep:changed`; before handing work off, run
  `bun run ast-grep:check`.
- Add a rule only for a demonstrated review, regression, or incident pattern. Each rule needs
  valid and invalid cases under `.ast-grep/rule-tests/`; keep it narrowly scoped and free of
  false positives. Use a tested interactive rewrite for mechanical migrations.

## External Service CLI Tools

Use these CLIs when they match the task. Verify availability before use:

```sh
command -v <tool>
```

| Tool       | Use it for                                                                 | Progressive-disclosure brief                               |
| ---------- | -------------------------------------------------------------------------- | ---------------------------------------------------------- |
| `vercel`   | Deployments, runtime logs, project settings, and environment variables     | [`docs/cli-tools/vercel.md`](docs/cli-tools/vercel.md)     |
| `supabase` | Local services, migrations, database checks, and hosted project operations | [`docs/cli-tools/supabase.md`](docs/cli-tools/supabase.md) |
| `sentry`   | Issues, events, traces, logs, releases, and Sentry API access              | [`docs/cli-tools/sentry.md`](docs/cli-tools/sentry.md)     |

Do not load every brief preemptively. Select the relevant tool, then read its brief before an
unfamiliar, destructive, externally visible, or organization-specific operation. The catalog and
loading order live in [`docs/cli-tools/README.md`](docs/cli-tools/README.md).

### CodeGraph

Local structural code graph for navigating unfamiliar or large repositories. It relies on a
generated local `.codegraph/` index. Invoke the local development dependency with
`bunx --no-install codegraph`.

Use when you need to:

- locate symbols and their definitions
- understand callers, callees, imports, or inheritance
- trace relationships between multiple symbols
- estimate the blast radius of a change
- identify tests likely affected by changed files
- orient within a large repository without repeatedly scanning it

Prefer ordinary `rg`, `fd`, file reads, or LSP for simple exact lookups. Before structural queries,
generate or update the local `.codegraph/` index.

Read: [`docs/cli-tools/codegraph.md`](docs/cli-tools/codegraph.md)

Prefer repository-defined commands over hand-built equivalents, deterministic non-interactive
execution, bounded output, and machine-readable output when supported. Use this discovery order:

1. Read the tool's project brief.
2. Run `<tool> --help`, then the command group's or exact command's `--help`.
3. Consult upstream documentation only if the brief and installed CLI help are insufficient.

## Architecture

### Runtimes

- **Next.js 15 frontend** (TypeScript, Supabase Auth, App Router)
- **Python FastAPI backend** running on Vercel Functions (`api/index.py` entrypoint)

### Frontend (`app/`, `components/`, `lib/`)

Next.js 15 App Router. Key pages:

- `app/login/page.tsx` — magic link OTP via Supabase
- `app/auth/callback/route.ts` — Supabase auth callback
- `app/consent/page.tsx` — OAuth consent UI (POSTs to `/api/oauth/authorize/decision`)
- `app/profile/page.tsx` — athlete profile management
- `app/calendar/page.tsx` — read-only training calendar (past 42 days + upcoming 8 weeks of planned workouts and recorded activities via `GET /api/calendar`; issue #212 MVP)

`lib/` contains shared TS utilities: Supabase browser client (`supabase.ts`), Zod schemas (`schemas.ts`), TypeScript types (`types.ts`), and site config (`site.ts`).

### Python Backend (`api/`, `backend/`)

`api/index.py` is the Vercel Functions entrypoint (FastAPI app). Domain logic lives in `backend/`:

- `backend/config.py` — Pydantic Settings (reads env vars)
- `backend/models/` — Pydantic models: `auth.py` (OAuth + JWT), `training.py` (plans, workouts, goals), `storage.py` (R2)
- `backend/repos/` — Supabase persistence: `oauth_repo.py` (grants/codes/refresh tokens), `supabase_repo.py` (athlete profiles + check-ins)
- `backend/services/` — Business logic: `auth.py` (PKCE OAuth flow, JWT issuance), `plan_composer.py` (daily workout composition from the plan skeleton), `r2.py` (Cloudflare R2 presigned URLs)

`api/index.py` has a centralized `PostgRESTAPIError` exception handler that maps
Postgres SQLSTATE codes to the shared 409/422/503 response contract. Route handlers
should normally let `PostgRESTAPIError` propagate to it and catch only transport-level
`httpx.HTTPError`. Catch `PostgRESTAPIError` locally only when an endpoint intentionally
requires a different response contract, and document that exception at the catch site.

### Plan lifecycle & adjust semantics

There is **one active plan** per athlete, and it is the source of truth for the
calendar (`GET /api/calendar`) and compliance (`get-compliance-summary`), both of
which read the single canonical `plan_workouts` table. The calendar read enforces
this invariant directly (`_scope_planned_workouts_to_active_plan` in
`api/index.py`, issue #315): it drops future, `status='scheduled'`, unmatched rows
belonging to non-active plans at read time — the read-time mirror of
`delete_future_scheduled_workouts` — so correctness no longer depends solely on
the generate-time cleanup side-effect. History (past/completed/matched rows) from
superseded plans is preserved.

- **Generate** (`POST /api/engine/generate-plan-structure`) = _new plan_. It inserts a
  new `training_plans` row, supersedes the prior active plan (status flip), and then
  **cleans up** the superseded plan's future scheduled workouts via
  `delete_future_scheduled_workouts` so the calendar shows a single coherent timeline.
  A genuinely new goal is allowed to start compliance fresh; completed/matched workouts
  stay on the superseded plan and are no longer counted because compliance reads only
  the active plan, so the percentage resets. Prefer adjust over regenerate when you
  want to preserve history.
- **Adjust** (`POST /api/engine/adjust-plan {plan_id, reason}`) = _edit future in place_.
  It never spawns a new plan; it recomposes only the remaining weeks (`from today+1`) on
  the **same** `plan_id` from the plan's stored `phases` skeleton, preserving the TSS ramp.
  Completed/matched workouts are never touched, so compliance history (and %) is intact.
  Each adjust appends an audit entry to `training_plans.generation_context.adjustments`.
- **Finished goals (#701):** an active goal whose `target_date` has passed is finished even if
  never marked completed. Generate never auto-selects it (the first _current_ goal, or none, is
  used) and rejects an explicit `goal_id` for it with 409 telling the coach to complete or
  abandon it via `update_goals`; the athlete summary's CTL target and active-plan load check also skip it. Undated goals
  and goals dated today still count.
- **Cleanup primitive:** `delete_future_scheduled_workouts` only removes _future,
  `status='scheduled'`, unmatched_ rows — completed/matched rows carry
  `actual_activity_id`/`completion_source` and are history. Both generate-cleanup and
  adjust reuse it.
- **Schedule feeds composition (#232):** `compose_plan_workouts` honors the weekly pattern
  _and_ dated `schedule_overrides` (unavailable date ⇒ forced rest; `max_hours` caps that
  day's TSS). `update-schedule` merge semantics: `weekly_pattern` = full replacement;
  `overrides` = per-date upsert on `(user_id, override_date)`.

No new tables were introduced for this lifecycle work (all app-level).

### Workout reminders (Web Push)

Opt-in morning reminders on days with a planned workout (#665) are delivered by Web Push, not
the in-tab Notification API that #222 uses. A Vercel schedule (`schedules` in `vercel.json`,
every 30 minutes, `CRON_SECRET` bearer) calls `/api/notifications/workout-reminders/run`; the
`(user_id, local_date)` row in `workout_reminder_deliveries` is inserted before sending and is
the idempotency key, so keep any new sender behind that claim. Only the active plan's open,
non-rest workouts for the athlete-local day count. Never log push endpoints or receiver keys.
Design, setup and follow-ups: [docs/workout-reminders.md](docs/workout-reminders.md).

### OpenAI model resilience

Coach turns use the model ladder defined in `lib/agent/model-tiers.ts`: `gpt-6-luna`
(medium), then `gpt-5.4-mini` (medium), then `gpt-6.1-terra` (low). SDK calls retry
429/503/network failures before the orchestrator falls back to the next model. The
module-scope circuit breaker opens after three consecutive rate-limited turns,
allows one lazy half-open probe after its cooldown, and automatically closes on
success. Breaker state is per serverless instance, not org-global; the first request
after cooldown is its heartbeat because Vercel may freeze instances between requests.

Reasoning effort is a fail-closed compatibility boundary. Every configured effort
must pass through `clampEffort()` before reaching `modelSettings`; update
`MODEL_SUPPORTED_EFFORTS` only after confirming the model's documented support.

### OAuth Flow

The app implements OAuth 2.0 PKCE as a provider (not consumer). ChatGPT is the OAuth client. Key endpoints:

- `GET /.well-known/oauth-authorization-server` — discovery
- `GET /api/oauth/authorize` — start flow (redirects to login if unauthenticated)
- `POST /api/oauth/authorize/decision` — user approves/denies consent
- `POST /api/oauth/token` — exchange code for tokens
- `POST /api/oauth/revoke` — revoke grant

Consent grants are durable (persisted to `oauth_grants` table). The `require_user_context()` FastAPI dependency validates bearer JWTs on protected endpoints.

### Database (Supabase + Postgres)

Migrations in `supabase/migrations/`:

- `0001_schema.sql` — initial schema (athlete profiles, check-ins, OAuth tables, chat tables, etc.)
- `0002_nutrition.sql` — nutrition tracking
- ... see dir for more.

When introducing a new migration, update `docs/supabase-migration-history.md`
in the same change so migration ordering and any environment-specific repair
notes stay current.

Use separate Supabase projects per environment (development (local) / preview / production).
Every PR preview shares the preview project, which receives migrations from `main`, so a PR
preview runs ahead of that PR's own migrations: endpoints that need them return 503 or
degrade until the migrations reach that project (#703).
See [docs/supabase-migration-history.md](docs/supabase-migration-history.md#deployments-ahead-of-their-migrations).

Browser roles (`anon`, `authenticated`) never write application tables directly. Every write goes
through the FastAPI backend or a Next.js server route using `service_role`; the browser and SSR
Supabase clients only call `supabase.auth.*`. `anon` holds no table privileges, `authenticated`
holds no INSERT/UPDATE/DELETE/TRUNCATE, and RLS only has SELECT policies (an athlete can read
their own rows). A table that needs client writes is an explicit exception: grant the privilege,
add a write policy that also verifies parent ownership, and list it in `CLIENT_WRITABLE_TABLES`
in `tests/python/test_rls_matrix_db.py`. Listing it there only exempts it from the grant and
policy checks; also update `test_athlete_cannot_insert_rows` and the parent-attachment denial
tests so they accept the intended owner writes and still reject cross-athlete ones.

### Chat persistence

`chat_messages` stores each turn as a `parts jsonb` array matching the AI SDK [`UIMessage`](https://sdk.vercel.ai) shape — text parts, file parts, tool-call parts, and reasoning parts ride together on one row. This mirrors vercel/chatbot's `Message_v2` table.

The legacy `chat_messages.content` text mirror and the separate `chat_attachments` table were dropped by `20261106120000_drop_legacy_chat_content_and_attachments.sql` (#303); `parts` and `attachments` are the only message payload columns.

#### Compaction

See [docs/COMPACTION_DESIGN.md](docs/COMPACTION_DESIGN.md).

#### History search (#637)

The lead coach exposes a read-only `search_chat_history` tool (`POST /api/engine/search-chat-history`) for parameterized search over the authenticated athlete's own `chat_messages` text parts. Athlete identity comes strictly from `require_user_context()`, `persona` is bound server-side from the tool context (`lead_coach`), and results are capped by rows (default 10, max 20), excerpt/total characters (500 / 4,000), and scan window (1,000 messages) with explicit quoted-history framing. See [docs/COMPACTION_DESIGN.md](docs/COMPACTION_DESIGN.md#transcript-recall-637).

### Storage

Cloudflare R2 via S3-compatible API, kept behind the backend (#98). `POST /api/chat/attachments/presign` validates the content type and reserves a user-scoped object key; it mints no storage-signed URL (`upload_url` is always empty, kept only for wire compatibility). The client then sends the bytes to the `POST /api/chat/attachments/upload` proxy, which writes to R2 with server-side credentials, so R2 bucket CORS stays unconfigured. Do not reintroduce a browser-direct presigned upload without configuring exact R2 CORS origins (see `BOOTSTRAP.md`). The returned `public_url` should be the canonical reference used everywhere downstream.

Chat uploads still use the Vercel multipart proxy (not direct-to-R2). The browser lazily
compresses JPEG/PNG/WebP files ≥4.0 MB to JPEG (2560 px, quality 0.8, ~3.8 MB target),
stripping EXIF; GIFs and ZIP files are never compressed. A GPX/FIT/TCX file over 4.4 MB
(and at most 25 MB, the server's per-member cap) is packed losslessly into a single-entry
deflate zip (`lib/activity-zip.ts`, native `CompressionStream`, no dependency) and uploaded
as `application/zip`, so the existing bounded `process-uploaded-zip` path parses it; if
the zip is still over the cap the upload is rejected (lossy shrinking is #598). Packs run one
at a time per tab (FIFO, sharing the 60 s preparation timeout) and reject promptly on abort. All prepared uploads
are capped at 4.4 MB to leave framing room under Vercel's 4.5 MB request limit. Compression
has a separate 60 s timeout and a progress chip. Compression is limited to one in-flight
library call per tab, including after timeout until the decoder settles, because main-thread
decoding cannot be cancelled. Separate image picks, drops and pastes queue in FIFO order;
the 60 s preparation budget includes queue waiting, and cancelled queued work never decodes.
Discarding the draft (for example, navigating to the calendar) cancels preparation/uploads
and prevents stale progress or a completed presign from starting an abandoned upload. To avoid an extra worker copy in Vercel
deployment artifacts (57,069 bytes in 2.0.2; the whole package is ~860 KB), the worker
script is fetched from an exact-version CDN URL with
SHA-384 integrity verification, then executed via a verified blob URL. Fetch/integrity
failure falls back to the locally bundled library on the main thread, never unverified
CDN code. When upgrading the dependency, update the URL and hash in
`lib/image-compression.ts`; a drift test checks both against the installed package.

### Courses versus recorded activities (uploaded GPX/FIT/TCX)

An uploaded route file is a **course** — something the athlete plans to do — not a
completed activity. It must never reach `activities`. Persisting one credits the athlete
with a workout they have not done, dates it today (a course has no real start time), and lets
it compete to satisfy a planned workout.

Classification is **from the file only**; there is deliberately no model-judged override
and no `treat_as` parameter, because the file answers the question definitively and
tool-selection ambiguity is already a known failure mode (#336). Each format offers
different evidence, so each is tested separately (`backend/engine/gpx_parser.py`):

| Format | Course when                                                    | Why not the others' test                                                                    |
| ------ | -------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| GPX    | the track/route spans no **elapsed** time                      | GPX has no course marker of its own                                                         |
| FIT    | no `session`, plus a `course` message or `file_id.type=course` | FIT course timestamps are synthetic, so absence-of-time would misfire                       |
| TCX    | no `Activity` anywhere, but a `Course` exists                  | `<Activities>` vs `<Courses>` is structural; Course trackpoints legitimately carry `<Time>` |

**Elapsed time, not the presence of `<time>`.** Route builders stamp synthetic
timestamps — one on the first point, or the same instant on every point — so testing
for absence-of-any-timestamp let those through as recordings. A recording always spans
a positive interval; a course never does. This also covers empty and waypoint-only
files, where reporting a zero-distance course beats writing a phantom workout dated today.

Each format checks the _recording_ evidence first: TCX looks for `Activity` before
`Course`, and FIT for `session` before either course signal, so a file carrying both —
a ride that embeds the course it followed — stays an activity. For TCX that also means
every file which parses today is unaffected; only the case that used to raise
`ValueError` changes.

The parsers return `ParsedActivity | ParsedCourse`; both upload endpoints
(`process-uploaded-file` and the per-member zip path) branch on it. A course is analyzed
by `backend/services/course.py` — terrain from `backend/engine/course_profile.py`, pacing
from `backend/engine/course_analyzer.py` using the athlete's own FTP/weight/threshold
pace — and returned with `kind: "course"`, **writing nothing**. Saved activities carry
`kind: "activity"`. Missing athlete data degrades to terrain plus
`analysis_unavailable_reason`; it never fails the upload.

Sport resolves in three steps: the file's declared type (`<type>`, FIT `course.sport`)
via `canonical_sport`, then pace inference, then `"general"`. A declared type wins over
pace inference for recordings too — pace misreads a stop-heavy ride as a run, and the
file simply says which it is.

**One sport vocabulary (#604).** `backend/engine/sport.py` owns the alias table, collapsing
the full Garmin sport enum (profile 21.222.0) into a small set of endurance buckets that
group the same training stimulus: cycling (including e-bike and mountain bike), running
(including inline skating and cross-country skiing), swimming, rowing (rowing, kayaking,
canoeing and SUP), hiking, walking, strength, yoga, mobility and cardio. Other recognised Garmin sports fold into `"general"` rather than
minting categories of their own. All ingestion paths and `_pair_score` use this table,
so an activity and a plan with different spellings of one bucket still match. FIT
recordings preserve their decoded `sport`, `sub_sport` and `device_profile_name` in
`raw_extraction` and the activity summary; the ambiguous FIT `training` parent resolves through a small
`sub_sport` table (`strength_training` → strength, `yoga` → yoga,
`flexibility_training` → mobility, `cardio_training` → cardio) and otherwise stays
`"general"`. Plan-workout sports are not canonicalized at write time; matching handles the
aliases at comparison time. Endurance buckets are not sport-specific metric semantics:
running threshold recalibration uses actual running disciplines only, never inline skating
or cross-country skiing merely because they share the running aggregate. GPX and TCX recordings
and chat extraction preserve the declared discipline separately from the bucket. A chat correction
can rule out running evidence, but cannot override a recording's non-running discipline. When
matching an activity bucketed as `general`, use its retained concrete discipline, if available,
rather than treating it as a generic workout.

Uploads record `sport_source` and `sport_confidence` as evidence for the original assignment.
An ambiguous single-session FIT can carry a `sport_candidates` hint for strength based on
its working sets with reps or an open strength workout in the active plan on that date.
Hints neither assign a sport nor complete a workout. To correct an existing activity, the
coach looks up its ID and calls `update_activity`; `save_activity_from_text` is for new logs.
Corrections keep the original file evidence, and changed sport/date can trigger a plan rematch.

**Never reintroduce a hardcoded sport fallback.** Pace inference needs elapsed time,
which a course has none of, so the old `"running"` default labelled every uploaded ride
a run. That is not cosmetic: sport is a hard equality gate in
`match_activities_to_workouts` (`backend/services/compliance.py`), so a wrong label makes
an activity silently fail to match its planned workout — and potentially match someone
else's. `"general"` is the honest answer when the file does not say, and the coach is
instructed to ask.

### FIT laps, strength sets and interval structure (#623)

FIT recordings store per-lap splits (`laps`), strength sets (`sets`, each with slot-aligned
`exercises` category/subtype pairs) and a scalar `interval_summary` in `raw_extraction`. Laps
and sets are capped at `MAX_SERIALIZED_FIT_LAPS`/`MAX_SERIALIZED_FIT_SETS` (with
`*_total_count`/`*_truncated` when hit) and exercises at `MAX_SERIALIZED_FIT_SET_EXERCISES`.
`activity_summary.session` carries `lap_count`, `set_count` (working sets only; Garmin's
interleaved rest sets are `rest_set_count`) and `interval_summary`. A lap's phase falls back to
its `wkt_step_index` → `workout_step` intensity when the lap itself only says `active`.
For a multisport file with a unique interval summary, `session_number` is the 1-based
FIT session ordinal, and `session_sport` is the selected session's decoded sport when known.

Responses carrying many activities (`get-recent-activities`, `/api/calendar`, zip uploads)
keep lap/set arrays only for the first few activities that have them (none for the calendar)
and mark the rest with a top-level `fit_structure_omitted`, so they stay far below Vercel's
4.5 MB response limit and the coach's context budget. Keep any new multi-activity response
behind `_bound_fit_structure`/`_without_fit_structure` in `api/index.py`.

### Activity ingestion is being redesigned — read the design before changing a write path

Activities are stored today exactly as ingested, so one workout arriving twice (a FIT upload
plus the Intervals sync of the same ride, a re-uploaded file) becomes two rows that
double-count training load and invent an unplanned session in compliance.

`docs/ACTIVITY_MATERIALIZATION_DESIGN.md` (issue #397) is the proposed replacement: each
ingested input stored immutably in `activity_sources`, with the `activities` row becoming a
projection derived from that set. **Read it before changing any `activities` write path** —
the upload handlers, `intervals_sync`, `repo.update_activity`, or
`backend/services/activity_text.py`.

Every activity has exactly one live `activity_sources` row: the historical backfill is
complete in both hosted environments, and since #533 PR C (`20261206030000`) no application
role may insert into `activities` directly. Create activities only through
`create_activity_with_source` (`SupabaseRepository.create_activity` /
`create_intervals_activity`); a direct insert fails with `42501`, including in test fixtures.
`activities` is not yet recomposed from its sources. The design's status section separates
shipped groundwork from planned behaviour.

### Workouts read from an image (#700)

The lead coach sees an attached image as `input_image` and as the `analyze-screenshot`
extraction text, whose header may include an engine-validated `image_object_key` (never
the client-supplied URL). To log the workouts an image shows, it calls `save_activities_from_image`
with the rows it read, leaving out planned or scheduled sessions the image does not show as done
(the engine cannot tell them apart). `POST /api/engine/save-activities-from-image`
(`backend/services/image_activities.py`) requires a token with the `metrics:write` scope (the
web coach's browser token has every scope) and never re-reads the image: it validates each row,
skips one that matches an active activity on the same date (same sport bucket, or either
side `general`, unless duration or distance shows a clearly different session), and saves
the rest through `create_activity_with_source` as `screenshot_extract`. Provenance is
`ingest_format = 'screenshot'`, `raw_extraction.entered_from = "image"`, and the image's
object key when it is the athlete's own upload. Every row gets its own `saved`,
`duplicate`, `invalid`, `failed` or `needs_confirmation` result. For a row equal to an
earlier image save with an image key on only one side, when both are confirmed or that
save's date has since been corrected (confirmed or not), or for an unclaimed row from the
same image with equal core measurements but changed transcription, the engine holds the
write and returns `needs_confirmation`, not `duplicate`. A row that also matches a
different same-day activity is first reported as its duplicate (neither outcome writes,
and rows without a replay hold get first pick of same-day matches so a held row cannot
take a sibling's only match); once the athlete rules that out, the `confirmed_distinct`
resend is held. The response lists every possible existing activity covered by the token; the coach must disclose all
of them and confirm that the row is distinct from each. If there are more than 20 candidates,
no token is issued and the log must be reconciled separately. If the athlete says it is another
workout, the coach can resend the row
with `confirmed_distinct: true` and the returned token as `key_change_confirmation`,
keeping the same image reference.
The token scopes the confirmation to the row, incoming key and current candidates; it
is not row identity. Retries are not universally safe (for example, a partial keyless
batch has no stable row IDs). Neither confirmation field proves what the athlete said:
it is the coach's assertion, like other athlete-confirmed writes. The
same-day check is evidence, not an identity constraint: equal rows in the same batch can
be distinct workouts. `save_image_activity_batch` returns one complete candidate snapshot
(including prior image rows whose dates were corrected), then rechecks it and commits the
planned writes in the same transaction under a per-athlete lock. A stale decision writes
nothing and the engine replans. This serializes image saves even across tool contexts,
with different image keys, or without a key; it does not lock other ingestion paths.
Automatic plan matching requires `plans:write`; match details are returned only with
`plans:read`. Matching is best effort and a duplicate replay does not retry it, so a
historical activity may remain unmatched if the post-save match was interrupted.

### Unsupported file attachments → text (do not send to the model as `input_file`)

OpenAI's Responses API ingests images natively and can also accept PDFs via `input_file`. Athletes primarily attach activity files — `.fit` (`application/vnd.garmin.fit`) and `.gpx` (`application/gpx+xml`) — which it **cannot** ingest, and it rejects a `filename` sent alongside a `file_url`/`file_id` reference (`400 Mutually exclusive parameters … 'file_id' or 'filename'`). A single rejected content part aborts the stream, surfacing as an **empty assistant bubble**.

**Unsupported file types are rejected at the presign step (400).** `_check_upload_content_type` in `api/index.py` guards `/api/chat/attachments/presign` with an allowlist (`_ALLOWED_UPLOAD_TYPES`). Allowed types: `image/gif`, `image/jpeg`, `image/png`, `image/webp`, `application/gpx+xml`, `application/vnd.garmin.fit`, `application/vnd.garmin.tcx+xml`, `application/zip`, `application/x-zip-compressed` (zip archives are unpacked by `/api/engine/process-uploaded-zip`). Everything else (including PDFs) returns 400 with a message listing the supported types.

Contract: every non-image, non-rejected file part (i.e. `.fit` / `.gpx` activity files) is converted to an `input_text` description that **preserves the link** (`public_url` / `object_key`) so the coach can still resolve it — files are never dropped silently. This is centralized at the `toAgentInputItems` chokepoint (`lib/agent/agent-input.ts`), reusing `convertUnsupportedFilePartsToText` (`lib/agent/message-context.ts`). Never reintroduce a path that emits `input_file` for these types.

**Durable session caveat.** The durable model state (`chat_model_states.items`, used when `COACH_CONTEXT_STRATEGY` ≠ `full_history`) replays every stored item each turn, so one poisoned `input_file` breaks the thread permanently. `SupabaseAgentSession.prepareHistoryItemForModelInput` (`lib/agent/supabase-agent-session.ts`)
strips `input_image` and rewrites already-stored `input_file` → link-preserving text on replay.
The delegation planner and summarizer use a bounded text representation, not raw stored
items as model input. `compaction-history.ts` preserves uploaded file references in that text.

## Environment Variables

See `.env.example`. Required:

- `APP_ENV`, `APP_BASE_URL`, `APP_JWT_SECRET`
- `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`
- `NEXT_PUBLIC_SUPABASE_URL`, `NEXT_PUBLIC_SUPABASE_ANON_KEY`
- `OPENAI_API_KEY` — plan generation
- `R2_*` — file uploads

## Documentation

`docs/` holds living design docs alongside point-in-time artifacts — know which is which before editing:

- Changing the compaction/durable-session subsystem (`lib/agent/responses-item-shapes.ts`, `lib/agent/supabase-agent-session.ts`, `lib/agent/durable-compaction-session.ts`, `lib/agent/orchestrator.ts`) → update `docs/COMPACTION_DESIGN.md` in the same change.
- Adding/changing a Supabase migration → update `docs/supabase-migration-history.md` (see the Database section above).
- `docs/cli-tools/` contains progressive-disclosure briefs for external service CLIs; keep the relevant brief current when project-specific CLI workflows or safety constraints change.
- `docs/github-issues/` is an archive of point-in-time issue proposals, not a living doc — don't update it as code changes.

## Tests

- Web tests: `tests/web/` — Vitest with `environment: "node"` by default; DOM-based component tests use `@vitest-environment jsdom` directive for React rendering and testing-library interactions
- Python tests: `tests/python/` plus co-located `tools/*/tests/` workspace-tool tests — pytest with `asyncio_mode = "auto"`
- Python test config: `conftest.py` for application fixtures; workspace tools should keep tool-specific fixtures local
- RLS role matrix: `tests/python/test_rls_matrix_db.py` (`db` marker, so not in CI; run `bun run db:reset && bun run test:db`) asserts `anon`, two authenticated athletes and `service_role` against every public table. A new public table fails it until it is classified into one of the file's access classes, and it fails if a browser role gains a write privilege or policy outside `CLIENT_WRITABLE_TABLES`
- UI tests: `tests/ui/` — Playwright. The auto-started dev server uses port 3000 in the primary checkout and a stable per-worktree port in a linked git worktree, so concurrent runs in different worktrees never share a server (a worktree never reuses an already-running server, so a rare port collision fails loudly); set `PLAYWRIGHT_PORT` to choose the port, or `BASE_URL` to target a deployed preview
- Coach evals: `evals/` — golden scenarios that replay athlete conversations against the real model ladder, local Supabase only, graded by hard checks plus an LLM-judge rubric (`bun run eval`, or a manual `workflow_dispatch` run of `.github/workflows/evals.yml`; no schedule). Not a PR gate; harness unit tests run in `bun run test`. A coach-behaviour change should run the affected scenarios. See [docs/evals.md](docs/evals.md)
- Touch-device UI tests: name a spec `*.touch.spec.ts` to run it only in the `mobile-touch` Playwright project (iPhone-class emulation with `isMobile`/`hasTouch` on Chromium) instead of the desktop `chromium` project. Use `locator.tap()` for taps and CDP `Input.dispatchTouchEvent` for swipes; it covers the touch/viewport contract, not WebKit rendering

## Local hooks (lefthook)

`bun install` automatically installs git hooks via the `prepare` script — no extra step needed after cloning.

### Pre-commit (fast, autofix)

Runs in parallel on staged files only. Fixes are re-staged automatically (`stage_fixed: true`):

| Hook             | What it does                                                                                               |
| ---------------- | ---------------------------------------------------------------------------------------------------------- |
| `eslint-fix`     | ESLint `--fix` on staged `*.{ts,tsx,js,mjs,cjs}`                                                           |
| `prettier-write` | Prettier on staged `*.{ts,tsx,js,mjs,cjs,json,md,yml,yaml}`                                                |
| `stylelint-fix`  | Stylelint `--fix` on staged `*.css`                                                                        |
| `ruff-fix`       | `ruff check --fix` on staged `*.py`                                                                        |
| `ruff-format`    | `ruff format` on staged `*.py`                                                                             |
| `actionlint`     | Lints staged `.github/workflows/` files with the pinned `zew1me/actionlint` fork (`scripts/actionlint.sh`) |

actionlint needs no manual install: `scripts/actionlint.sh` downloads the pinned `zew1me/actionlint` release (checksum-verified) into `.cache/`. Run it via `bun run lint:actions`; bump the version and digests together in that script.

### Pre-push (full CI gate)

Runs sequentially and mirrors every check in `.github/workflows/ci.yml` (CI runs `cpd`, `knip` and `react-doctor` in the `web` job):

| Step                | Command                                               |
| ------------------- | ----------------------------------------------------- |
| `lint`              | `bun run lint`                                        |
| `stylelint`         | `bun run lint:css`                                    |
| `actionlint`        | `bun run lint:actions`                                |
| `ast-grep`          | `bun run ast-grep:check`                              |
| `ruff-check`        | `uv run ruff check .`                                 |
| `ruff-format-check` | `uv run ruff format --check .`                        |
| `typecheck`         | `bun run typecheck`                                   |
| `ty`                | `uv run ty check`                                     |
| `vulture`           | `uv run vulture`                                      |
| `reachability`      | `uv run reachability-check check` (see below)         |
| `vitest`            | `bun run test`                                        |
| `pytest`            | `uv run pytest`                                       |
| `cpd`               | `bun run cpd` (copy-paste detection, ≤1% duplication) |
| `knip`              | `bun run knip` (dead-code / unused-export detection)  |
| `react-doctor`      | `bun run react-doctor` (fails on errors and warnings) |
| `playwright`        | Full Playwright UI suite                              |

### Reachability gate

`uv run reachability-check check` (`tools/reachability-check/`, issue #417) catches what vulture,
knip and ruff cannot see across the client/server boundary, and fails on:

- a FastAPI route in `api/index.py` whose path no string literal in `app/`, `components/` or
  `lib/` references;
- an `/api/...` or `/.well-known/...` path in those sources that matches no FastAPI route and no
  Next.js `route.ts` handler;
- a module under `backend/engine/` or `backend/services/` that no import chain from the deployed
  entrypoints reaches (an import from tests alone does not count).

Matching is path-level (HTTP methods are not compared) and reads source statically; paths in
comments do not count as callers. Routes come only from `@app.<method>(...)` and
`@app.api_route(...)` decorators in the entrypoints: `APIRouter`/`include_router` routes are not followed (none exist today), so add that
support before introducing a router. Configuration and the allowlist live in
`[tool.reachability-check]` in `pyproject.toml`. Every allow entry needs a `reason`, and an entry
that stops matching a finding fails the check as stale, so remove it when the underlying item is
fixed. Prefer deleting dead code or adding the missing caller over allowlisting.

### Changes that don't impact the UI layer

Playwright is slow (~2–3 min). Only in cases where you are absolutely sure a change does not impact
the UI layer or interface UI layer interacts with or anything that will manifest only in rendering
lever type of tests, it may be skipped. Skip it on a given push using **either** method:

```bash
# 1. Keyword in the last commit subject
git commit -m "fix: tweak layout lefthook-skip-ui"
git push

# 2. One-off env var (no commit amend needed)
LEFTHOOK_SKIP_UI=1 git push
```

All other pre-push checks still run when Playwright is skipped.

### Bypass hooks entirely

You MUST pass hooks all of the time!

## Code Conventions

- TypeScript strict mode; ESLint zero-warnings policy
- Python: Ruff linting + formatting, 100-char line length, `ty` for type checking, `vulture` for dead-code detection
- Every tool suppression or ignore (including config entries and inline directives) must have a nearby, easy-to-understand comment explaining why the rule does not apply; do not merely restate the rule
- Zod schemas in `lib/schemas.ts` for all API validation boundaries
- All Python async handlers use `async def`
- Bearer token auth: clients pass `Authorization: Bearer <jwt>`; server validates via `require_user_context()`
