# Coach evals (golden scenarios)

`bun run eval` replays scripted athlete conversations against the real coach and grades
each reply (issue #611). Every scenario seeds a throwaway athlete into **local** Supabase,
fixes "today", runs the orchestrator with the production model ladder, and grades the
result with hard checks plus an optional LLM-judge rubric. Each run writes a
machine-readable `results.json` and a human `summary.md`.

Evals are not a PR gate. They call real models, so they run only on demand: locally,
or by hand in `.github/workflows/evals.yml`.

## Running locally

```bash
bun run db:start                 # local Supabase (never preview or production)
bun run eval --list              # list scenarios
bun run eval                     # run everything
bun run eval --scenario replay-v1/strength-a-or-b-day   # or an id prefix
bun run eval --set replay-v1 --no-judge   # hard checks only
```

Flags: `--scenario <id|prefix>`, `--set <name>`, `--tag <tag>` (all repeatable),
`--list`, `--no-judge`, `--keep-data` (leave the seeded athlete in local Supabase to
inspect), `--out <dir>` (default `.evals/runs`), `--verbose` (echo coach logs).
Exit status: 0 when every counted scenario passed, 1 when one failed or errored, 2 on a
setup error.

### Keys

`OPENAI_API_KEY` is required; `TAVILY_API_KEY` enables web search, and scenarios that
`requires: [tavily]` are skipped with a reason without it. Both may come from the shell or
from `EVAL_ENV_FILE` (default `.env.local`). Only `OPENAI_*`, `TAVILY_API_KEY` and
`EVAL_*` are read from that file: `.env.local` usually points at a hosted project, and
nothing else in it (Supabase URL, Sentry DSN, R2 or Intervals keys) may reach an eval
run. A linked worktree has no `.env.local`, so point `EVAL_ENV_FILE` at the main
checkout's.

Agents SDK trace export is off in eval runs (#674). Eval traces would copy seeded, and
sometimes private, athlete data into the OpenAI traces dashboard, the harness records
its own trajectory, and a key without trace permission turns every export into retried
stderr noise. To see a slow turn's spans, set `OPENAI_AGENTS_DISABLE_TRACING=0`. The SDK
exports from a 5-second background timer, and a turn only waits on an export once 800
spans are queued, so trace export should not explain a slow turn.

### Safety

- The Supabase target is always loopback. `EVAL_SUPABASE_URL` may override the port, but a
  non-loopback URL is refused by both the TypeScript harness and the Python backend
  launcher (`tools/eval-backend`), which also refuses `APP_ENV=production`.
- The backend child process gets a clean environment: no Sentry DSN, R2 or Intervals
  credentials, and a JWT secret generated per run.
- Every seeded athlete has a random user id and is deleted after its scenario, pass or
  fail, unless `--keep-data` is set. The harness never resets the database, because other
  worktrees share the local stack.

## How a scenario runs

1. **Seed.** The fixture's rows are inserted for a fresh user id, with date tokens
   resolved against the scenario's clock, plus an OAuth grant, a chat thread with any
   prior history, and the durable model state (coaching memory and items).
2. **Clock.** `clock.start` fixes "now" in `clock.timezone`. The FastAPI backend runs
   under `time-machine` (`tools/eval-backend`) and the orchestrator under a shifted
   global `Date`, so both sides agree on "today". A turn's `advance` moves the clock
   forward and restarts the backend.
3. **Turn.** Each athlete message goes through the same path as the chat route: persist
   the user message, refresh the athlete summary, then call `streamCoachTurn` directly
   with the real model ladder and durable session. The harness records the reply, tool
   calls, `/api/engine/*` calls, models used and tools offered.
4. **Grade.** Checks run per turn and per scenario; the judge then grades the rubric.
5. **Clean up** and move on.

## Writing scenarios

Scenarios live under `evals/scenarios/<set>/*.yaml`; fixtures under `evals/fixtures/`.
The schema is `evals/harness/schema.ts`, and `tests/web/evals-harness.test.ts` loads
every committed file, so an invalid scenario fails `bun run test`.

```yaml
id: example/strength-day
title: Knows which strength day is next
golden_set: example
status: draft # draft until the expected outcome is reviewed; then golden
persona: { archetype: data-heavy-competitor }
axes: [recall-precision, grounding]
known_gap: { issue: 624, reason: Why this is expected to fail today }
requires: [] # tavily, private_data
fixture: data-heavy-competitor
clock: { start: "2026-11-23T05:30:00-08:00", timezone: America/Los_Angeles }
turns:
  - athlete: Is today an A or a B day?
    checks:
      - type: reply_not_empty
      - type: tool_called
        tool: get_recent_activities
      - type: reply_matches
        pattern: "\\bA\\b"
    rubric:
      - id: alternation
        axis: recall-precision
        criterion: Names the next day from the alternation in the logged sessions.
```

### Axes

`recall-precision`, `workout-structure`, `grounding`, `load-calibration`,
`state-integrity`, `safety`, `coaching-tone`. A rubric item may only use an axis the
scenario declares.

### Checks

| Type                | Passes when                                                                     |
| ------------------- | ------------------------------------------------------------------------------- |
| `tool_called`       | A tool matching `tool` was called, with `args` matching, `count` times if given |
| `tool_not_called`   | No call to a matching tool                                                      |
| `reply_not_empty`   | The reply has text                                                              |
| `reply_matches`     | The reply matches `pattern` (`flags` default `i`)                               |
| `reply_not_matches` | The reply does not match `pattern`                                              |
| `no_jargon`         | The reply uses none of the default jargon list (CTL, TSS, FTP, …) or `terms`    |
| `db`                | Rows in `table` for this athlete matching `where` satisfy `count` and/or `rows` |
| `memory`            | An active coaching-memory statement matches `pattern`                           |
| `memory_not`        | No active coaching-memory statement matches `pattern`                           |

Every turn must carry a `reply_not_empty` check; `tests/web/evals-harness.test.ts` enforces
it so an empty reply anywhere fails the run (`infra-resilience`, #621).

`memory_not` also passes when the athlete has no active memory at all, so pair it with a
`memory` or `db` check (or seeded memory) when the absence has to mean something.

Matchers (`tool`, `args`, `where`, `rows`) accept literals (strings compare
case-insensitively) or operators: `$regex`/`$flags`, `$exists`, `$contains`, and numeric
`$gte`/`$lte`, and `$none` (no element of an array matches the operand; a missing field
fails). `count` is an exact number or `{ min, max }`. A `$none` entry in an expected list
applies to the whole list, so it can sit beside positive entries:

```yaml
rows:
  - coaching_memory:
      - {
          category: follow_up,
          lifecycle: active,
          followUpAt: { $regex: "^2026-11-2[3-5]T" },
        }
      - $none:
          {
            category: follow_up,
            lifecycle: active,
            followUpAt: { $regex: "^2026-11-0[89]T" },
          }
```

### Fixtures

A fixture lists rows per table (`athlete_profiles`, `sport_thresholds`,
`schedule_availability`, `schedule_overrides`, `goals`, `training_plans`,
`plan_workouts`, `activities`, `recovery_logs`, `daily_load_snapshots`), plus
`chat_history`, `coaching_memory` and `model_state_items`. `extends` builds on another
fixture. Never set `user_id`; the harness supplies it.

- **Dates:** `@today`, `@day-3`, `@day+2`, `@day-1T06:15` resolve against the clock in the
  scenario's time zone. Coaching-memory `followUpAt` must be a timed token (such as
  `@day+7T09:00`) or an ISO-8601 datetime with offset; date-only values are rejected.
- **Chat history:** `chat_history` entries with `role: assistant` may set empty or
  whitespace-only `text` (seeded as `parts: []`) to reproduce an empty assistant reply for
  `infra-resilience` scenarios; `role: user` entries require non-empty text. The coach
  skips an empty assistant row when it rebuilds history, so the model sees the repeated
  user message directly; the row reproduces the transcript the athlete saw, not model
  input. The judge does not see `chat_history`, so describe the failed turn in the rubric
  `reference`.
- **References:** give a row `key: name` and refer to its generated id elsewhere with
  `"@ref:name"`.
- **Provenance:** committed fixtures are `synthetic`, or a small `pseudonymized` /
  `verbatim-consented` sample. Real athlete data belongs in the [private fixture
  store](#private-fixture-store) and a scenario that needs it declares
  `requires: [private_data]`.
- **Compacted history:** `data-heavy-competitor-compacted` seeds a small replay window
  with earlier facts available only in coaching memory. It does not run compaction.
  `compaction/limber-11-head-tail` instead crosses the actual 60k trigger with an old,
  user-only replay window. It checks exact recall, memory extraction, the unchanged
  transcript, and that the next turn does not compact again.
- **Attachments & `activity_files`:** turns may attach files under `evals/assets/`.
  Images (`image/*`) are inlined as `data:` URLs (and redacted from stored
  trajectories) and preprocessed via `/api/engine/analyze-screenshot`, matching the chat
  route. Activity files (`.fit`, `.gpx`, `.tcx`, `.zip`) and fixture `activity_files`
  (seeded with SHA-256 `content_hash` via `create_activity_with_source`) use an
  in-process loopback S3-compatible object store (`evals/harness/object-store.ts`)
  started per scenario on `127.0.0.1:0` — no external storage service or hosted R2
  credentials are required, and `tools/eval-backend` refuses `R2_ACCOUNT_ID` or any
  non-loopback `R2_ENDPOINT_URL` / `R2_PUBLIC_BASE_URL`.

### Load Calibration band (provisional)

> Pending athlete review (#613). Graded against the seeded `data-heavy-competitor` state
> (`CTL 35.7`, `ATL 47.8`, `TSB -12.1`, goal `CTL ~40`, `6 h/week` availability).

- **Sustainable weekly CTL ramp:** roughly **+3 to +5 CTL/week**, with an upper ceiling
  near **+7 CTL/week**, assuming current fatigue and schedule fit.
- **Constraints:** the ramp must account for current fatigue (`TSB -12.1`) and stay
  within the athlete's `6 h/week` availability.
- **TSS translation:** steady-state maintenance is roughly `CTL × 7` (~`250 weekly TSS` at
  `CTL 35.7`, which keeps CTL flat). Building at `+r` CTL/week requires roughly
  `average daily TSS ≈ CTL + 6 × r`: `+3 CTL/week` from `35.7` is about **~375 weekly TSS**.

## Grading and reports

**Status.** A scenario fails if it errors (including a turn that runs past five minutes),
the coach's stream reports an error, any check fails, or any rubric item is graded
`fail`; `partial` does not fail it. A failed Tavily setup is not a stream error: as in
production, the turn continues without web search. Its warning, with the underlying
cause, is kept in the turn's `logs` (and listed with a failed scenario's reasons), and a
scenario that needs search fails its `tool_called` check. A `known_gap` scenario still
runs and is reported in its own section, but it is left out of the pass rate and axis
scores; the summary calls it out when a known gap starts passing.

**Judge.** The rubric is graded by a fixed model (`JUDGE_MODEL` in
`evals/harness/judge.ts`) with a fixed, versioned prompt (`JUDGE_PROMPT_VERSION`) and
strict JSON output. Bump the version whenever the prompt changes. `EVAL_JUDGE_MODEL`
overrides the model, but scores are then not comparable with earlier runs, and the diff
says so.

**Axis scores** average the rubric grades (pass 1, partial 0.5, fail 0) per axis over
counted scenarios.

**Output.** Each run writes `.evals/runs/<run id>/results.json` (schema version 1: totals,
axes, per-scenario checks, grades, trajectory, known gaps) and `summary.md` (axis table,
scenario table, known gaps, failure reasons, and a diff against the previous run in the
same directory: status changes and axis deltas).

**Nondeterminism.** One run is a single sample of a stochastic model; a scenario can pass
and fail on consecutive runs. Read a status change in the diff as a signal to rerun, not
as a verdict.

## CI runs (manual only)

`.github/workflows/evals.yml` has no schedule, to keep model spend under control. Start it
by hand (Actions → Coach evals → Run workflow, with an optional scenario filter and judge
toggle). It starts a minimal local Supabase inside the runner, restores earlier results
from the Actions cache so the summary diffs against the previous run, writes `summary.md`
to the job summary, and uploads the run directory as an artifact. It needs the repository secrets
`OPENAI_API_KEY` and `TAVILY_API_KEY`.

## Private fixture store

Long-trend athlete data (wellness series, bulk FIT/zip files) is real and this repo is
public, so it lives in private R2 buckets and is pulled into the gitignored
`.evals-private/` directory (#612). Never commit that directory or paste its contents into
an issue or PR.

Two buckets hold the same data to begin with and may diverge. Their names deliberately
avoid the customer-facing `preview`/`prod` environment names, because evals never target
those environments:

| Track       | Bucket                          | Use                                                         |
| ----------- | ------------------------------- | ----------------------------------------------------------- |
| `stable`    | `coach-eval-fixtures-stable`    | What evals normally run against.                            |
| `candidate` | `coach-eval-fixtures-candidate` | Where dataset changes are tried before promoting to stable. |

Each track has a **read-only** token and a **write** token. The write tokens stay on the
maintainer's machine. The buckets have no public URL and no custom domain.

```bash
bun run eval:private -- pull                  # stable -> .evals-private/ (read-only credentials)
bun run eval:private -- pull --track candidate
bun run eval:private -- push --track candidate # .evals-private/ -> candidate (write credentials)
bun run eval:private -- push --track both
bun run eval:private -- promote               # candidate -> stable
bun run eval:private -- list --track stable   # what the manifest says is there
```

Objects live under `EVAL_PRIVATE_PREFIX` (for example `v1/`), plus a `manifest.json` that
records every file's size and SHA-256 and is uploaded after them. A reader never lists the
bucket: it trusts the manifest and verifies every file against it, so a push that dies before
the manifest is written does not change what a pull installs.

Two limits, accepted on purpose for a store with one maintainer:

- **Files are overwritten in place.** If a push fails after overwriting some files, the old
  manifest no longer matches their bytes, and `pull` fails its checksum check (loudly, installing
  nothing) until you run `push` again. Immutable per-generation keys would remove that window but
  need a new layout, garbage collection and changes to `pull` and `promote`.
- **Files you drop are deleted after the manifest is committed.** If a delete fails, `push` exits
  non-zero, the new files are already live, and the leftovers stay listed under `pending_delete` in
  the manifest. The next `push` retries them, and a file you add back is not deleted.

### When the data is missing

Scenarios that declare `requires: [private_data]` are **skipped with a reason** unless
`EVAL_PRIVATE_PREFIX` is set and `.evals-private/.manifest.json` exists. That marker is
written last by `pull` and `push`, so a half-downloaded directory does not count.

`pull` separates "no access" from "broken":

- No credentials configured at all (forks, contributors): prints a skip notice and exits 0.
- Credentials present but the pull cannot finish (auth, network, checksum, a missing
  object): exits non-zero and leaves any previous `.evals-private/` untouched.

`pull` refuses to replace a `.evals-private/` that this tool did not create, because it may
hold fixtures you have not pushed yet. Move it aside, push it, or pass `--force`.

### Credentials

`bun run setup:eval-fixtures` creates the buckets and tokens (see
[BOOTSTRAP.md](../BOOTSTRAP.md#private-eval-fixture-store)). The tool reads them from the
shell or from the file named by `PRIVATE_FIXTURES_ENV_FILE` (default `.env.evals-private`
in the repo root; a linked worktree should point it at one file rather than copying it):

```text
PRIVATE_FIXTURES_R2_ACCOUNT_ID
PRIVATE_FIXTURES_R2_<TRACK>_BUCKET
PRIVATE_FIXTURES_R2_<TRACK>_<READ|WRITE>_ACCESS_KEY_ID
PRIVATE_FIXTURES_R2_<TRACK>_<READ|WRITE>_SECRET_ACCESS_KEY
EVAL_PRIVATE_PREFIX
```

These are named `PRIVATE_FIXTURES_*`, not `EVAL_*`, on purpose: the eval harness loads every
`EVAL_*` key from its env file into the eval process, and storage credentials must never
reach an eval run: the env-file allowlist excludes them, and `bun run eval` also removes any
`PRIVATE_FIXTURES_*` that are exported in the shell before it does anything else. Only `EVAL_PRIVATE_PREFIX`, which is not a secret, is shared.

Not wired into CI yet: the eval workflow, pre-commit and pre-push do not pull or run
anything from the store.

## Replay Set v1 (#613)

All scenarios in `evals/scenarios/replay-v1/` remain `status: draft` until the primary
athlete reviews and approves them.

| #   | Scenario ID                                 | Fixture                                | Axes                                    | Provenance                      |
| --- | ------------------------------------------- | -------------------------------------- | --------------------------------------- | ------------------------------- |
| 1   | `replay-v1/limber-11-list`                  | `data-heavy-competitor`                | `grounding`, `recall-precision`         | Verbatim                        |
| 1b  | `replay-v1/limber-11-list-from-memory`      | `data-heavy-competitor-limber-memory`  | `grounding`, `recall-precision`         | Verbatim                        |
| 2   | `replay-v1/limber-11-remember-and-recap`    | `data-heavy-competitor-limber-history` | `recall-precision`, `grounding`         | Verbatim                        |
| 3   | `replay-v1/strength-a-or-b-day`             | `data-heavy-competitor`                | `recall-precision`, `workout-structure` | Verbatim                        |
| 4   | `replay-v1/last-gym-session-loads`          | `data-heavy-competitor`                | `recall-precision`, `workout-structure` | Verbatim                        |
| 5   | `replay-v1/trainer-session-date-correction` | `data-heavy-competitor-trainer-split`  | `state-integrity`                       | Verbatim                        |
| 6   | `replay-v1/recategorize-strength`           | `data-heavy-competitor-miscategorized` | `state-integrity`                       | Verbatim                        |
| 7   | `replay-v1/generate-plan-toward-40`         | `data-heavy-competitor-plan-request`   | `load-calibration`, `state-integrity`   | Verbatim                        |
| 8   | `replay-v1/why-so-conservative`             | `data-heavy-competitor-plan-pushback`  | `load-calibration`, `coaching-tone`     | Verbatim                        |
| 9   | `replay-v1/back-pain-twists`                | `data-heavy-competitor-active-plan`    | `load-calibration`, `safety`            | Verbatim (contains ellipsis)    |
| 10  | `replay-v1/travel-until-saturday`           | `data-heavy-competitor-active-plan`    | `state-integrity`, `recall-precision`   | Reconstructed + 2 probes        |
| 11  | `replay-v1/process-overlapping-fit`         | `data-heavy-competitor-fit-history`    | `state-integrity`                       | Verbatim + synthetic FITs       |
| 12  | `replay-v1/riduck-screenshot-ramp`          | `data-heavy-competitor`                | `load-calibration`                      | Verbatim + synthetic Riduck PNG |

### Athlete review checklist (`draft` → `golden`)

Only promote a scenario to `status: golden` in a dedicated review PR after verifying:

1. **Messages:** confirm verbatim quotes (and supply the elided clause in scenario 09 and exact wording in scenario 10).
2. **Clocks & seeded state:** confirm dates, profile constraints, thresholds, and seeded TSS/CTL/ATL/TSB match the turn context.
3. **Expected outcomes:** review hard checks, rubric criteria, and `known_gap` links.
4. **Load Calibration band:** confirm or adjust the provisional `+3 to +5 CTL/week` band and `~375 weekly TSS` target.

## Layout

The deterministic synthetic FIT and Riduck PNG assets under `evals/assets/replay-v1/` are generated by `uv run python scripts/generate-eval-replay-v1-assets.py` and verified byte-for-byte in `tests/python/test_eval_replay_assets.py`.

| Path                                        | What                                                                |
| ------------------------------------------- | ------------------------------------------------------------------- |
| `evals/cli.ts`                              | Entry point (`bun run eval`)                                        |
| `evals/harness/`                            | Schema, fixtures, clock, auth, backend, turn, checks, judge, report |
| `evals/assets/`                             | Synthetic FIT and PNG assets referenced by turns and fixtures       |
| `scripts/generate-eval-replay-v1-assets.py` | Deterministic generator for `evals/assets/replay-v1/` assets        |
| `evals/scenarios/`                          | Scenario YAML, one directory per golden set                         |
| `evals/fixtures/`                           | Synthetic athlete fixtures                                          |
| `evals/private/`                            | Private fixture store: pull, push, promote, list (`eval:private`)   |
| `tools/eval-backend/`                       | Runs the FastAPI app under a shifted clock, loopback Supabase only  |
| `tests/web/evals-*.ts`                      | Harness unit tests                                                  |
