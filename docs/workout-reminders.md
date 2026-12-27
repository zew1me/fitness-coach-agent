# Workout reminders (#665)

An opt-in, once-a-day morning notification on days with a planned workout. It names the
workout and invites a reply, so the athlete opens the app and tells the coach "I'm in", "I need
a change", "can we do more" or "move it". This is the first slice of #665; see
[Follow-ups](#follow-ups) for what is deliberately left out.

## Behavior

- **Off by default.** The athlete turns it on in the profile drawer (account menu → Profile →
  Workout reminders). The browser permission prompt appears only after that explicit choice.
- **At most one a day**, sent around the chosen local time (default 07:00, latest 21:00, in
  the browser's IANA time zone). With the 30-minute schedule and Vercel's jitter, it lands within about 45
  minutes of the chosen time.
- **Only when relevant.** No reminder when the active plan has nothing for today (or only a rest
  day), or when every planned workout is already completed, skipped, modified or matched to an
  activity. Superseded plans never count.
- **Never late.** A reminder is only sent within three hours of the chosen time, and the push TTL
  is the time left in that window, so a phone that is off all morning drops it rather than
  showing it in the afternoon.
- **Tapping it** opens the chat with a "Today's workout" card. Its quick replies prefill the
  composer (they never send by themselves), and a link leads back to the reminder settings.
- **Opting out always works**, even when Web Push is not configured.

## Design

```text
Vercel schedule (*/30) ──POST + CRON_SECRET──▶ /api/notifications/workout-reminders/run
                                                 │ opted-in athletes inside their window
                                                 │ minus days already in the ledger
                                                 │ minus athletes with no registered browser
                                                 ▼
                                   decide today (active plan only)
                         nothing_scheduled │ already_done │ open workouts
                                           ▼              ▼
                          ledger insert (user_id, local_date) — the idempotency key
                                                          │ won the insert
                                                          ▼
                              Web Push to each browser (RFC 8030/8291/8292)
                              404/410 or 5 failures in a row → delete subscription
                              ledger → sent | failed
```

| Piece                                | Where                                                                      |
| ------------------------------------ | -------------------------------------------------------------------------- |
| Tables                               | `supabase/migrations/20261222000000_workout_reminders.sql`                 |
| Eligibility, content, run            | `backend/services/workout_reminders.py`                                    |
| Web Push encryption, VAPID, delivery | `backend/services/web_push.py`                                             |
| Persistence                          | `backend/repos/notifications_repo.py`                                      |
| Endpoints                            | `/api/notifications/*` in `api/index.py`                                   |
| Schedule                             | `schedules.workout-reminders` in `vercel.json`                             |
| Service worker                       | `public/sw.js`                                                             |
| Settings UI                          | `components/workout-reminder-settings.tsx`, `lib/use-workout-reminders.ts` |
| Chat landing                         | `lib/workout-reminder-link.ts`, `components/workout-reminder-card.tsx`     |

**Idempotency.** Before sending anything, the run calls `claim_workout_reminder_day`, which
locks and re-verifies current consent (`workout_reminders_enabled`), the selected reminder time
and time zone, and currently owned browser subscriptions, and rechecks that the active plan
and the day's workout eligibility still match the snapshot, before inserting the
`workout_reminder_deliveries` row keyed by `(user_id, local_date)` with
`ON CONFLICT DO NOTHING`. Of two overlapping runs (or a duplicate scheduler delivery) exactly
one wins the claim and dispatches to only the live subscriptions returned by that claim.
Delivery is at most once: if a run dies after claiming, that day's reminder is dropped instead
of risking a duplicate. The push `Topic` header is a second guard: a push service replaces an
undelivered message with the same topic.

**Capacity.** Each run considers at most 1,000 enabled athletes. Above that limit it rotates
through pages in user-ID order on each half-hour slot and shifts the page schedule each day,
so a fixed prefix cannot permanently exclude the rest. An over-cap warning signals that the
three-hour window may still be too short to visit every page; increase capacity or reduce the
load before relying on timely daily delivery at that scale. Runs stopped by the time budget
leave unclaimed athletes for another run.

**Relationship to #222.** PR #702 shows in-tab notifications when the coach replies; that only
needs the Notification API while a tab is open. Reminders arrive while the app is closed, so
they add a service worker and Web Push. Permission is requested through the same
`NotificationsProvider`, so the account menu's "Notifications" toggle stays in sync. That toggle
still controls only coach-reply notifications; reminders have their own switch.

**Security and privacy.**

- OAuth clients need `profile:write` to change reminder preferences or register a browser.
  Registration also requires `plans:read`, because the destination receives workout details.

- The three tables are server-only (RLS on, no client policies, no browser grants).
- Push endpoints and receiver keys are capabilities. They are never logged or returned to the
  browser; per-push diagnostic logs carry only the athlete ID, push service host, outcome and
  status code (never the endpoint, receiver keys, or workout text).
- The backend only sends to a fixed list of browser push service hosts (`fcm.googleapis.com`,
  `updates.push.services.mozilla.com`, `*.notify.windows.com`, `*.push.apple.com`), parsed
  with the same parser that sends the request, so a crafted subscription cannot point the
  scheduler at other hosts.
- The run endpoint requires `Authorization: Bearer $CRON_SECRET` (constant-time compare). With
  no secret configured it does nothing.
- The service worker only opens same-origin URLs. A reminder click carries no workout title
  or date in the navigation; chat loads today's active-plan workout for the signed-in athlete.
  Legacy reminder links are stripped by the worker before navigation. If the calendar cannot
  be loaded or the session changes, the card is not populated from the old link.

## Setup

Nothing sends until these are in place. Until then the run endpoint answers
`{"status": "disabled"}` and the settings section stays hidden.

1. **Apply the migration.** Merging to `main` lets the Supabase GitHub integration apply
   `20261222000000_workout_reminders.sql` (and the follow-up reminder migrations) to preview and
   production. Until they are applied, the `/api/notifications/*` endpoints return 503.
2. **Generate one VAPID key pair per environment** (preview and production). Either:

   ```sh
   npx --yes web-push generate-vapid-keys --json
   ```

   or, without Node packages:

   ```sh
   uv run python - <<'EOF'
   import base64
   from cryptography.hazmat.primitives.asymmetric import ec
   from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

   def b64(raw: bytes) -> str:
       return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

   key = ec.generate_private_key(ec.SECP256R1())
   public = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
   print("WEB_PUSH_VAPID_PUBLIC_KEY=" + b64(public))
   print("WEB_PUSH_VAPID_PRIVATE_KEY=" + b64(key.private_numbers().private_value.to_bytes(32, "big")))
   EOF
   ```

   Rotating a key pair invalidates every existing subscription (push services answer 403).
   The settings UI resubscribes when the athlete next saves, but reminders stop until then,
   and after five failed sends in a row the old subscription is deleted.

3. **Add the environment variables** in Vercel (Project → Settings → Environment Variables, or
   `vercel env add <NAME> <environment>`):

   | Variable                     | Environments        | Value                                       |
   | ---------------------------- | ------------------- | ------------------------------------------- |
   | `WEB_PUSH_VAPID_PUBLIC_KEY`  | Preview, Production | public key from step 2 (per environment)    |
   | `WEB_PUSH_VAPID_PRIVATE_KEY` | Preview, Production | private key from step 2 (mark Sensitive)    |
   | `WEB_PUSH_VAPID_SUBJECT`     | Preview, Production | `mailto:<operator address>` or an https URL |
   | `CRON_SECRET`                | Production          | `openssl rand -hex 32` (mark Sensitive)     |

   Vercel sends the `CRON_SECRET` captured when a deployment becomes current, so **redeploy
   production after adding it**.

4. **Check the schedule.** After the production deployment, `workout-reminders` appears under
   Project → Schedules (active in production; preview branches get it inactive). With a
   current Vercel CLI:

   ```sh
   vercel schedules inspect workout-reminders
   vercel schedules invoke workout-reminders     # run once now
   vercel schedules executions list workout-reminders --since 1d
   ```

   Each run logs `workout reminders run {...}` with counts only.

**Plan limits.** The project is on Hobby, where Schedules can run at most every 15 minutes and
a team gets 5,000 runs per billing period. Every 30 minutes is about 1,490 runs a month.
`tests/web/vercel-config.test.ts` fails on any schedule more frequent than every 15 minutes,
because such a schedule would fail the Hobby deployment. Each Preview branch also keeps its
own (inactive) copy of static schedules, which counts toward the team's 1,000-schedule limit;
check the count after a few weeks of previews.

**Testing on a preview.** Preview schedules start inactive. Set `CRON_SECRET` for Preview too,
enable reminders in the preview UI, then run it once:

```sh
vercel schedules invoke workout-reminders --git-branch <branch>
```

## Follow-ups

- **Coach tool.** Let the coach read and change the preference in chat. The backend already
  returns 409 when enabling without a registered browser, which a tool can relay as "turn it on
  in settings on this device first".
- **iOS.** Safari on iPhone and iPad only supports Web Push for Home Screen web apps, which
  needs a web app manifest and a check of the magic-link flow in standalone mode.
- **Time zone freshness.** The zone is refreshed when the athlete saves settings or registers a
  browser. Chat turns already send `X-Athlete-Timezone`; they could keep it current for
  travelers.
- **Sign-out.** Unsubscribe the browser on sign-out so a shared device stops receiving the
  previous athlete's reminders (a new sign-in that enables reminders already takes the
  subscription over).
- **`pushsubscriptionchange`.** Re-register in the service worker when the browser rotates a
  subscription; today the 404/410 cleanup plus the next settings save covers it.
- **Preferences.** Frequency, quiet days, a "hide workout details on the lock screen" option, and
  more channels (email, native app), as the issue suggests.
- **Measure.** Join the delivery ledger with check-in messages and compliance to see whether
  reminders help before adding any more of them.
