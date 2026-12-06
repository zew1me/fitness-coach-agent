"""Cloudflare API client for R2 bucket provisioning and token management."""

import hashlib

import httpx

_CF_BASE = "https://api.cloudflare.com/client/v4"

# Permission group names for bucket-scoped R2 object access.
_R2_READ_PERMISSION = "Workers R2 Storage Bucket Item Read"
_R2_WRITE_PERMISSION = "Workers R2 Storage Bucket Item Write"
_R2_PERMISSION_NAMES = {_R2_WRITE_PERMISSION, _R2_READ_PERMISSION}
# Object access levels for tokens minted by `ensure_named_r2_token`. Read-only tokens are
# what CI and contributors get; write tokens stay on the maintainer's machine.
_R2_ACCESS_PERMISSIONS = {
    "read": {_R2_READ_PERMISSION},
    "write": _R2_PERMISSION_NAMES,
}


class CloudflareClient:
    def __init__(self, api_token: str, account_id: str, dry_run: bool = False) -> None:
        self._account_id = account_id
        self._dry_run = dry_run
        self._http = httpx.Client(
            headers={
                "Authorization": f"Bearer {api_token}",
                "Content-Type": "application/json",
            },
            timeout=30,
        )

    def _get(self, path: str, **kwargs) -> dict:
        r = self._http.get(f"{_CF_BASE}{path}", **kwargs)
        r.raise_for_status()
        return r.json()

    def _post(self, path: str, body: dict) -> dict:
        r = self._http.post(f"{_CF_BASE}{path}", json=body)
        r.raise_for_status()
        return r.json()

    def _put(self, path: str, body: dict) -> dict:
        r = self._http.put(f"{_CF_BASE}{path}", json=body)
        r.raise_for_status()
        return r.json()

    def _delete(self, path: str) -> dict:
        r = self._http.delete(f"{_CF_BASE}{path}")
        r.raise_for_status()
        return r.json()

    def ensure_bucket(self, env: str) -> str:
        """Create the R2 bucket for this env if it doesn't exist. Returns bucket name."""
        return self.ensure_bucket_named(f"fitness-coach-agent-{env}")

    def ensure_bucket_named(self, name: str) -> str:
        """Create the R2 bucket ``name`` if it doesn't exist. Returns the bucket name."""
        acct = self._account_id

        data = self._get(f"/accounts/{acct}/r2/buckets")
        existing = {b["name"] for b in data.get("result", {}).get("buckets", [])}

        if name in existing:
            print(f"  R2 bucket {name!r} already exists.")
        else:
            print(f"  Creating R2 bucket {name!r}…")
            if not self._dry_run:
                self._post(f"/accounts/{acct}/r2/buckets", {"name": name})
                print(f"  Created R2 bucket {name!r}.")
            else:
                print(f"  [dry-run] Would create R2 bucket {name!r}.")

        return name

    def ensure_cors(self, bucket_name: str, allowed_origins: list[str]) -> None:
        """Set CORS rules on the bucket for the given allowed origins.

        Cloudflare's API schema uses lower-cased fields nested under "allowed";
        the dashboard JSON format accepts S3-style field names, but the API
        endpoint rejects that shape.
        """
        rules = [
            {
                "allowed": {
                    "origins": allowed_origins,
                    "methods": ["PUT", "GET", "HEAD"],
                    "headers": ["*"],
                },
                "maxAgeSeconds": 3600,
            }
        ]

        print(f"  Configuring CORS on {bucket_name!r} for: {allowed_origins}")
        if self._dry_run:
            print("  [dry-run] Would set CORS rules.")
            return

        self._put(
            f"/accounts/{self._account_id}/r2/buckets/{bucket_name}/cors",
            {"rules": rules},
        )
        print("  CORS configured.")

    def _get_r2_permission_group_ids(
        self, names: set[str] | frozenset[str] = frozenset(_R2_PERMISSION_NAMES)
    ) -> list[dict]:
        """Fetch R2 permission group IDs from the Cloudflare IAM API.

        Permission group IDs are not hardcoded — they are fetched at runtime
        to avoid depending on values that could change between API versions.
        """
        data = self._get("/user/tokens/permission_groups")
        groups = data.get("result", [])
        matched = [g for g in groups if g.get("name") in names]
        if len({g.get("name") for g in matched}) != len(names):
            available = [g.get("name") for g in groups if "r2" in g.get("name", "").lower()]
            raise RuntimeError(
                f"Could not find R2 permission groups. Available R2 groups: {available}. "
                "Check that your CF_API_TOKEN can create Cloudflare API tokens."
            )
        return [{"id": g["id"]} for g in matched]

    def ensure_r2_token(self, bucket_name: str, env: str, existing_secret: str = "") -> dict:
        """Create a scoped R2 API token for this bucket/env.

        Returns {access_key_id, secret_access_key}. The secret is only available
        at creation time — callers must persist it to the state file immediately.
        If existing_secret is provided (from state file), the existing token is
        verified and the cached secret is returned without creating a new one.
        """
        token_name = f"fitness-coach-agent-{env}"

        # Check if a user token with this name already exists. R2 S3 credentials
        # are backed by Cloudflare API tokens: token id is the access key id,
        # SHA-256(token value) is the secret access key.
        data = self._get("/user/tokens")
        tokens = data.get("result", [])
        existing_token = next((t for t in tokens if t.get("name") == token_name), None)

        if existing_token and existing_secret:
            access_key_id = existing_token.get("id", "")
            print(f"  R2 token {token_name!r} already exists (reusing cached secret).")
            return {"access_key_id": access_key_id, "secret_access_key": existing_secret}

        if existing_token and not existing_secret:
            print(f"  R2 token {token_name!r} exists but no cached secret found.")
            print("  Deleting and recreating so secret can be captured…")
            if not self._dry_run:
                self._delete(f"/user/tokens/{existing_token['id']}")

        if self._dry_run:
            print(f"  [dry-run] Would create R2 token {token_name!r}.")
            return {"access_key_id": "dry-run-key", "secret_access_key": "dry-run-secret"}

        return self._mint_bucket_token(bucket_name, token_name, _R2_PERMISSION_NAMES)

    def _mint_bucket_token(
        self, bucket_name: str, token_name: str, permission_names: set[str]
    ) -> dict:
        """Create a bucket-scoped user token and derive its R2 S3 credentials."""
        acct = self._account_id
        print("  Fetching R2 permission group IDs…")
        permission_groups = self._get_r2_permission_group_ids(frozenset(permission_names))

        print(f"  Creating R2 API token {token_name!r} scoped to {bucket_name!r}…")
        # Bucket resource identifier format required by Cloudflare R2 token API
        bucket_resource = f"com.cloudflare.edge.r2.bucket.{acct}_default_{bucket_name}"
        result = self._post(
            "/user/tokens",
            {
                "name": token_name,
                "policies": [
                    {
                        "effect": "allow",
                        "resources": {bucket_resource: "*"},
                        "permission_groups": permission_groups,
                    }
                ],
            },
        )
        token_data = result.get("result", {})
        access_key_id = token_data.get("id", "")
        token_value = token_data.get("value", "")
        if not access_key_id or not token_value:
            raise RuntimeError(
                "Cloudflare token creation did not return an id and one-time value. "
                "Cannot derive R2 S3 credentials."
            )
        secret_access_key = hashlib.sha256(token_value.encode("utf-8")).hexdigest()
        print(f"  Created R2 token {token_name!r}.")
        return {"access_key_id": access_key_id, "secret_access_key": secret_access_key}

    def ensure_named_r2_token(
        self,
        bucket_name: str,
        token_name: str,
        access: str,
        *,
        cached: dict | None = None,
        rotate: bool = False,
    ) -> dict:
        """Create a bucket-scoped R2 token with ``access`` ("read" or "write").

        Unlike ``ensure_r2_token`` this never deletes a token as a side effect: Cloudflare
        shows a token's secret only once, so a same-named token with no cached secret is an
        error unless ``rotate`` is set. Rotating breaks whatever still uses the old token.
        ``cached`` holds the ``access_key_id`` and ``secret_access_key`` saved when the token
        was created. They are reused only if that id equals the live token's id; after a
        rotation elsewhere the secret no longer authenticates.
        """
        if access not in _R2_ACCESS_PERMISSIONS:
            raise ValueError(f"access must be one of {sorted(_R2_ACCESS_PERMISSIONS)}")
        tokens = self._get("/user/tokens").get("result", [])
        existing_token = next((t for t in tokens if t.get("name") == token_name), None)

        cached = cached or {}
        existing_secret = cached.get("secret_access_key", "")
        if existing_token and existing_secret and not rotate:
            if cached.get("access_key_id", "") != existing_token.get("id"):
                raise RuntimeError(
                    f"R2 token {token_name!r} was replaced since this machine cached its "
                    "secret (the token id changed, probably by --rotate elsewhere), so the "
                    "cached secret no longer matches. Copy the current credentials into "
                    "this checkout's state file, or rerun with --rotate to replace the token."
                )
            print(f"  R2 token {token_name!r} already exists (reusing cached secret).")
            return {
                "access_key_id": existing_token.get("id", ""),
                "secret_access_key": existing_secret,
            }
        if existing_token and not rotate:
            raise RuntimeError(
                f"R2 token {token_name!r} exists but its secret is not cached locally, and "
                "Cloudflare only shows a secret at creation. Rerun with --rotate to replace "
                "it; anything still using the old token loses access."
            )
        if self._dry_run:
            verb = "replace" if existing_token else "create"
            print(f"  [dry-run] Would {verb} R2 token {token_name!r} ({access}).")
            return {"access_key_id": "dry-run-key", "secret_access_key": "dry-run-secret"}
        if existing_token:
            print(f"  Rotating R2 token {token_name!r}: deleting the old token first…")
            self._delete(f"/user/tokens/{existing_token['id']}")
        return self._mint_bucket_token(bucket_name, token_name, _R2_ACCESS_PERMISSIONS[access])

    def ensure_private_bucket(self, bucket_name: str) -> None:
        """Make sure nothing exposes the bucket publicly.

        Disables the managed r2.dev URL if it is on. Custom domains are never removed
        automatically; they fail loudly so a human decides.
        """
        base = f"/accounts/{self._account_id}/r2/buckets/{bucket_name}/domains"
        try:
            managed = self._get(f"{base}/managed").get("result", {}) or {}
        except httpx.HTTPStatusError as exc:
            if self._dry_run and exc.response.status_code == httpx.codes.NOT_FOUND:
                print(f"  [dry-run] Bucket {bucket_name!r} does not exist yet; nothing to check.")
                return
            raise
        if managed.get("enabled"):
            print(f"  Public r2.dev URL is enabled on {bucket_name!r}; disabling it.")
            if self._dry_run:
                print("  [dry-run] Would disable the public dev URL.")
            else:
                self._put(f"{base}/managed", {"enabled": False})
        custom = (self._get(f"{base}/custom").get("result", {}) or {}).get("domains", [])
        if custom:
            names = [d.get("domain") for d in custom]
            raise RuntimeError(
                f"Bucket {bucket_name!r} has custom domains {names}. It must stay private; "
                "remove them in the Cloudflare dashboard, then rerun."
            )
        print(f"  Bucket {bucket_name!r} is private (no public URL, no custom domain).")

    def ensure_public_access(self, bucket_name: str) -> str:
        """Enable the bucket's Cloudflare-managed r2.dev public dev URL and return it.

        Idempotent: enabling an already-enabled bucket just returns the domain.
        The r2.dev URL is rate-limited and intended for non-production traffic;
        attach a custom domain (R2_PUBLIC_BASE_URL_* in .env.bootstrap) for prod.

        Raises if Cloudflare returns no domain, so bootstrap fails loudly rather
        than pushing an empty R2_PUBLIC_BASE_URL to Vercel.
        """
        path = f"/accounts/{self._account_id}/r2/buckets/{bucket_name}/domains/managed"
        if self._dry_run:
            print(f"  [dry-run] Would enable public dev URL on {bucket_name!r}.")
            return ""

        print(f"  Enabling public dev URL on {bucket_name!r}…")
        domain = (self._put(path, {"enabled": True}).get("result", {}) or {}).get("domain", "")
        if not domain:
            # Some API versions omit the domain on the PUT response; read it back.
            domain = (self._get(path).get("result", {}) or {}).get("domain", "")
        if not domain:
            raise RuntimeError(
                f"Enabled public access on {bucket_name!r} but Cloudflare returned no "
                "r2.dev domain. Check the bucket's Public Development URL in the dashboard."
            )
        print(f"  Public dev URL: https://{domain}")
        return f"https://{domain}"

    def endpoint_url(self) -> str:
        return f"https://{self._account_id}.r2.cloudflarestorage.com"

    def close(self) -> None:
        self._http.close()
