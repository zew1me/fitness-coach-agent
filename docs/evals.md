# Coach evals (golden scenarios)

`bun run eval` replays scripted athlete conversations against the real coach and grades
each reply (issue #611). Every scenario seeds a throwaway athlete into **local** Supabase,
fixes "today", runs the orchestrator with the production model ladder, and grades the
result with hard checks plus an optional LLM-judge rubric. Each run writes a
machine-readable `results.json` and a human `summary.md`.

Evals are not a PR gate. They call real models, so they run on demand and nightly
(`.github/workflows/evals.yml`).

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

Matchers (`tool`, `args`, `where`, `rows`) accept literals (strings compare
case-insensitively) or operators: `$regex`/`$flags`, `$exists`, `$contains`, and numeric
`$gte`/`$lte`. `count` is an exact number or `{ min, max }`.

### Fixtures

A fixture lists rows per table (`athlete_profiles`, `sport_thresholds`,
`schedule_availability`, `schedule_overrides`, `goals`, `training_plans`,
`plan_workouts`, `activities`, `recovery_logs`, `daily_load_snapshots`), plus
`chat_history`, `coaching_memory` and `model_state_items`. `extends` builds on another
fixture. Never set `user_id`; the harness supplies it.

- **Dates:** `@today`, `@day-3`, `@day+2`, `@day-1T06:15` resolve against the clock in the
  scenario's time zone.
- **References:** give a row `key: name` and refer to its generated id elsewhere with
  `"@ref:name"`.
- **Provenance:** committed fixtures are `synthetic`, or a small `pseudonymized` /
  `verbatim-consented` sample. Real athlete data belongs in the private store (#612) and
  a scenario that needs it declares `requires: [private_data]`.
- **Compacted history:** a real compaction item is opaque, encrypted model output and
  cannot be synthesized. `data-heavy-competitor-compacted` instead stores only the
  athlete's messages in `model_state_items`, matching what compaction keeps verbatim,
  and carries the earlier agreement in coaching memory.

## Grading and reports

**Status.** A scenario fails if it errors (including a turn that runs past five minutes),
the coach's stream reports an error, any check fails, or any rubric item is graded
`fail`; `partial` does not fail it. A `known_gap` scenario still runs and is reported in
its own section, but it is left out of the pass rate and axis scores; the summary calls
it out when a known gap starts passing.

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

## Nightly runs

`.github/workflows/evals.yml` runs every scenario at 09:17 UTC and on demand (Actions →
Coach evals → Run workflow, with an optional scenario filter and judge toggle). It starts
a minimal local Supabase inside the runner, restores earlier results from the Actions
cache so the summary diffs against the previous run, writes `summary.md` to the job
summary, and uploads the run directory as an artifact. It needs the repository secrets
`OPENAI_API_KEY` and `TAVILY_API_KEY`.

## Layout

| Path                   | What                                                                |
| ---------------------- | ------------------------------------------------------------------- |
| `evals/cli.ts`         | Entry point (`bun run eval`)                                        |
| `evals/harness/`       | Schema, fixtures, clock, auth, backend, turn, checks, judge, report |
| `evals/scenarios/`     | Scenario YAML, one directory per golden set                         |
| `evals/fixtures/`      | Synthetic athlete fixtures                                          |
| `tools/eval-backend/`  | Runs the FastAPI app under a shifted clock, loopback Supabase only  |
| `tests/web/evals-*.ts` | Harness unit tests                                                  |
