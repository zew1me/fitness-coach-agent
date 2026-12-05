# Async repository migration

## Goal and boundary

FastAPI handlers must await network I/O all the way through the service and repository.
An `async def` wrapper around synchronous `.execute()` still blocks the event loop.
Keep JWT/PKCE checks, payload construction, parsing, and other pure helpers synchronous.
For SDKs without async I/O, explicit thread offloading remains appropriate; do not replace
an existing safe offload merely for naming consistency.

## Completed OAuth slice (#476)

- #478 introduced `AsyncOAuthRepository`, pure helpers in `oauth_repo_base.py`, awaited
  PostgREST calls, async gateway backoff, and opt-in live repository coverage.
- `AuthService` now defaults to that implementation. `oauth_repo.OAuthRepository` and
  the package-level export refer to the same async class; the old synchronous adapter
  has been retired, rather than left available for accidental reuse.
- Consent, reauthorization, code exchange, refresh, revocation, browser-token issuance,
  and bearer grant validation await persistence. `require_user_context` is an async
  FastAPI dependency, including on non-OAuth routes.
- Browser-session verification awaits `httpx.AsyncClient.get` and closes its per-request
  client. JWT/cookie/PKCE helpers remain synchronous.
- The browser-token thread bridge is gone. Successful issuance still renews the browser
  cookie; failed issuance does not. The OAuth repository's PostgREST pool is closed by
  the application lifespan, including exceptional shutdown; unconfigured cleanup is safe.
- Gateway retry still covers the **complete read-then-write operation**, once, only for
  502/503/504. An ambiguous committed INSERT/UPDATE is observed by the next read.
  SQLSTATE `23505` is not retried. This does not fix concurrent first-insert races or
  change code-consumption / refresh-rotation atomicity.

Tests: `test_async_oauth_repo.py`, `test_async_oauth_repo_db.py`,
`test_async_oauth_flow.py`, `test_auth_flow.py`, and OAuth cases in `test_api.py`.
The route integration suite uses the real service and repository with an async fake
PostgREST boundary. Event-based tests check that pending writes and retry sleeps allow
unrelated requests to proceed. Existing HTTP/error contracts remain unchanged, including
bearer validation's existing invalid-token response handling.

## Completed `SupabaseRepository` cutover (#556)

The planned per-domain slices (chat, athlete context, activities/plans) landed as one
cutover instead (decision on #556), following the #484 pattern; Intervals had already moved
in its own slice.

- `SupabaseRepository` builds a `supabase.AsyncClient` synchronously in `_build_client()`
  (the constructor is sync; `acreate_client` only wraps it). Every query awaits
  `.execute()` directly; the `_execute` thread-offload helper is gone.
- **One client per process.** `api/index.py` builds the single module-level `repo`, and
  `ChatService` receives it instead of constructing a second repository. The lifespan
  closes its PostgREST pool through `SupabaseRepository.aclose()`.
- Schema-cache (PGRST205) retries, pagination, RPCs and error propagation are unchanged:
  `PostgRESTAPIError` still reaches the central handler in `api/index.py`.

Tests: the fakes in `test_supabase_repo.py` expose an async `execute()`. Event-based tests
check that a pending read or write lets another coroutine run, `test_load_inputs.py` drives
the real async query serializer over a mocked HTTP transport, and the opt-in DB suites
(`bun run test:db`) exercise the real client against local Supabase.

## Migrated outside the repository layer

- `backend/services/r2.py` uses `aiobotocore` (#554): uploads, downloads and deletes are
  awaited natively instead of holding a worker thread through `run_in_threadpool`. The
  service builds one client per process (rebuilt only if a different event loop asks for
  it) and the FastAPI lifespan closes it through `R2Service.aclose()`.

## Not async-migration targets

- Screenshot vision uses `AsyncOpenAI`, and activity-text extraction uses async HTTP and
  async retries. Their CPU parsing is a separate performance concern, not repository I/O.
- One-shot scripts and local synchronous CLI workflows need not become async for consistency.

## Gate for every slice

1. Inspect the actual client and `.execute()` boundary, not only method declarations.
2. Update async protocols/fakes and all callers in the same PR. Add an integration test
   through the production service/repository and a deterministic pending-I/O concurrency test.
3. Preserve failure mapping, retry budgets, and ambiguous-write behavior; do not introduce
   new concurrent writes or `gather` as part of a mechanical I/O migration.
4. Own and test connection cleanup; never log tokens or service-role credentials.
5. Run repository quality gates and hooks, including UI tests for authentication or
   API contracts used by the UI. Run live DB tests only against explicitly isolated local
   or development infrastructure, never implicitly against hosted credentials.
