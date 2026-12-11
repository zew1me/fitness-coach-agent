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
mistaken for its source. For legacy items without a provenance marker, a
bounded scan recovers IDs only for exact text unique in both the authenticated
transcript and the replay window. If the scan cannot finish or a match is ambiguous,
compaction can still summarize the text but cannot extract a memory from it.
The server discards model-proposed references outside the serialized span.

This compaction slice writes the extracted records into the existing
`chat_model_states.coaching_memory` list in the **same CAS as the summary**.
New records use `compaction:<key>`. A later cited span can refresh an active
automatic record, but extraction cannot overwrite explicit edits or reactivate
resolved records. Authoritative plan/profile facts are not memory candidates.
Existing explicit memory operations still go through `update_coaching_memory`. The per-user
store, progressive disclosure, embeddings, and pruning elsewhere in #563 are
separate work. Older turns remain in the transcript even when no memory was
extracted; a general transcript search tool is tracked separately in #292.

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

## Verification

- `tests/web/compaction-history.test.ts`: cut rules, tool-pair preservation,
  split turns, and bounded planner context.
- `tests/web/durable-compaction-session.test.ts` and
  `tests/web/transcript-provenance.test.ts`: the old user-only floor, iterative
  summaries, cited extraction, and no write on invalid output or abort.
- `tests/web/supabase-agent-session.test.ts` and
  `tests/web/{orchestrator,chat-route}.test.ts`: CAS, tool replay, stateless
  degradation, and lease ownership after the stream ends.
- `bun run eval --scenario compaction/limber-11-head-tail`: real-model recall
  against local Supabase, with a >60k user-only window, verified provenance, an
  intact transcript, and no new compaction on the follow-up.
- `bun run test:oai -t 'migrates legacy opaque compaction'`: opt-in provider
  compatibility probe using genuine legacy ciphertext.
