# Durable Conversation Compaction Design

This document explains how the fitness-coach agent persists, replays, and
compacts conversation context across HTTP requests without rewriting the
athlete-visible chat transcript.

## Motivation

Previous to this, we would send the OpenAI Agents SDK the full item history on every turn.
Without compaction, history grows without bound; once the context window of the underlying
model is approached the request will either fail or degrade. We also see latency increase,
as well as token usage as the conversation history goes. Given the way this app is modeled
as a single chat thread (maybe in the future this changes, but there will still be a single
primary chat thread in most incantations I can think of), user experience decreases due to
latency the longer they use the app. Compaction shrinks model history automatically while
the user's visible message thread (`chat_messages`) remains intact.

---

## Two separate stores

| Store                      | Table               | Written by         | Compactable                   |
| -------------------------- | ------------------- | ------------------ | ----------------------------- |
| Athlete-visible transcript | `chat_messages`     | Repo on every turn | **No** — append-only          |
| Private agent replay state | `chat_model_states` | Repo on every turn | **Yes** — replaced atomically |

Compaction only ever rewrites `chat_model_states.items`. The `chat_messages`
table is never touched by a compaction operation.

---

## Database schema — `chat_model_states`

Key columns (see `supabase/migrations/20260625172251_chat_model_state.sql`):

| Column                | Purpose                                                            |
| --------------------- | ------------------------------------------------------------------ |
| `thread_id`           | FK → `chat_threads.id`; also used as the Agents SDK session ID     |
| `user_id`             | Unique index; the primary lookup key for in-progress requests      |
| `items`               | `jsonb` — the Agents SDK `AgentInputItem[]` replay log             |
| `coaching_memory`     | `jsonb` — structured long-term memory; never touched by compaction |
| `compaction_metadata` | `jsonb` — audit trail written on each compaction                   |
| `version`             | `bigint` — monotonically-increasing CAS counter                    |
| `lease_id`            | Identifies the active turn; `null` when idle                       |
| `lease_expires_at`    | Hard expiry on the lease; allows recovery from crashed workers     |

---

## Optimistic concurrency — CAS + lease

Every write to `chat_model_states` must match the current `version` **and** the
active `lease_id`. The repo implements this as a conditional `UPDATE`:

```python
# backend/repos/supabase_repo.py ~L585-600
.eq("version", expected_version)
.eq("lease_id", lease_id)
.gt("lease_expires_at", datetime.now(UTC).isoformat())
```

If the row was updated by another request between load and write the condition
fails (zero rows updated) and the repo raises `ValueError`. The FastAPI handler
(`api/index.py`) maps that `ValueError` to **HTTP 409 Conflict**.

The TypeScript `SupabaseAgentSession.mutate()` retries on 409 up to
`maxCasRetries` times (default 3), force-reloading state before each attempt.
This makes writes idempotent under concurrent racing turns.

### Turn lease lifecycle

```text
POST /api/chat/model-state/lease   →  acquire lease (TTL 300 s)
        ↓ turn runs
PUT /api/chat/model-state          →  write items/memory (lease checked atomically)
        ↓
DELETE /api/chat/model-state/lease →  release lease (always in finally block)
```

Leases expire automatically; a crashed worker holding a stale lease will be
preempted once `lease_expires_at` passes and another turn acquires a new lease.

---

## TypeScript layer

This subsystem is split across three files with a one-directional dependency
graph: `responses-item-shapes.ts` has no dependents within this trio and is
imported by both of the other two — there is no reverse edge, so there's no
circular-import risk between the CRUD session and its compaction wrapper.

### `responses-item-shapes.ts` (`lib/agent/responses-item-shapes.ts`)

Pure leaf module — only depends on `@openai/agents` types. Converts between
Agents SDK item shapes and raw OpenAI Responses API shapes:

- `unsupportedFileContentToText`, `prepareFunctionItemForModelInput` — run on
  **every model turn** (not just compaction) via
  `prepareHistoryItemForModelInput()`. The latter restores raw compacted
  `function_call_output` items to SDK `function_call_result` items, including
  their call IDs and structured text/image/file output, so retained tool-call
  pairs remain replayable. This is why the file isn't named compaction-specific.
- `toResponsesCompactInputItem`, `sanitizeResponsesCompactInputItem` — used
  only by `DurableCompactionSession` to build the `responses.compact` request.

### `SupabaseAgentSession` (`lib/agent/supabase-agent-session.ts`)

Implements `SessionHistoryRewriteAwareSession` (the Agents SDK interface):

- `getItems()` — returns the stored `items` array (optionally tail-sliced).
- `addItems()` / `popItem()` — mutate items via CAS.
- `replaceAll(items, metadata)` — atomically replace the full items array and
  merge metadata into `compaction_metadata`. Preserves `coaching_memory`.
- `applyHistoryMutations()` — rewrites specific `function_call` items in-place
  (used by the SDK for tool-result redaction).
- `prepareHistoryItemForModelInput()` — strips `input_image` parts and
  delegates unsupported-file/function-item shape fixing to
  `responses-item-shapes.ts` before passing history to the model (images are
  stored in R2, not replayed).

This file is CRUD-only; it has no knowledge of `OpenAI.responses.compact`.

### `DurableCompactionSession` (`lib/agent/durable-compaction-session.ts`)

Wraps a `SupabaseAgentSession`-shaped session (typed structurally, not as the
concrete class, precisely to keep this a one-directional dependency) and
implements `OpenAIResponsesCompactionAwareSession`. Also home to
`estimateStoredContext`/`StoredContextEstimate`, since token/byte estimation
only matters for compaction's trigger conditions. The key method:

```text
runCompaction(args?)              → OpenAIResponsesCompactionResult | null   (SDK post-turn, explicit callers)
runPreTurnCompaction(projected)   → OpenAIResponsesCompactionResult | null   (orchestrator, before each turn)
```

Trigger conditions (any one is sufficient):

- `args.force === true` (explicit forced compaction; bypasses every check below)
- `estimatedTokens >= autoCompactTokens` (default 60 000), measured on stored
  history after a turn and on the projected request before one
- `nonUserItemCount >= autoCompactNonUserItems` (default 40)

### Progress guard: compact only when it can shrink history

`responses.compact` returns "a list of all user messages, followed by a single
compaction item" (`CompactedResponse.output` in the `openai` SDK). It folds
only assistant, tool call/result, and reasoning items. Every athlete message
survives verbatim, so on a long-lived thread retained user messages alone can
exceed the token threshold. Before this guard, a window that was already "user
messages + one compaction item" kept tripping the threshold. Each turn then sent
the whole window to compaction twice: a pre-turn no-op (in production 68 of 68
forced compactions returned the same item count, averaging 8.9 s before the
first token) and a post-turn pass that folded only the newest turn.

`estimateFoldableContext` counts stored items that are neither user messages
nor compaction items. A triggered compaction is skipped, and logged as
`coach compaction skipped`, when:

- `nothing_to_fold`: there are no foldable items. This applies to every
  non-forced trigger.
- `below_min_gain`: the trigger was the token threshold alone, and foldable
  items are below a quarter of it (15 000 estimated tokens by default). Each
  compaction re-sends the whole window, so folding a few thousand tokens every
  turn costs more TPM and latency than carrying them for a few turns. The
  non-user-item trigger is exempt; it still bounds how many items accumulate.

Skip logs carry `check: pre_turn | sdk` and byte/item attributes. Keys
containing `tokens` are not queryable in Sentry Logs, so the skip log avoids them.
The minimum gain also applies before a turn. A failed turn that ran tools keeps
its items, so foldable history keeps growing toward the gain and item triggers.
A rolled-back turn leaves history unchanged, and compacting it would re-send the
whole window to save less than the minimum per request.

This mirrors pi's `prepareCompaction`, which declines to compact when there is
nothing to summarize.

Neither a skipped nor a successful compaction guarantees that the lead request
fits, because retained user messages never shrink. If the lead request is
rejected for exceeding the context window before anything streamed or any tool
ran, the ladder rolls durable state back to the turn's baseline and retries the
same tier once without stored history. This is the same stateless mode that
durable-session setup degrades to (`retryStatelessly` in
`lib/agent/lead-model-ladder.ts`, modelled on pi's one-shot
`_overflowRecoveryAttempted`). A second overflow is not retried. It does not lower the retained-user-message floor itself.
That needs compaction that can summarize user turns (head+tail, #563).

The token threshold is intentionally well below the model context window. A
single coach turn can replay durable history through the delegation planner,
the lead coach, and a post-tool follow-up in the same one-minute quota window.
Compacting around 60 000 estimated history tokens leaves headroom for those
additional requests under the current 200 000 TPM model quota; waiting until a
context-window threshold would allow one turn to consume the quota several
times over.

`estimateStoredContext` currently estimates from serialized UTF-8 bytes. Every
completed compaction compares the API's authoritative `usage.input_tokens` with
both the raw stored-item estimate (`stored_*`) used by the trigger and the
sanitized Responses request estimate (`prepared_*`). Each series logs
`*_estimate_minus_actual_tokens`, `*_estimate_error_percent`, and
`*_estimated_to_actual_ratio`, so request-shape sanitization can be separated
from token-estimation error. Positive signed error means the estimate was
conservative; negative means it under-counted. Collect at least seven days of
production samples before applying a correction factor or replacing the
estimator, then re-derive both the compaction and cold-seed budgets from the
calibrated token count rather than guessing from JSON shape.

This telemetry (`coach compaction complete`) is written through the turn's
injected logger (`DurableCompactionSession`'s `logger` option, set by the
orchestrator), falling back to `defaultLogger` from `lib/logger.ts` when none is
supplied, so it reaches both Sentry Logs and the console.

`responses.compact` output is the **canonical replacement window**. OpenAI may
retain prior messages or tool-call pairs alongside its opaque compaction item,
but does not guarantee that any particular input item survives. The app stores
the returned output wholesale with `replaceAll`; it never appends dropped input
items or reconstructs the pre-compaction transcript. Splicing old items back in
would undo compaction and could produce duplicate or otherwise invalid history.
New turn items are appended normally only after this replacement is complete.

Safety guard: if `responses.compact` returns an empty array the method **throws**
rather than replacing durable context with nothing. This prevents a model error
or API glitch from silently erasing the conversation.

Compaction defaults to `gpt-6-luna` unless
the session supplies an explicit model override. Its raw OpenAI client allows four
retries (and honors provider `Retry-After` guidance) so transient rate limits do not
unnecessarily abort the pre-turn compaction step. Compaction does not use the
user-facing coach model fallback ladder.

**`previous_response_id` is never sent to `responses.compact`.** This session's
`input` (built by `buildCompactionInput` from the Supabase-stored `items`) is
always the complete, authoritative history — this app doesn't rely on
OpenAI's server-side conversation retention. `responses.compact` treats
`previous_response_id` as "layer `input` on top of the server-remembered
conversation for that response id," so passing both sends the same
conversation twice; the server can then hand back a compacted history with
the _same_ provider-assigned `id` on items from each copy, which the Responses
API rejects on the next replay with `400 Duplicate item found with id ...`.
The SDK's post-turn auto-compaction (`runCompactionOnSession` in
`@openai/agents-core`) always supplies a `responseId`, so `toOpenAICompactOptions`
deliberately drops it (and the `previous_response_id`/`store` fields) rather
than forwarding them.

**Self-heal for already-poisoned rows.** `SupabaseAgentSession.getItems()`
runs `dedupeItemsById` (`responses-item-shapes.ts`) on every read, keeping the
first occurrence of any item `id` and dropping later duplicates. This mirrors
the existing `input_file`-to-text self-heal: rows corrupted by the bug above
before this fix landed recover automatically on next read rather than needing
a per-environment data migration.

---

## Provider storage and encrypted reasoning replay

All coach model stages use `buildModelSettings()` with `store: false` and
`include: ["reasoning.encrypted_content"]`. Supabase, not OpenAI's response
store, owns the replay log. Explicitly requesting ciphertext keeps reasoning
self-contained across unstored turns, including tool follow-ups.

Do not mix unstored/compacted reasoning into stored model calls. A synthetic
three-call reproduction (unstored → stored → stored) fails on the last call
with `409 item_conflict: An input item conflicts with an existing record.`
The same history succeeds again with `store: false`, without clearing the
session, stripping reasoning, or changing its item IDs. This is distinct from
duplicate IDs inside one request; `dedupeItemsById` cannot fix it.

This setting also lets existing affected sessions recover on replay without
rewriting `chat_model_states` or the athlete-visible transcript. It does not
change the separate `responses.compact` request contract described above.

## Compaction flow (one turn)

```text
1. Acquire lease  →  POST /api/chat/model-state/lease
2. Load state     →  GET  /api/chat/model-state
3. On a cold session, seed only the newest transcript suffix that fits the
   60 000-token compaction threshold, then project stored items + incoming messages
4. Run the pre-turn compaction check on every turn
      ├─ triggered when stored history has ≥ 40 non-user items, or the
      │  projection is ≥ 60 000 estimated tokens
      ├─ skip (and log why) when stored history has nothing to fold
      ├─ when the projection alone triggered, also skip until stored history
      │  has ≥ 15 000 foldable estimated tokens
      └─ if required compaction fails, degrade to stateless (turn still answers),
         except a 409 conflict or aborted signal still ends the turn
5. Agent runs     →  SDK appends items via addItems() during the turn
      └─ lead model honors provider retry delays up to 8 seconds, then falls back
         only if no stream event, response text, or tool call has started; a
         fallback first rolls durable state back to its pre-lead baseline with
         replaceAll (runLeadModelLadder in lib/agent/lead-model-ladder.ts)
      └─ longer provider delays skip the in-request retry; if every tier is exhausted,
         the athlete-visible error reports the longest provider wait seen across the ladder
6. After a successful turn, auto-compaction runs if the same thresholds and
   progress guard allow it
7. Release lease  →  DELETE /api/chat/model-state/lease  (always in finally)

The pre-turn check is required even though the SDK also compacts after a
successful turn. A turn that exceeds TPM can fail after appending tool-call
items but before the SDK reaches post-turn compaction. If the next request only
checks a high context-window threshold, the durable state becomes trapped in a
fail/retry loop. Pre-turn compaction lets that state recover; if the compaction
request itself is rate-limited, stateless degradation prevents a user-visible
failure and leaves the stored state intact for a later retry. As with every
durable setup step, a 409 conflict or aborted signal still ends the turn because
continuing without ownership would be unsafe.
```

Thresholds are declared by `DurableCompactionSession` and reused by the
orchestrator for its projected pre-turn check. Compaction runs at the token
threshold or the non-user-item threshold. Before a turn, the token threshold is
measured on the projection (stored history plus the incoming turn), while the
progress guard is measured on stored history, the only part compaction
rewrites. Size-triggered pre-turn compactions keep their historical `forced`
telemetry label.

### Setup is best-effort — only a 409 or an abort ends the turn

A durable session is an optimisation, not a prerequisite for answering the
athlete, so **every** step of steps 1–4 above shares one failure policy: log,
tag the Sentry event `degrading: "true"` with the failing `step`
(`seed` / `project` / `compact`), and run the turn statelessly
(`prepareDurableSession` in `lib/agent/orchestrator.ts`). The warning goes
through the turn's injected logger (`lib/logger.ts`), which by default writes it
to both Sentry Logs and the console (Vercel runtime logs), so a degraded turn
stays visible even when Sentry's transport is the thing failing. Exactly two failures
still end the turn, because in both cases continuing is unsafe rather than
merely degraded:

- **Any 409** — another turn owns this chat's session, and two turns writing the
  same durable state concurrently would corrupt it. This covers both lease
  acquisition and a `ModelStateError` with `status === 409` escaping a setup
  write (`addItems` while seeding, `replaceAll` during forced compaction), which
  means the CAS/lease check rejected the write after exhausting its retries.
- **An aborted signal** — the caller cancelled, or renewal lost the lease
  mid-turn (`onLeaseLost`), so this turn no longer owns what it is writing.

The same abort rule holds after setup. The delegation planner and every
specialist run receive the turn's effective signal (`effectiveSignal`, the
caller's signal combined with the lease abort), so an abort cancels their model
calls. It also propagates out of `planDelegation` and `consultSpecialists` instead
of degrading to a lead-only turn, which would replay durable history through the
lead on a turn that no longer owns its session.

Degrading costs this turn's items: they never reach `chat_model_states`, and in
the `session` context strategy the model sees only the latest user turn plus
athlete context. That is deliberate and **recoverable** — stored state is left
untouched, so the next turn seeds from the full transcript (a cold seed only
happens when stored items are empty) or retries compaction normally. Partial
seeding was considered and rejected: it would write a truncated history that is
never re-seeded, trading a one-turn degradation for permanent context loss.

For the same reason `DurableCompactionSession` builds its `OpenAI` client
lazily, on first compaction rather than in the constructor — `new OpenAI()`
throws without credentials, and most turns never reach a compaction threshold at
all. See issue #408.

---

## Fresh data-change context (#591)

Activity/recovery writes capture payload-free `coach_data_changes` events in the same database
transaction as the saved record. `get-athlete-summary` includes a bounded snapshot of pending events
for the authenticated athlete's current thread. The lead coach instructions are rebuilt with that
snapshot on every turn, outside `chat_model_states.items`, in session, full-history, and degraded
stateless modes. These application events are not athlete messages and never start model turns.
They coalesce committed records by source/type/date range, distinguish created from updated records,
and direct the coach to fetch current activities rather than trust stale attachment status. They do
not claim a whole batch succeeded or describe failed attempts. Recovery notices use the fresh
`recent_recovery` bundle; an omitted historical day is not evidence that a write failed.

Delivery is at-least-once until a successful reply is persisted. `persistAssistantMessage` includes
only the exact pre-turn `event_ids` in `metadata.data_change_event_ids` when `finish_reason` is
`stop`. Failed/aborted turns and failed transcript writes cannot acknowledge events. The SQL reader
excludes an event only when it finds that event ID on a successful assistant reply in the same
owning thread. Imports committed during streaming or outside the 256-event page remain pending.
Concurrent/retried successful receipts are harmless; no global timestamp/sequence watermark can
skip a late-committing transaction. Compaction never touches receipts in `chat_messages` or notices
in `coach_data_changes`. No acknowledgement is written into compactable items.

The schema currently permits one thread per athlete. If that thread is recreated, its old receipts
do not apply and the new thread sees pending historical events (with a bounded page and explicit
`has_more` flag). With no thread, events remain pending without creating one. A permanent fresh-read
instruction also survives after acknowledgement/compaction: never infer missing training solely
from old chat upload status. This is application-context delivery, not a visible timeline alert or
an exactly-once guarantee of what the model chooses to say. Activity-file deduplication and import
batch failure tracking remain separate concerns.

## Context tiers: what is always in the coach's context (#668)

Compaction may drop or fold any item in `chat_model_states.items`. Anything
the coach must know on **every** turn therefore cannot live only in `items`.
The lead coach's context has three tiers, ordered by how reliably each reaches
the model:

| Tier                     | Contents                                                                                                                               | Where it lives                                                                      | Survives compaction                      | Budget                                  |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- | ---------------------------------------- | --------------------------------------- |
| 1. Authoritative context | Profile, goals, thresholds, load, recovery, schedule, data-change notices                                                              | `get-athlete-summary`, rendered into the lead instructions every turn               | Yes: never stored in `items`             | Fixed by the summary shape              |
| 2. Coaching memory       | Facts the athlete told the coach that have no authoritative home: name and pronouns, routines and personal variants, dated constraints | `chat_model_states.coaching_memory`, rendered into the lead instructions every turn | Yes: never passed to `responses.compact` | ~2k tokens (8,000 chars), pinned ≤ ~500 |
| 3. Conversation history  | Recent turns verbatim, older turns as an opaque compaction item                                                                        | `chat_model_states.items`                                                           | Lossy by design                          | 60k-token compaction trigger            |

Tiers 1 and 2 are rebuilt into the lead instructions on every turn, outside
`items`, the same way the #591 data-change snapshot is delivered. That is what
makes them survive compaction by construction: no compaction strategy, present
(`responses.compact`) or planned (head + tail, #563), can remove them. Tier 3
is a recall aid for conversational continuity, never the only home of a fact
the coach must keep using.

### Why #668 failed

Before this change the lead coach never saw coaching-memory records. It
received only the statement of the oldest _due_ follow-up; full records went
to the delegation planner, and on to a specialist only if the planner picked
one and cited the record id. In `physiology-modifiers/pronoun-persistence-across-compaction`
the athlete's name and pronouns were a `preference` record with no follow-up
date, the profile display name was the placeholder "Athlete", and the turn did
not delegate. The lead therefore had no path to "Maya, she/her" and wrote
"[Name]" and "[they]". Saved routines (#672) reached the lead only by the same
planner-and-specialist chance.

### The memory block (tier 2)

`lib/agent/memory-context.ts` selects the records and `buildLeadCoachPrompt`
renders them as one untrusted data block (`<coaching_memory_data>`, escaped
with `promptSafeJson`) with three lists:

- **`pinned`**: records with `pinned: true`, admitted first, up to 2,000
  characters. The coach sets `pinned` for the athlete's name, form of address
  and pronouns, and for a standing fact the athlete asks it to always keep in
  mind. Pinning only changes priority under the budget: unpinned records are
  still rendered while the block has room, so records written before the flag
  existed (such as an identity `preference`) are not lost.
- **`active`**: every other in-force record, the due follow-up first, then
  newest first (records are appended on write, so array order is recency).
- **`expired`**: active records whose `effectiveUntil` date is before the
  athlete's local "today" (see below).

Each entry carries `id`, `category`, `statement`, and any of `effectiveFrom`,
`effectiveUntil`, `plannedDate` and `followUpAt`. Showing the ids is what lets
the coach supersede or resolve a record rather than guess an id (#563's
production failure). Statements are never truncated: a truncated routine or
identity fact is worse than an omitted one. When the budget is exhausted,
whole records are omitted, oldest first, and the block says how many, so the
coach says it can't see a saved item instead of reconstructing it. The budget
is a guard: production threads hold few records today. If the oldest due
follow-up does not fit, the prompt distinguishes it from no follow-up being
due and tells the coach not to guess or ask about it that turn.

The rules that accompany the block tell the coach to use recorded name and
pronouns for every mention of the athlete (overriding the profile display
name), never to infer pronouns from sex or hormone status, never to emit
bracketed placeholders for a fact in memory, and to reproduce a saved routine
in its saved order and content.

### Freshness and temporal staleness (#610 decision 19)

The block is rebuilt from the stored records on every turn, so it is as fresh
as the last write. "Today" comes from the same browser-timezone date the
prompt's `Current date` line uses (`lib/agent/athlete-time.ts`).

`effectiveUntil` is inclusive and compared on its `YYYY-MM-DD` prefix: a trip
"through Saturday" is still in force on Saturday. A value without an ISO date
prefix is never classified as expired. Expiry is classification, not deletion:
nothing is resolved server-side. The coach is told that an expired record must
not shape today's advice, and that in the same reply it either resolves the
record by id or asks one brief confirmation. A record without `effectiveUntil`,
such as an ongoing injury, stays in force until the athlete says otherwise.
Expiry only works if a dated constraint is stored with its end date, so the
coach is also told to save travel, illness and short breaks as a `constraint`
with `effectiveFrom` and `effectiveUntil` (a first slice of #563's proactive
writes); dated availability still goes through `update_schedule`.
The planner and specialists receive raw records, so the orchestrator adds
`expired: true` to the same records before briefing them
(`annotateMemoryExpiry`).

### What this does not do yet

- **Stateless turns have no memory.** Memory is read from the durable session.
  When durable setup degrades (or `COACH_CONTEXT_STRATEGY=full_history`), the
  lead sees no memory block. Moving memory into `get-athlete-summary`, which
  every turn fetches, would close this.
- **No read tool or recall layer.** Records past the budget are invisible
  until #563's index, recall and `load_memory` layers exist.
- **Source ids are still model-supplied.** `sourceMessageIds` should be
  attached server-side from the turn's user message id (#563 step 1).
- **Name and pronouns have no profile field.** They live in memory because
  `athlete_profiles` has no pronouns column; a profile field would move them to
  tier 1.

## Coaching memory storage

`coaching_memory` lives in `chat_model_states` but is intentionally **separate**
from `items`. It is never passed to `responses.compact`, so compaction cannot
summarize or lose it. It holds athlete-told facts that have no authoritative
home (preferences, constraints, commitments, follow-ups, insights, outcomes),
never copies of profile, goal, threshold, load or recovery data.

Operations on `coaching_memory` go through
`SupabaseAgentSession.updateCoachingMemory()` which merges updates via
`applyMemoryOperation()` in the same CAS write.

`update_coaching_memory` exports a strict provider schema from the same Zod
validator it runs before writing. This preserves constraints the Agents SDK’s
Zod conversion omits (for example, at least one source message ID). Unused
fields can be null or omitted and are not persisted as null. Validation
failures report field paths and codes to Sentry without arguments; the SDK’s
tool-data redaction remains enabled.

---

## Tests

| File                                           | What it covers                                                                                                                                                                                                                                                         |
| ---------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tests/web/supabase-agent-session.test.ts`     | Unit: CAS retries, exact `replaceAll`, coaching-memory isolation, and deterministic replay conversion for optionally retained raw tool pairs                                                                                                                           |
| `tests/web/durable-compaction-session.test.ts` | Unit: canonical output replacement, trigger thresholds, the progress guard, provider-metadata stripping, compact API shape conversion, and context estimates                                                                                                           |
| `tests/web/orchestrator.test.ts`               | Turn-level: durable setup degrades to stateless on unreadable model state, unfetchable transcript, and failed required pre-turn compaction; skips no-op pre-turn compaction; wrapped post-tool 429s produce a deterministic acknowledgement; still aborts on 409/abort |
| `tests/integration/oai-agents.test.ts`         | Live OpenAI: compaction API compatibility and continuation from the canonical compacted window; never assumes retention of a particular input item                                                                                                                     |
| `tests/web/real-durable-session.test.ts`       | Optional live continuity probe with delegation and prior-detail recall                                                                                                                                                                                                 |
| `tests/web/coaching-memory.test.ts`            | Memory operation types and merge logic                                                                                                                                                                                                                                 |
| `tests/web/memory-context.test.ts`             | Context tiers: pinned-first admission, budget and omission count, inclusive expiry, expiry flags for the planner                                                                                                                                                       |
| `tests/web/agent-system-prompt.test.ts`        | The lead prompt renders identity, expired and due-follow-up records as escaped untrusted data                                                                                                                                                                          |
| `tests/python/test_supabase_repo.py`           | Repo CAS, stale-version rejection, lease acquisition/release, transcript isolation                                                                                                                                                                                     |
| `tests/python/test_chat_service.py`            | Service layer: model state CRUD, lease service methods                                                                                                                                                                                                                 |

The `@pytest.mark.db` tests (live DB) are excluded from the default `pytest`
run (`addopts = "-m 'not db'"` in `pyproject.toml`). Run them explicitly with
`bun run test:db` against a local or preview Supabase project.
