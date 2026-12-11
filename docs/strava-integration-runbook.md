# Strava Integration Runbook

Operational notes for the per-athlete Strava connection (issue #340). This first
release covers **connect / status / disconnect / manual Sync now** with
Strava-correct rotating-token refresh. Webhooks, scheduled polling, retention
jobs, cross-provider deduplication, and feeding Strava data into AI/agent paths
are explicit non-goals for this PR.

## Client-library decision (2026-07-21)

**Decision: do not add `stravalib`; keep the direct async `httpx` boundary in
`backend/services/strava.py`.** This is an intentional architecture decision,
not a temporary omission. We evaluated `stravalib` 2.5.0 (released 2026-06-01)
and will not mix it into this integration.

`stravalib` is a capable, maintained client for synchronous Python applications,
but it is a poor fit for this service:

- its transport uses synchronous `requests`, and its rate limiter calls
  `time.sleep`; invoking either in an async FastAPI handler would block the event
  loop (offloading every call to a worker would add complexity without removing
  the other mismatches);
- its automatic refresh mutates tokens held by one client instance and refreshes
  only after expiry, whereas this app refreshes one hour early, encrypts both
  rotated tokens, and compare-and-swaps them in shared persistence so concurrent
  serverless invocations cannot overwrite a newer refresh;
- this release uses only four small HTTP surfaces (authorize, token,
  revoke, and paginated activity summaries), with application-specific
  response validation, retry semantics, provenance allowlisting, and HTTP error
  contracts that a wrapper would not replace; and
- adopting it would add `requests`, `arrow`, and `pint` to the production graph
  while retaining most of the current service code around it.

Do not add `stravalib` merely for activity models, OAuth URL construction, or
pagination. Revisit this decision only if the integration expands enough to
make broad endpoint coverage material **and** the library offers a genuinely
async transport plus hooks that preserve application-owned refresh persistence
and rate-limit/error behavior. Record any reversal here before changing code.

## Data contract

- **Capacity:** one authorized athlete (Single Player Mode).
- **Scope requested:** `read,activity:read`. Only Me activities and write access
  are not requested.
- **Imported summary fields:** Strava activity id + athlete id (provenance),
  `sport_type` (deprecated `type` only as fallback), start/moving/elapsed time,
  distance, elevation gain, average/max HR, average and weighted-average power,
  cadence, and optional name/device name for provenance.
- **Excluded:** streams, GPS, maps, routes, segments, photos, social counts, and
  upload identifiers. TSS, intensity factor and time-in-zone stay unset.
- **Provider-owned vs athlete-owned:** provider writes only the imported summary
  metrics. Athlete notes, RPE, and fueling notes are not inferred. Strava
  imports never create planned-workout links (idempotent insert on
  `strava:{athlete_id}:{id}`).
- **AI-processing boundary:** `source='strava_sync'` data is allowed in the
  non-AI calendar and profile connection/sync flows, but is excluded from every
  activity read reachable by an agent: recent activities, compliance and plan
  matching, threshold recalibration, and load recomputation. Guessed activity
  IDs cannot bypass the boundary, legacy Strava auto-matches are neutralized in
  AI-facing plan reads. As a backstop, the TypeScript tool executor rejects a
  response if any object (including nested objects) has `source: "strava_sync"`
  and also contains at least one of `activity_date`, `source_file_key`, or
  `raw_extraction`. A source label alone does not trigger the guard: recovery
  logs can use it as free-form text. Do not rely on this check to catch other
  response shapes or derived results; exclude Strava data at the server read
  boundary before it can enter tool, specialist, delegation, or durable model
  context.

## Configuration (fail-closed)

The integration returns `503` until the enable flag and all three required
credentials are configured: `STRAVA_INTEGRATION_ENABLED=true`,
`STRAVA_CLIENT_ID`, `STRAVA_CLIENT_SECRET`, and
`STRAVA_TOKEN_ENCRYPTION_SECRET`. `STRAVA_AUTHORIZATION_VERSION` is optional;
when set, it is a coarse consent label surfaced in status.

```dotenv
STRAVA_INTEGRATION_ENABLED=false   # flip true after credentials are set
STRAVA_CLIENT_ID=
STRAVA_CLIENT_SECRET=
STRAVA_TOKEN_ENCRYPTION_SECRET=    # must differ from the Intervals secret
STRAVA_AUTHORIZATION_VERSION=      # optional consent label surfaced in status
```

The Vercel bootstrap marks `STRAVA_CLIENT_SECRET` and
`STRAVA_TOKEN_ENCRYPTION_SECRET` as sensitive (`SENSITIVE_ENV_KEYS`). Access and
refresh tokens are not Vercel environment variables. The backend encrypts both
with `STRAVA_TOKEN_ENCRYPTION_SECRET` before storing them as ciphertext on each
athlete's row in `strava_connections`.

## Registering the callback

Register only the base host/domain (for example, `coach.example.com`) as the
Authorization Callback Domain in the Strava API application—do not include a
scheme or path. The OAuth redirect URI sent by this app is separately
`<base_url>/api/strava/callback`; for local development, use callback host
`localhost` and redirect URI `http://localhost:3000/api/strava/callback`. Strava
access tokens expire ~6h, so local development uses the real OAuth + refresh
flow — there is no static dev token bypass.

## Token rotation

- Refresh runs before every API request when the token is within one hour of
  expiry.
- Both the access and refresh tokens are re-encrypted and persisted atomically
  via `rotate_strava_tokens`, which compare-and-swaps on the previously observed
  `expires_at`. A lost CAS reloads the already-rotated token instead of
  overwriting it. The returned refresh token is always treated as authoritative.
- An `invalid_grant`/401 on refresh marks the connection reconnect-required (no
  retry); the athlete reconnects from `/profile`.

## Disconnect / deletion

`DELETE /api/strava/connection`:

1. Marks the active connection as disconnect-pending, blocking sync and reconnect,
   then decrypts the access token and calls `POST https://www.strava.com/oauth/revoke`
   with HTTP Basic application credentials and a form-encoded `token`. Only a
   `200` response is treated as success.
2. On an upstream failure (including `401`), credentials are retained and the
   endpoint returns `disconnect_pending: true` with reads still blocked; the
   athlete can retry.
3. On success, records remote revocation, then revokes the local connection and
   purges all `source='strava_sync'` activities in one database transaction. If
   the purge fails, retry resumes cleanup without calling Strava again. The
   response includes `deleted_activities`.

While the integration is enabled and configured, status reports a pending purge.
With `STRAVA_INTEGRATION_ENABLED=false`, status instead reports not connected,
which does **not** confirm deletion. Keep the flag off and retry using the
[authenticated DELETE endpoint](#rotating-secrets--responding-to-a-leak).

## Rate limits

Manual sync fetches a single `GET /athlete/activities` page (at most 20 items)
per request. A 25-second budget bounds fetching and writing; the response points
at the next unread page or at an item whose write did not finish in time. This
`next_cursor` keeps the original date range anchored and expires after 24 hours.
In the profile, choose **Continue sync** to resume. A new sync starts from the
first page; repeats are safe because the database enforces provider identity.
The offset is not a Strava snapshot: historical edits during a sync can move
items between pages. Start a new sync to pick up those changes. The last-sync
timestamp advances only after the final page.

`X-RateLimit-*` / `X-ReadRateLimit-*` headers are logged (numeric usage only,
no tokens or URLs). A `429` comes with `Retry-After` for the next quarter-hour
reset; retry with the same continuation.

## Rotating secrets / responding to a leak

On a suspected Strava credential leak, first disable new connections and pulls
(`STRAVA_INTEGRATION_ENABLED=false`). Confirm the disabled configuration is
serving all traffic to the affected database and let any OAuth callbacks
started under the enabled configuration finish or time out. Revoke affected
connections and confirm their local cleanup. The authenticated
`DELETE /api/strava/connection` endpoint still works while sync is disabled,
as long as the application credentials and encryption key are configured.

Keep working credentials for the same Strava application configured until
remote revocation and local cleanup are complete. If `STRAVA_CLIENT_SECRET`
was compromised, rotate it in Strava and configure the replacement before
re-enabling the integration. If you rotate it before cleanup finishes,
configure the replacement before retrying revocation. Rotating the application
secret does not replace the disconnect flow.

The encryption key is shared by all connection rows written by that environment;
replacing it makes every remaining token encrypted with the old key unreadable.
There is no in-place key migration in this release. Before replacing the key,
have an authorized database operator inventory all active connections, including
pending disconnects, without reading token columns:

```sql
select user_id, id from public.strava_connections
where revoked_at is null;
```

Keep the old key and leave sync disabled until **every** connection in this
inventory has been revoked at Strava and purged locally using the disconnect
flow. If the old key is already unavailable, use the recovery procedure below
for each connection. Rerun the inventory and require zero rows before replacing
the key. Reconnecting or replacing the key alone does not revoke access at
Strava.

### Recovering without the old encryption key

The app cannot decrypt the stored token, and revoking the app in Strava does
not update the local revocation marker. Keep the integration disabled. An
authorized database operator must verify the affected environment, app, and
athlete; use the app's `user_id` and that athlete's exact active connection
`id` (not the Strava athlete ID). In the examples below, supply these values
as the `psql` variables `user_id` and `connection_id`. Run as `service_role` or
an authorized database administrator; do not select or export token columns.

Before starting, make sure the disabled configuration is serving all traffic
to this database and let any OAuth callbacks already running with the enabled
configuration finish or time out. The callback checks the flag before the
token exchange, not when it writes the connection.

1. Mark the connection pending to block sync and replacement. Continue only
   if this returns the expected connection ID.

   ```sql
   update public.strava_connections
   set disconnect_pending = true
   where user_id = :'user_id' and id = :'connection_id'::uuid
     and revoked_at is null
   returning id;
   ```

2. Have the affected athlete revoke this app in their Strava settings, and
   verify provider-side revocation for that athlete and app before recording
   it locally. If you cannot verify it, leave the connection pending and stop.
   Continue to the purge only if this update returns the expected ID.

   ```sql
   update public.strava_connections
   set remote_revoked_at = coalesce(remote_revoked_at, now())
   where user_id = :'user_id' and id = :'connection_id'::uuid
     and revoked_at is null and disconnect_pending
   returning id;
   ```

3. Call the existing guarded purge with the same IDs. It marks the connection
   revoked and deletes that athlete's Strava imports in one transaction.

   ```sql
   select public.finish_strava_disconnect(:'user_id', :'connection_id'::uuid)
     as deleted_activities;
   ```

   A non-null count (including zero) confirms the purge, not recovery. On a
   database error, retry the purge for the same IDs; the verified revocation
   marker is already recorded. A `NULL` result means no purge was performed:
   recheck the exact row and confirm whether a prior attempt already completed.
   Do not bypass the guard with a direct delete.

4. After confirming the purge, check for an active connection for the athlete.
   Do not rely on the profile status: it reports disconnected while the
   integration is disabled.

   ```sql
   select id from public.strava_connections
   where user_id = :'user_id' and revoked_at is null;
   ```

   Recovery is complete only if this returns no rows. If it returns an ID,
   keep the integration disabled, confirm callbacks using the old configuration
   have drained, and repeat steps 1–4 using that active connection's ID. Verify
   provider-side revocation for the active connection; do not reuse the old
   row's revocation marker.

## Rollback

Set `STRAVA_INTEGRATION_ENABLED=false` to stop new connections and syncs. Keep
the additive migrations in place. (Webhook deletion handling is not part of this
release, so there is no webhook subscription to preserve.)
