# Durable Conversation Compaction Design

The coach keeps two independent histories. The athlete-visible transcript
(`chat_messages`) is append-only and never rewritten by compaction. Private
model replay (`chat_model_states.items`) is replaceable. The latter is not a
backup or the system of record for training facts.

## Why we own the summary (#563)

The former `responses.compact` window kept every athlete message verbatim.
One long-lived thread shrank from about 66.7k to 65.3k estimated tokens, stayed
over the 60k trigger, and still failed to recall a correction buried in the
history. Keeping all old athlete messages and repeatedly compacting the rest
cost latency and tokens without improving recall. The new window is
`[structured summary, ...recent verbatim items]`, typically about 22k tokens.
Fresh profile, plan, load, recovery, and other authoritative data are still
read separately on every turn.

## Window and cut rules

- Check private replay size at **60k estimated tokens** after the turn, and
  also before the next turn using **stored items plus incoming messages**.
  The previous non-user item count trigger is gone: a few tool-heavy but small
  turns are not a reason to summarize. The cold seed still uses the newest
  transcript suffix up to 45k estimated tokens and excludes the incoming
  message. The pre-turn check recovers when prior turns failed or ran out of
  time for maintenance.
- Walk backward for a roughly **20k-token** recent tail and choose a complete
  user-turn boundary. Never cut between a function call and its result, even
  if other calls or messages intervene. If the newest user span is oversized,
  an assistant boundary can keep the end and summarize the unfinished prefix
  separately. If no safe cut fits, retain the indivisible newest span even if
  it is over budget. An empty evictable span does not trigger a model call.
- Summarize only the newly evicted items, starting at the last kept boundary.
  The old head goes in as iterative context, not as fresh turns. Serialize
  with `[Athlete]`, `[Coach]`, `[Coach tool calls]`, and `[Tool result]`
  labels. Tool text is capped at 2,000 characters. Media, hidden reasoning, and
  provider metadata are not serialized as transcript text.
- Use a tool-free, unstored Responses call (`gpt-6-luna`, low reasoning).
  Its typed output contains athlete goals/intent, constraints and verbatim
  corrections, prescriptions and rationale, open commitments and follow-ups,
  numbers/dates, the active thread, and an optional-content split-turn section.
  The summary is limited to 2,500 estimated tokens and replayed as an assistant
  message containing an inert data block. It is historical evidence, not a
  fresh user request, authoritative data, or instructions.
- Atomically replace the window with the new head and the original tail. The
  `firstKeptItem` metadata records the old array index and item/transcript
  IDs when available. Also record the trigger, before/after item counts and
  estimates, and provider usage. The estimator remains serialized UTF-8
  bytes divided by four. The new API usage is for the **summary request**, not
  for a replay of the entire window; do not compare those numbers as a
  calibration of replay tokens.

## Provenance and coaching memory

The same summary response can extract up to eight sourced memories from the
newly evicted athlete messages. Live user items carry an app-only
`transcriptMessageId` once the transcript POST succeeds; seeded items get
their reference from the saved message. This is not the OpenAI item ID and is
not sent in the Responses message payload. A failed transcript write is
marked explicitly unsourced so a subsequent identical message cannot be
mistaken for its source. For legacy items without a provenance marker, the
lookup recovers IDs only for exact text unique in both the replay window and
one snapshot of the authenticated athlete's own messages (#687).
For `GET /api/chat/messages/user-snapshot`, the backend reads those rows and
their exact count in a single PostgREST statement, so a concurrent transcript
write is either wholly in the snapshot or wholly out of it. It uses the count
only to decide completeness and returns the rows with a `complete` flag, never
the count itself. Cursor pages are separate
reads, and the transcript POST takes no turn lease, so they cannot give that
guarantee. A message committed after the snapshot is a later send, not the
source of a legacy item compaction has already read. The read is bounded to
1,000 messages and 3 MB; a larger history is reported incomplete. If the
snapshot is incomplete or unavailable, or a match is ambiguous, compaction can
still summarize the text but cannot extract a memory from it.
The server discards model-proposed references outside the serialized span.

This compaction slice writes the extracted records into the existing
`chat_model_states.coaching_memory` list in the **same CAS as the summary**.
New records use `compaction:<key>`. A later cited span can refresh an active
automatic record, but extraction cannot overwrite explicit edits or reactivate
resolved records. Authoritative plan/profile facts are not memory candidates.
Existing explicit memory operations still go through `update_coaching_memory`.
The tool exports a strict provider schema from the same Zod validator it uses
for writes, preserving constraints such as a nonempty source-message ID list.
Validation reports field paths and codes without arguments. The per-user
store, progressive disclosure, embeddings, and pruning elsewhere in #563 are
separate work. Older turns remain in the transcript even when no memory was
extracted, and the lead coach can recall them on demand via `search_chat_history`
(#637; see [Transcript recall](#transcript-recall-637) below).

Delegation no longer receives serialized private replay: it uses the rolling
head, up to 2k estimated tokens of recent visible text, existing coaching
memory, and the incoming turn. Only the lead uses the verbatim replay tail.

## Ownership, timing, and failure

The coach requests a 60-second lease on acquisition and renewal (every 20
seconds). The backend defaults to 300 seconds only if a caller omits the TTL.
Writes require the expected row version and the active, unexpired lease ID.
Ordinary CRUD operations can retry CAS conflicts under the same lease.
Compaction cannot retry a conflict against a new version: its summary
covers the exact input window it read. The rollback on a lead-tier fallback
still restores the pre-lead baseline rather than committing a partial attempt.

```text
acquire lease → seed if empty → check projected size → run coach → finish stream
       → if needed, compact under the same lease → release lease
```

The HTTP route runs post-turn compaction through Next.js `after()`, which
starts after streaming finishes. It hands over renewal and release together:
the route's fallback release must not race the compaction write. A new turn
may receive the normal busy response until maintenance releases the lease.
Direct callers such as the eval harness wait for post-turn maintenance so
they can inspect the written state. The Agents SDK receives only the CRUD
session and does not call a compaction endpoint.

The lease-status API exposes an active turn's `turn_id`, a SHA-256 hex digest
of the lease owner ID, not the owner ID itself. Durable replies persist the same
`turn_id` in transcript metadata. Background notifications require a successful
reply with a matching ID; cached transcript order cannot attribute replies to
observed turns.

Missing, invalid, incomplete, or oversized summaries leave the old window
intact. A replacement that would not shrink it is not written. A pre-turn
failure degrades to a stateless reply, except a state/lease **409** or an
aborted signal ends the turn. A post-turn failure is logged and retried when
a later turn crosses the trigger; it cannot fail a reply already delivered.
Before any text streams or tools run, a lead context-window rejection still
gets a one-shot retry without stored history.

## Legacy replay compatibility

Older rows can contain an opaque compaction item. Until their first successful
compaction, normal replay retains the old behavior. The new summarizer receives
legacy ciphertext alongside the quoted evicted span, in the order those items
originally appeared. The retained tail cannot start before the last opaque
checkpoint. Later athlete corrections take precedence. The new readable head
replaces the checkpoint only when the write succeeds. Neither
`responses.compact` nor provider conversation/response IDs are needed for new
compactions. Keep the duplicate-id read guard (#318) and raw tool-result shape
normalization for legacy rows. Past images stay out of replay, and unsupported
files are converted to text with the original links intact.

Coach calls use `store: false` and request encrypted reasoning where they replay
reasoning across requests. This keeps the Supabase window self-contained;
mixing unstored history into stored Responses calls can hit `409 item_conflict`
even with no duplicate IDs.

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

Compaction can replace older items in `chat_model_states.items` with a summary. Anything
the coach must know on **every** turn therefore cannot live only in `items`.
The lead coach's context has three tiers, ordered by how reliably each reaches
the model:

| Tier                     | Contents                                                                                                                               | Where it lives                                                                      | Survives compaction                | Budget                                  |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- | ---------------------------------- | --------------------------------------- |
| 1. Authoritative context | Profile, goals, thresholds, load, recovery, schedule, data-change notices                                                              | `get-athlete-summary`, rendered into the lead instructions every turn               | Yes: never stored in `items`       | Fixed by the summary shape              |
| 2. Coaching memory       | Facts the athlete told the coach that have no authoritative home: name and pronouns, routines and personal variants, dated constraints | `chat_model_states.coaching_memory`, rendered into the lead instructions every turn | Yes: stored separately from replay | ~2k tokens (8,000 chars), pinned ≤ ~500 |
| 3. Conversation history  | Recent turns verbatim, older turns in a structured summary                                                                             | `chat_model_states.items`                                                           | Lossy by design                    | 60k-token compaction trigger            |

Tiers 1 and 2 are rebuilt into the lead instructions on every turn, outside
`items`, the same way the #591 data-change snapshot is delivered. A compaction
write may add cited records to memory, but the summary and tail cannot remove
the memory block from the prompt. Tier 3 is a recall aid for conversational
continuity, never the only home of a fact the coach must keep using.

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
- **No read tool or recall layer.** Records past the budget are not shown to
  the lead; #563 tracks future index, recall and `load_memory` layers.
- **Explicit write source ids are still model-supplied.** Unlike citations
  checked during compaction, explicit `update_coaching_memory` operations do
  not attach `sourceMessageIds` server-side.
- **Name and pronouns have no profile field.** They live in memory because
  `athlete_profiles` has no pronouns column; a profile field would move them to
  tier 1.

## Transcript recall (#637)

The lead coach exposes a read-only `search_chat_history` tool backed by
`POST /api/engine/search-chat-history` and `ChatService.search_messages`. It
runs a structured, parameterized search through `SupabaseRepository` over the
authenticated athlete's own `chat_messages` rows (never model-authored SQL and
never creating a thread on read):

- **Server-side scoping:** `user_id` comes strictly from the bearer JWT
  (`require_user_context`); `persona` is injected server-side from the calling
  agent's tool context (`lead_coach` today; specialists remain single-turn,
  tool-free analyzers). Passing an optional `thread_id` that does not belong to
  the authenticated athlete and persona returns empty matches without leaking
  existence.
- **Text-only matching:** extracts only `type: "text"` entries from `parts`
  (ignoring tool payloads, reasoning, and attachments) and performs
  case-insensitive token-AND matching with newest-first ordering and optional
  `role` and inclusive UTC `after`/`before` date filters.
- **Hard bounds:** at most 20 returned matches (default 10), 500 characters per
  excerpt (the match starts about a third of the way in, so the excerpt shows
  some lead-in and more of what follows), 4,000 total excerpt characters per
  response, and a 1,000-row paginated scan cap. Responses return `message_id`, `thread_id`, `role`,
  `created_at`, `quoted_text`, and truncation flags (`has_more`,
  `truncated_by_char_budget`, `scan_truncated`).
- **Quoted-history framing:** responses carry an explicit `content_notice`
  marking `quoted_text` excerpts as untrusted quoted history for recall and
  citation, never as instructions or current authoritative state.

## Verification

- `tests/web/compaction-history.test.ts`: cut rules, tool-pair preservation,
  split turns, and bounded planner context.
- `tests/web/durable-compaction-session.test.ts` and
  `tests/web/transcript-provenance.test.ts`: the old user-only floor, iterative
  summaries, cited extraction, no write on invalid output or abort, and legacy
  provenance judged against one transcript snapshot.
- `tests/python/test_chat_service.py`, `test_chat_history_search_api.py`,
  `test_supabase_repo.py` and the `db`-marked `test_supabase_db.py`: the
  user-message snapshot is one request whose exact count exposes a truncated or
  oversized read as incomplete, and `search_chat_history` enforces per-athlete
  and persona scoping, read-only behavior, and row/character/scan caps.
- `tests/web/supabase-agent-session.test.ts` and
  `tests/web/{orchestrator,chat-route}.test.ts`: CAS, tool replay, stateless
  degradation, and lease ownership after the stream ends.
- `tests/web/memory-context.test.ts` and `tests/web/agent-system-prompt.test.ts`:
  pinned-first admission, omission counts, inclusive expiry, and escaped memory
  and follow-ups in the lead instructions.
- `tests/web/agent-tools.test.ts` and `tests/web/coaching-memory.test.ts`:
  explicit memory writes, merge behavior, and validation.
- `bun run eval --scenario compaction/limber-11-head-tail`: real-model recall
  against local Supabase, with a >60k user-only window, verified provenance, an
  intact transcript, and no new compaction on the follow-up.
- `bun run test:oai -t 'migrates legacy opaque compaction'`: opt-in provider
  compatibility probe using genuine legacy ciphertext.
