# Environment Bootstrap

This document covers how to provision preview and production infrastructure for this project. Running the bootstrap script creates and configures Supabase projects, Cloudflare R2 buckets, and Vercel environment variables from a single command.

## How it works

`.env.bootstrap` holds your **platform admin credentials** — the tokens used to manage infrastructure. These are shared across environments. The `--env` flag determines which environment is being provisioned.

```text
.env.bootstrap          → who you are (admin tokens, shared app secrets)
--env preview|prod      → which environment to operate on
.state.{env}.json       → generated secrets for that env (Supabase DB password, R2 token, JWT secret)
```

The script is idempotent — safe to re-run. It will create resources that don't exist and update Vercel env vars in place without creating duplicates.

## Prerequisites

You need accounts on all three platforms and the following CLI tools installed:

- `uv` (Python package manager)
- `supabase` CLI (used for `db push`)
- `vercel` CLI (used to link the project)

The Vercel project must already be linked (`vercel link`) so that `.vercel/project.json` exists.
For existing Supabase projects, authenticate the Supabase CLI first:

```bash
supabase login
supabase init
supabase link --project-ref <project-ref>
```

## Step 1 — Get your admin tokens

| Token                   | Where to get it                                                                                                                                                                                                            |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SUPABASE_ACCESS_TOKEN` | supabase.com → Account → Access Tokens; only needed for auto-creating projects                                                                                                                                             |
| `SUPABASE_ORG_ID`       | Your org slug from the Supabase dashboard URL; only needed for auto-creating projects                                                                                                                                      |
| `CF_API_TOKEN`          | dash.cloudflare.com → My Profile → API Tokens → create with **Workers R2 Storage:Edit**, plus **API Tokens:Edit** if bootstrap should mint the R2 S3 runtime token (see [R2 runtime credentials](#r2-runtime-credentials)) |
| `CF_ACCOUNT_ID`         | Cloudflare dashboard right sidebar (any page)                                                                                                                                                                              |
| `OPENAI_API_KEY`        | platform.openai.com                                                                                                                                                                                                        |
| `TAVILY_API_KEY`        | tavily.com                                                                                                                                                                                                                 |
| `SENTRY_DSN`            | Sentry → Settings → Projects → `javascript-nextjs` → Client Keys (DSN); server-side key, optional                                                                                                                          |
| `SENTRY_PUBLIC_DSN`     | A second Sentry Client Key for the browser (public); optional                                                                                                                                                              |
| `SENTRY_AUTH_TOKEN`     | Sentry → Settings → Auth Tokens (scope `project:releases`); optional, build-time source-map upload                                                                                                                         |

Vercel authentication uses the local `vercel` CLI (`vercel login`); no token is needed in `.env.bootstrap`.

## Step 2 — Create `.env.bootstrap`

```bash
cp .env.bootstrap.example .env.bootstrap
```

Fill in all required values. This file is gitignored and never committed.

If your Supabase projects already exist, set `SUPABASE_PROJECT_REF_PREVIEW` and/or `SUPABASE_PROJECT_REF_PROD` to their project refs (found in the Supabase dashboard URL). Leave blank to auto-create new projects named `fitness-coach-agent-preview` and `fitness-coach-agent-prod`.

Existing projects can use your local Supabase CLI login to fetch API keys. If `supabase projects api-keys --project-ref <project-ref> --output json` returns `401`, copy the Supabase URL, anon key, and service role key from Project Settings -> API into `SUPABASE_URL_PREVIEW`, `SUPABASE_ANON_KEY_PREVIEW`, and `SUPABASE_SERVICE_ROLE_KEY_PREVIEW` (or the matching `_PROD` variables).

Automated migrations also need the database password for existing projects. Set `SUPABASE_DB_PASSWORD_PREVIEW` and/or `SUPABASE_DB_PASSWORD_PROD` in `.env.bootstrap` when using an existing project. For projects created by the bootstrap script, the generated password is captured in the state file.

Set `PRODUCTION_DOMAIN` if you have a custom domain (e.g. `app.example.com`). Leave blank to auto-detect from your Vercel project aliases.

Bootstrap intentionally leaves R2 bucket CORS unconfigured. Browser clients should upload files to the backend proxy, and the backend writes to R2 with bucket-scoped S3 credentials (see [R2 runtime credentials](#r2-runtime-credentials)). If browser-direct presigned uploads are reintroduced, track and configure exact R2 CORS origins separately; wildcard origins like `https://*.vercel.app` are not accepted by the Cloudflare R2 CORS API.

### Supabase auth redirect URLs

Bootstrap automatically configures the Supabase project's auth settings via the Management API when `SUPABASE_ACCESS_TOKEN` is set:

- **Site URL** — set to your production domain or the Vercel project's stable alias.
- **Redirect URLs** — `https://*.vercel.app/**` is added for preview environments; `http://localhost:3000/**` and `http://localhost:3001/**` are included for local development.
- **Email confirmation** — disabled (`MAILER_AUTOCONFIRM=true`) so first-time signups receive the passwordless login email instead of the default signup confirmation.
- **Email templates** — Magic Link and Confirm Signup use `supabase/templates/email-otp.html`: `{{ .Token }}` for the 6-digit code and a direct app callback containing `{{ .TokenHash }}` for the sign-in link (issue #524). The callback verifies the hash server-side; it does not require a PKCE cookie from the requesting browser.
- **Preview base URL** — `APP_BASE_URL` is removed from the Vercel Preview environment so preview deployments fall back to Vercel's per-deployment `VERCEL_URL`.

If `SUPABASE_ACCESS_TOKEN` is not set (e.g. existing projects using CLI login), bootstrap prints the values to configure manually in the Supabase dashboard:

- **Authentication → URL Configuration**: set Site URL and add redirect URL patterns
- **Authentication → Providers → Email**: disable _Confirm email_ so OTP codes are sent directly
- **Authentication → Email Templates**: copy `supabase/templates/email-otp.html` into both Magic Link and Confirm Signup (deploy the updated callback first)
- **Vercel → Project Settings → Environment Variables**: remove `APP_BASE_URL` from Preview; keep it only for Production

### Roll out the email-link fix (#524)

Apply this separately to preview and production; their Supabase projects and Vercel settings
are independent. No database migration or new secret is needed.

1. Deploy the app with the updated `/auth/callback` before changing email templates. Until
   then, use the six-digit code; old `ConfirmationURL` links still use the incompatible
   implicit flow and are not repaired by deploying the new callback.
2. In each project's **Authentication → Email Templates**, replace the bodies of **Magic
   Link** and **Confirm Signup** with `supabase/templates/email-otp.html`. Bootstrap uses
   this same file for future runs, and local Supabase uses it via `supabase/config.toml`.
   Do not run the full infrastructure bootstrap merely to update two templates.
3. In **Authentication → URL Configuration**, verify the Site URL and allowed redirect
   URLs for that environment. The app sends `emailRedirectTo` as
   `https://<request-origin>/auth/callback?return_to=<encoded-local-path>`. The template
   uses `RedirectTo`, not `SiteURL`, to stay on the deployment that requested the email.
   Its `&amp;token_hash=...` suffix depends on the existing `?return_to=` query: other
   OTP senders must follow that contract. Keep production redirect allowlists restricted
   to trusted hosts; avoid project-wide preview wildcards on production.
4. Request a **fresh** email. Verify its link lands on the requesting deployment and
   signs in without an originating browser session (test another browser), and that a
   separate fresh email still supports six-digit code entry. Also test `/profile` and
   the consent return path. The link and code are alternatives for the same single-use
   credential; after one succeeds, reuse of either must fail. Test an expired link too.
   If email verification succeeds but app browser-session setup is unavailable, the
   callback preserves the Supabase session and displays **Retry sign-in**. Retry uses
   the authenticated cookie session, not the consumed link; an expired session still
   requires a fresh email.
5. If this fails, check **Authentication → Logs** in the same Supabase project and the
   app's `auth callback: email verification failed` log. Confirm Vercel's server and
   public Supabase settings refer to that same project. Never share raw links, tokens,
   session cookies, or service-role keys; share only the host/path, query parameter
   names, timestamp, and error code. Email security scanners can consume single-use
   links, invalidating that email's code too. Request a fresh email and enter its code
   without opening the link. If scanners consume every new email automatically, use
   the OTP-only template mitigation below; a scanner-safe confirmation interstitial
   is a separate enhancement.

If an immediate mitigation is needed before deployment, temporarily remove the link from
both hosted email templates and keep `{{ .Token }}`. Re-enable the new hash link only after
the callback is deployed. Do not re-enable `{{ .ConfirmationURL }}`.

### R2 runtime credentials

The backend needs bucket-scoped R2 S3 credentials. Each run resolves them from the first source that has them:

1. **`.env.bootstrap`** — `R2_ACCESS_KEY_ID_PREVIEW` / `R2_SECRET_ACCESS_KEY_PREVIEW` (or the matching `_PROD` values). Set both or neither; one without the other aborts the run.
2. **The state file** — credentials saved by an earlier run (see [State files](#state-files)).
3. **Minted through the Cloudflare API** — bootstrap creates a token named `fitness-coach-agent-{env}` scoped to the bucket and saves it to the state file. A token with that name that already exists is deleted first, because Cloudflare shows a token's secret only at creation; anything else using the old token loses R2 access, and stays without it if the replacement fails. This is the only path that needs **API Tokens:Edit** on `CF_API_TOKEN`.

So leave the `R2_*` values blank to have bootstrap mint the credentials. To keep `CF_API_TOKEN` limited to **Workers R2 Storage:Edit**, supply them yourself in two passes:

1. Run bootstrap once so it creates or verifies the bucket. Without **API Tokens:Edit** this run fails at the minting step, after the bucket exists.
2. In the Cloudflare dashboard, go to R2 -> Manage API tokens and create an account-level token scoped to that bucket with Object Read & Write.
3. Copy the generated Access Key ID and Secret Access Key into `R2_ACCESS_KEY_ID_PREVIEW` / `R2_SECRET_ACCESS_KEY_PREVIEW` or the matching `_PROD` values.
4. Rerun bootstrap so it writes those runtime credentials to Vercel.

### Rotating R2 credentials and revoking old tokens

Rotation has two halves, and bootstrap only does the first:

1. **Replace the credentials the app uses.** Bootstrap deletes and re-mints only a token named `fitness-coach-agent-{env}`. A token you created by hand in the Cloudflare dashboard has a different name, so bootstrap never removes it, and it keeps granting access to the bucket until you revoke it.
2. **Revoke the old token yourself.** This is a manual step, done last.

For the environment you are rotating (`preview` and `prod` hold separate tokens; do one at a time):

1. Create the replacement token, or let bootstrap mint it. To supply it yourself, follow the two-pass steps above and put the new pair in the matching `R2_*_PREVIEW` / `R2_*_PROD` values in `.env.bootstrap`. To have bootstrap mint it, blank those values and remove `r2_access_key_id` and `r2_secret_access_key` from `scripts/bootstrap/.state.{env}.json` (see [State files](#state-files)). Minting deletes the active `fitness-coach-agent-{env}` token before the new pair is deployed, so uploads fail until step 2 completes. To keep uploads running, create the replacement yourself under a name other than `fitness-coach-agent-{env}` and put it in `.env.bootstrap`. The bucket already exists when you rotate, so skip the first bootstrap pass of the two-pass steps: if `CF_API_TOKEN` can edit tokens and no credential pair is set, that pass mints and deletes the active token before your replacement is ready. Create the replacement before running bootstrap at all.
2. Rerun bootstrap with `--env {env}` so the new credentials are written to Vercel, then redeploy that environment.
3. Verify that the replacement pair is the one in use, because a stale state-file pair can be reused silently. Confirm the bootstrap run completed successfully (not a `--dry-run`, and not an error after the R2 step), then read the credential line it printed in its `[2/4] Cloudflare R2` step. That line is printed before the token is created, so it only counts once the run has finished:
   - `Minting R2 S3 token via Cloudflare API…` means it created the token and deleted the old `fitness-coach-agent-{env}` token, so a passing upload can only be using the new one.
   - `Using R2 S3 credentials from .env.bootstrap.` means it used the pair you supplied. Compare `r2_access_key_id` in `scripts/bootstrap/.state.{env}.json` with the replacement access key ID you saved when creating the token, locally and without sharing either value. The bootstrap summary shows only the last four characters, so a matching suffix alone is not confirmation.
   - `Using R2 S3 credentials from state file.` means bootstrap reused the pair saved in the state file. If that pair is the old one, stop, and clear the state keys or set the new pair before rerunning. If an earlier run minted the replacement and failed after saving it (so this retry deployed it), keep it and do not clear the state keys: clearing them makes the next run delete the newly deployed token and interrupts uploads.

   Then verify uploads work in that deployment.

4. Only then, in the Cloudflare dashboard go to R2 -> Manage API tokens and revoke the old token, whether it was created by hand or by an earlier bootstrap run. Revoking earlier breaks uploads until the new credentials are deployed.

Never paste access key or secret values into docs, issues or PRs.

### Sentry observability (optional)

Set `SENTRY_DSN`, `SENTRY_PUBLIC_DSN`, and `SENTRY_AUTH_TOKEN` in `.env.bootstrap` to provision Sentry. All are optional — leave any blank to skip that var. Use **two distinct DSNs** (separate Client Keys) so the public browser key can never expose the server one; Sentry separates environments via the `environment` tag. Bootstrap writes:

| Vercel env var           | Source              | Runtime                                                                       |
| ------------------------ | ------------------- | ----------------------------------------------------------------------------- |
| `SENTRY_DSN`             | `SENTRY_DSN`        | server, edge, Python backend — stored sensitive (write-only)                  |
| `NEXT_PUBLIC_SENTRY_DSN` | `SENTRY_PUBLIC_DSN` | browser — public, must be `NEXT_PUBLIC_` to be inlined into the client bundle |
| `SENTRY_AUTH_TOKEN`      | `SENTRY_AUTH_TOKEN` | build-time source-map upload; stored as a sensitive (write-only) var          |

The `environment` tag comes from `APP_ENV` (server/edge/Python) and `NEXT_PUBLIC_VERCEL_ENV` (browser). The latter is injected automatically by Vercel **only if** the project's _Automatically expose System Environment Variables_ setting is on (the default) — if a production client event shows up tagged `development`, check that setting first.

## Step 3 — Run the bootstrap

```bash
# Preview environment
bun run setup:preview

# Production environment
bun run setup:prod
```

Each run:

1. Creates (or verifies) the Supabase project and applies all pending migrations via `supabase db push`
2. Creates (or verifies) the R2 bucket
3. Resolves bucket-scoped R2 S3 credentials for backend-proxy uploads (see [R2 runtime credentials](#r2-runtime-credentials))
4. Generates a stable `APP_JWT_SECRET` (kept consistent across re-runs)
5. Upserts all environment variables into the correct Vercel target scope, and creates any missing workout-reminder Web Push VAPID keys / `CRON_SECRET` without rotating existing ones

After it completes, run `vercel env ls` to confirm the vars are set, then redeploy.

## Workout reminders (Vercel only)

To provision or inspect only the workout-reminder Web Push VAPID keys and `CRON_SECRET` (#665)
without touching Supabase, Cloudflare R2, or `.env.bootstrap`:

```bash
vercel login                                       # browser OAuth (if not already logged in)
vercel link                                        # if .vercel/project.json is missing
bun run setup:reminders -- --env both --dry-run    # preview changes
bun run setup:reminders -- --env both              # configure preview + production
```

This standalone entry point (`scripts/bootstrap/workout_reminders.py`) generates a separate
P-256 VAPID key pair and `CRON_SECRET` per environment only when they are missing in Vercel,
marks `WEB_PUSH_VAPID_PRIVATE_KEY` and `CRON_SECRET` as sensitive, never prints secret values,
and preserves existing keys unless `--rotate-vapid` or `--rotate-cron-secret` is passed. See
[docs/workout-reminders.md](docs/workout-reminders.md#setup) for rotation and schedule checks.

## Private eval fixture store

Real athlete data for the coach evals (#612) belongs in two private R2 buckets, separate from the
chat-upload buckets above and named so they cannot be mistaken for the customer-facing
environments:

- `coach-eval-fixtures-stable`: what evals normally run against.
- `coach-eval-fixtures-candidate`: where dataset changes are tried first, then promoted.

Provisioning creates the buckets empty. Load the real data separately: put it in the gitignored
`.evals-private/` and run `bun run eval:private -- push --track both`.

```bash
bun run setup:eval-fixtures -- --track both --dry-run   # preview
bun run setup:eval-fixtures -- --track both --write-env-file .env.evals-private
```

This is a separate entry point from `setup:preview` / `setup:prod`: it never touches Supabase or
Vercel and never re-mints the chat-upload tokens. Per track it creates the bucket, makes sure
nothing exposes it publicly (it disables the r2.dev URL if on, and refuses to continue if a custom
domain exists), and mints two tokens named `coach-eval-fixtures-{track}-read` (Bucket Item Read
only) and `coach-eval-fixtures-{track}-write`. It needs a **user** `CF_API_TOKEN` with
Workers R2 Storage:Edit and API Tokens:Edit (see the table above).

Cloudflare shows a token secret once, so secrets are saved to
`scripts/bootstrap/.state.eval-fixtures-{track}.json` before anything else can fail. Set
`BOOTSTRAP_STATE_DIR` to keep them in a durable checkout instead of a worktree you will delete
(the directory is created if needed; `.state.*.json` is gitignored in any directory, so the files stay
out of `git add` wherever you point it).
`--write-env-file` merges the `PRIVATE_FIXTURES_*` values that `bun run eval:private` reads into
the file you name (mode 600); they are never printed.

Unlike the chat-upload tokens, a same-named token with no cached secret is an **error** here, not a
silent delete. To replace tokens, pass `--rotate`. It acts on **every token of each selected
track**: both the read and the write token are deleted and re-minted, even if their secrets are
cached, so `--track both --rotate` invalidates all four credentials. Name a single track
(`--track candidate --rotate`) to limit it. Anything still using an old token loses access, so
update every place the old values were copied.

Using the store (pull, push, promote, skip behaviour): [docs/evals.md](docs/evals.md#private-fixture-store).

## State files

Generated secrets that are only available at creation time (Supabase DB password, R2 token secret, JWT secret) are persisted to `scripts/bootstrap/.state.{env}.json`. These files are gitignored. Keep them safe. If the state file's R2 secret is lost, re-run the script with the `R2_*` values blank: it replaces the token and captures the new secret. While the state file still holds `r2_access_key_id` and `r2_secret_access_key`, a re-run reuses that pair without checking it against Cloudflare, so to rotate the token, or after deleting it in the Cloudflare dashboard, remove those two keys from the state file first. A pair set in `.env.bootstrap` takes precedence over both and is written back to the state file, so replace it with the new credentials, or blank it if bootstrap should mint the replacement.

If a bootstrap run created a Supabase project but failed before writing the state file, reset that project's database password in the Supabase dashboard, then set `SUPABASE_PROJECT_REF_PREVIEW`/`SUPABASE_PROJECT_REF_PROD` and the matching `SUPABASE_DB_PASSWORD_PREVIEW`/`SUPABASE_DB_PASSWORD_PROD` in `.env.bootstrap` before rerunning. If Supabase API key lookup also fails with `401`, set the matching `SUPABASE_URL_*`, `SUPABASE_ANON_KEY_*`, and `SUPABASE_SERVICE_ROLE_KEY_*` values from the dashboard.

## Re-running

The script is safe to re-run at any time:

- Existing Supabase projects are detected by name and reused
- Migrations already applied are skipped by the Supabase CLI
- Existing R2 buckets are detected and reused; R2 credentials come from `.env.bootstrap` or the state file before a new token is minted
- Vercel env vars are updated in place (no duplicates)

If Supabase reports `Remote migration versions not found in local migrations directory`,
stop and compare migration history before retrying bootstrap. See
`docs/supabase-migration-history.md`.

To skip migrations on a re-run (e.g. when only updating env vars):

```bash
bun run setup:prod -- --skip-migrations
```

To preview what would happen without making any changes:

```bash
bun run setup:prod -- --dry-run
```

## APP_BASE_URL behavior

| Environment | Value                                 | Why                                                                                                                                              |
| ----------- | ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| Production  | Set to your domain                    | Required for OAuth issuer, JWT audience, and redirect URLs                                                                                       |
| Preview     | Not set                               | Python backend falls back to `VERCEL_URL` (auto-set by Vercel on every deployment); Next.js auth callback falls back to `request.nextUrl.origin` |
| Local dev   | Falls back to `http://localhost:3000` | Same `VERCEL_URL` fallback logic — returns localhost when not on Vercel                                                                          |
