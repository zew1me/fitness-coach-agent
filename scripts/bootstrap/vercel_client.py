"""Vercel API client backed by the `vercel api` CLI subcommand.

Uses the local `vercel` CLI's stored authentication (from `vercel login`)
instead of a bearer token. The CLI must be installed and logged in.
"""

import json
import os
import signal
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

# Environment variable keys that contain secrets and must be marked sensitive.
# Sensitive vars are write-only in the Vercel dashboard (values are never shown).
SENSITIVE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "APP_JWT_SECRET",
        "CRON_SECRET",
        "SUPABASE_SERVICE_ROLE_KEY",
        "OPENAI_API_KEY",
        "TAVILY_API_KEY",
        "INTERVALS_CLIENT_SECRET",
        "INTERVALS_TOKEN_ENCRYPTION_SECRET",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "SENTRY_DSN",
        "SENTRY_AUTH_TOKEN",
        "WEB_PUSH_VAPID_PRIVATE_KEY",
    }
)


def _vercel_cli_env() -> dict[str, str]:
    """Environment for `vercel` CLI subprocesses with update prompts disabled."""
    return {**os.environ, "NO_UPDATE_NOTIFIER": "1"}


def verify_vercel_cli_auth() -> str:
    """Confirm the local `vercel` CLI is installed and authenticated.

    Returns a short identity description (never a token), or raises RuntimeError
    instructing the operator to install or run `vercel login`.
    """
    try:
        result = subprocess.run(
            ["vercel", "whoami", "--non-interactive"],
            capture_output=True,
            text=True,
            check=False,
            env=_vercel_cli_env(),
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Vercel CLI (`vercel`) is not installed. Install it and run `vercel login`."
        ) from exc

    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        suffix = f" ({detail})" if detail else ""
        raise RuntimeError(
            "Vercel CLI is not authenticated. Run `vercel login` to sign in via "
            f"OAuth in your browser, then retry.{suffix}"
        )

    lines = [
        line.strip().lstrip("> ").strip()
        for line in result.stdout.splitlines()
        if line.strip() and not line.strip().startswith("Vercel CLI ")
    ]
    return " | ".join(lines) if lines else "authenticated"


@dataclass(frozen=True)
class _ExistingEnvMatch:
    env_id: str
    targets: tuple[str, ...]


@dataclass(frozen=True)
class _EnvVarWrite:
    key: str
    value: str
    scope: str
    var_type: str


@contextmanager
def _defer_termination_signals() -> Iterator[None]:
    """Defer SIGINT/SIGTERM across a multi-step env split when running on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    received: list[int] = []
    previous: dict[signal.Signals, Any] = {}

    def _record(signum: int, _frame: Any) -> None:
        received.append(signum)

    for sig in (signal.SIGINT, signal.SIGTERM):
        previous[sig] = signal.getsignal(sig)
        signal.signal(sig, _record)

    completed = False
    try:
        yield
        completed = True
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if completed and received:
        signal.raise_signal(received[-1])


class VercelClient:
    def __init__(self, project_id: str, team_id: str, dry_run: bool = False) -> None:
        self._project_id = project_id
        self._team_id = team_id
        self._dry_run = dry_run

    @property
    def project_id(self) -> str:
        return self._project_id

    @property
    def team_id(self) -> str:
        return self._team_id

    def _scoped_path(self, path: str) -> str:
        if not self._team_id:
            return path
        sep = "&" if "?" in path else "?"
        return f"{path}{sep}teamId={self._team_id}"

    def _api(self, method: str, path: str, body: dict | None = None) -> dict:
        cmd = [
            "vercel",
            "api",
            self._scoped_path(path),
            "--method",
            method,
            "--raw",
            "--non-interactive",
        ]
        if method == "DELETE":
            cmd.append("--dangerously-skip-permissions")
        if body is not None:
            cmd.extend(["--input", "-"])
        result = subprocess.run(
            cmd,
            input=json.dumps(body) if body is not None else None,
            capture_output=True,
            text=True,
            check=False,
            env=_vercel_cli_env(),
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"vercel api {method} {path} failed (exit {result.returncode}): "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )
        out = result.stdout.strip()
        return json.loads(out) if out else {}

    def get_production_domain(self) -> str:
        """Return the canonical production domain for this project.

        Prefers a non-vercel.app custom domain; falls back to the vercel.app alias.
        """
        data = self._api("GET", f"/v10/projects/{self._project_id}")
        aliases: list[str] = [str(a.get("domain", "")) for a in data.get("alias", [])]
        custom = [a for a in aliases if a and ".vercel.app" not in a]
        if custom:
            return min(custom, key=lambda d: len(d))
        vercel_aliases = [a for a in aliases if ".vercel.app" in a]
        if vercel_aliases:
            return min(vercel_aliases, key=lambda d: len(d))
        return ""

    def _env_vars(self) -> list[dict]:
        return self._api("GET", f"/v10/projects/{self._project_id}/env").get("envs", [])

    def existing_env_keys(self, scope: str) -> set[str]:
        """Return project-wide env var keys currently configured for `scope`."""
        return {
            str(ev["key"])
            for ev in self._env_vars()
            if not ev.get("gitBranch") and ev.get("key") and scope in ev.get("target", [])
        }

    def _remove_matching_var(self, ev: dict, target: list[str]) -> str | None:
        env_targets = ev.get("target", [])
        matching_scope = next((scope for scope in target if scope in env_targets), None)
        if matching_scope is None:
            return None
        remaining_targets = [t for t in env_targets if t not in target]
        if self._dry_run:
            action = "update" if remaining_targets else "delete"
            print(f"  [dry-run] Would {action} {ev.get('key')} ({matching_scope})")
            return None
        if remaining_targets:
            self._api(
                "PATCH",
                f"/v10/projects/{self._project_id}/env/{ev['id']}",
                {"target": remaining_targets},
            )
            return "updated"
        self._api("DELETE", f"/v10/projects/{self._project_id}/env/{ev['id']}")
        return "deleted"

    def remove_env_vars(self, target: list[str], keys: list[str]) -> None:
        """Delete project-wide environment variables matching the given target scopes and keys."""
        deleted = 0
        updated = 0

        for ev in self._env_vars():
            if ev.get("gitBranch") or ev.get("key") not in keys:
                continue
            outcome = self._remove_matching_var(ev, target)
            if outcome == "deleted":
                deleted += 1
            elif outcome == "updated":
                updated += 1

        if deleted or updated:
            print(f"  Vercel env vars: {deleted} deleted, {updated} updated ({target}).")

    def _split_and_create_env_var(
        self,
        write: _EnvVarWrite,
        match: _ExistingEnvMatch,
        remaining: list[str],
    ) -> None:
        """Detach `write.scope` from a shared env var and create a scope-only replacement.

        Vercel enforces `(key, target)` uniqueness and exposes no single-request split API,
        so detaching `write.scope` via PATCH must precede creating the replacement via POST.
        Termination signals are deferred across the two requests and any exception (including
        BaseException such as KeyboardInterrupt) restores the original targets. After an
        uncatchable SIGKILL mid-split, verify `vercel env ls` and re-run bootstrap before
        redeploying.
        """
        with _defer_termination_signals():
            try:
                self._api(
                    "PATCH",
                    f"/v10/projects/{self._project_id}/env/{match.env_id}",
                    {"target": remaining},
                )
                self._api(
                    "POST",
                    f"/v10/projects/{self._project_id}/env",
                    {
                        "key": write.key,
                        "value": write.value,
                        "target": [write.scope],
                        "type": write.var_type,
                    },
                )
            except BaseException as split_exc:
                try:
                    self._api(
                        "PATCH",
                        f"/v10/projects/{self._project_id}/env/{match.env_id}",
                        {"target": list(match.targets)},
                    )
                except Exception as restore_exc:
                    raise RuntimeError(
                        f"Failed to split env var {write.key} ({write.scope}) and "
                        f"failed to restore original targets {list(match.targets)} on "
                        f"{match.env_id}: {restore_exc}"
                    ) from split_exc
                raise

    def _upsert_one_scope(
        self,
        write: _EnvVarWrite,
        match: _ExistingEnvMatch | None,
    ) -> str:
        """Create, update, or split one project-wide env var for a single scope."""
        if match is None:
            if self._dry_run:
                print(f"  [dry-run] Would create {write.key} ({write.scope}) [{write.var_type}]")
            else:
                self._api(
                    "POST",
                    f"/v10/projects/{self._project_id}/env",
                    {
                        "key": write.key,
                        "value": write.value,
                        "target": [write.scope],
                        "type": write.var_type,
                    },
                )
            return "created"

        remaining = [t for t in match.targets if t != write.scope]
        if remaining:
            # Preserve other target environments (e.g. a shared preview+production var)
            # instead of dropping them by PATCHing target=[scope].
            if self._dry_run:
                print(
                    f"  [dry-run] Would split {write.key} ({write.scope}) from {remaining} "
                    f"and create [{write.var_type}]"
                )
            else:
                self._split_and_create_env_var(write, match, remaining)
            return "created"

        if self._dry_run:
            print(f"  [dry-run] Would update {write.key} ({write.scope}) [{write.var_type}]")
        else:
            self._api(
                "PATCH",
                f"/v10/projects/{self._project_id}/env/{match.env_id}",
                {"value": write.value, "target": [write.scope], "type": write.var_type},
            )
        return "updated"

    def create_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
        """Create new project-wide env vars without updating existing ones.

        Sends direct ``POST`` requests so a concurrent creation for the same ``(key, target)``
        fails with a conflict instead of silently overwriting credentials.
        """
        created = 0
        for key, value in vars.items():
            var_type = "sensitive" if key in SENSITIVE_ENV_KEYS else "encrypted"
            for scope in target:
                if self._dry_run:
                    print(f"  [dry-run] Would create {key} ({scope}) [{var_type}]")
                else:
                    self._api(
                        "POST",
                        f"/v10/projects/{self._project_id}/env",
                        {"key": key, "value": value, "target": [scope], "type": var_type},
                    )
                created += 1

        print(f"  Vercel env vars: {created} created ({target}).")

    def upsert_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
        """Create or update Vercel environment variables for the given target scopes.

        target should be ["preview"] or ["production"].
        Idempotent: fetches existing vars and PATCHes single-target vars in place (or splits
        multi-target vars to preserve other scopes) rather than creating duplicates.
        Keys listed in SENSITIVE_ENV_KEYS are stored as type "sensitive" so their values
        are write-only in the Vercel dashboard.
        """
        existing_lookup: dict[tuple[str, str], _ExistingEnvMatch] = {}
        for ev in self._env_vars():
            if ev.get("gitBranch"):
                continue
            targets = tuple(str(t) for t in ev.get("target", []))
            for t in targets:
                existing_lookup[(str(ev["key"]), t)] = _ExistingEnvMatch(
                    env_id=str(ev["id"]),
                    targets=targets,
                )

        created = 0
        updated = 0

        for key, value in vars.items():
            var_type = "sensitive" if key in SENSITIVE_ENV_KEYS else "encrypted"
            for scope in target:
                outcome = self._upsert_one_scope(
                    _EnvVarWrite(key=key, value=value, scope=scope, var_type=var_type),
                    existing_lookup.get((key, scope)),
                )
                if outcome == "created":
                    created += 1
                else:
                    updated += 1

        print(f"  Vercel env vars: {created} created, {updated} updated ({target}).")

    def close(self) -> None:
        pass
