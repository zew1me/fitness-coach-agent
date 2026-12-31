"""Provision Web Push VAPID keys and CRON_SECRET for workout reminders (#665) in Vercel.

Standalone, idempotent entry point that authenticates solely through the local `vercel` CLI
(`vercel login` via browser OAuth) and the linked project (`.vercel/project.json`), without
touching Supabase, Cloudflare R2, or unrelated Vercel environment variables.

Usage:
    bun run setup:reminders -- --env both --dry-run
    bun run setup:reminders -- --env both --subject mailto:you@example.com
    bun run setup:reminders -- --env preview
    bun run setup:reminders -- --env prod

Existing VAPID key pairs and CRON_SECRET values in Vercel are preserved by default so
re-running never rotates keys or breaks active browser push subscriptions. Pass
`--rotate-vapid` or `--rotate-cron-secret` only when intentionally rotating credentials.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from dotenv import dotenv_values

from backend.services.web_push import VapidKeys, b64url_encode
from scripts.bootstrap.config import load_vercel_project_metadata
from scripts.bootstrap.vercel_client import (
    SENSITIVE_ENV_KEYS,
    VercelClient,
    verify_vercel_cli_auth,
)

ENV_CHOICES = ("preview", "prod")
VAPID_PUBLIC_KEY_ENV = "WEB_PUSH_VAPID_PUBLIC_KEY"
VAPID_PRIVATE_KEY_ENV = "WEB_PUSH_VAPID_PRIVATE_KEY"
VAPID_SUBJECT_ENV = "WEB_PUSH_VAPID_SUBJECT"
CRON_SECRET_ENV = "CRON_SECRET"

_PRIVATE_KEY_BYTES = 32
_CRON_SECRET_BYTES = 32
_ASCII_SPACE = 0x20
_ASCII_DELETE = 0x7F
_VALIDATION_FALLBACK_SUBJECT = "https://example.invalid"
_LOCK_DIR_ENV = "WORKOUT_REMINDERS_LOCK_DIR"
_LOCK_DIR_MODE = 0o700
_LOCK_FILE_MODE = 0o600
_LOCK_OPEN_FLAGS = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)


class VercelReminderClient(Protocol):
    def existing_env_keys(self, scope: str) -> set[str]: ...

    def create_env_vars(self, target: list[str], vars: dict[str, str]) -> None: ...

    def remove_env_vars(self, target: list[str], keys: list[str]) -> None: ...

    def upsert_env_vars(self, target: list[str], vars: dict[str, str]) -> None: ...


@dataclass(frozen=True)
class ReminderProvisionOptions:
    subject: str = ""
    explicit_subject: bool = False
    rotate_vapid: bool = False
    rotate_cron_secret: bool = False


@dataclass(frozen=True)
class ReminderEnvPlan:
    scope: str
    to_create: dict[str, str]
    to_update: dict[str, str]
    kept: tuple[str, ...]
    rotated_vapid: bool
    rotated_cron_secret: bool

    @property
    def to_upsert(self) -> dict[str, str]:
        return {**self.to_update, **self.to_create}


@dataclass(frozen=True)
class RunOptions:
    subject: str | None = None
    env_file: Path = Path(".env.bootstrap")
    rotate_vapid: bool = False
    rotate_cron_secret: bool = False
    dry_run: bool = False


def vercel_scope_for_env(env: str) -> str:
    if env == "preview":
        return "preview"
    if env == "prod":
        return "production"
    raise ValueError(f"Unknown env {env!r}; expected 'preview' or 'prod'.")


def generate_vapid_keypair() -> tuple[str, str]:
    """Generate a P-256 VAPID `(public_key, private_key)` pair in unpadded base64url."""
    key = ec.generate_private_key(ec.SECP256R1())
    public = b64url_encode(
        key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    )
    private = b64url_encode(key.private_numbers().private_value.to_bytes(_PRIVATE_KEY_BYTES, "big"))
    return public, private


def generate_cron_secret() -> str:
    """Generate a 256-bit hex secret matching `openssl rand -hex 32`."""
    return secrets.token_hex(_CRON_SECRET_BYTES)


def validate_vapid_subject(subject: str) -> str:
    """Validate and normalize a VAPID `mailto:` or `https://` contact identifier."""
    cleaned = subject.strip()
    if not cleaned:
        raise ValueError("WEB_PUSH_VAPID_SUBJECT must not be empty.")
    if any(ord(ch) <= _ASCII_SPACE or ord(ch) == _ASCII_DELETE for ch in cleaned):
        raise ValueError("WEB_PUSH_VAPID_SUBJECT must not contain whitespace or control chars.")
    if cleaned.startswith("mailto:"):
        address = cleaned.removeprefix("mailto:")
        local, sep, domain = address.partition("@")
        if not sep or not local or "@" in domain or "." not in domain:
            raise ValueError(
                "WEB_PUSH_VAPID_SUBJECT mailto: value must look like mailto:ops@example.com."
            )
        if any(not label for label in domain.split(".")):
            raise ValueError("WEB_PUSH_VAPID_SUBJECT mailto: domain must not contain empty labels.")
        return cleaned
    if cleaned.startswith("https://"):
        parsed = urlsplit(cleaned)
        if parsed.scheme == "https" and parsed.hostname:
            return cleaned
        raise ValueError("WEB_PUSH_VAPID_SUBJECT https:// URL must include a hostname.")
    raise ValueError("WEB_PUSH_VAPID_SUBJECT must start with 'mailto:' or 'https://'.")


def _domain_to_https_subject(domain: str) -> str:
    stripped = domain.strip().rstrip("/")
    if not stripped:
        return ""
    candidate = stripped if stripped.startswith("https://") else f"https://{stripped}"
    return validate_vapid_subject(candidate)


def resolve_subject(
    *,
    cli_subject: str | None,
    env_file: Path,
    vercel_domain: str,
) -> tuple[str, bool]:
    """Return `(subject, explicit)` using CLI flag > env file/shell > domain fallback."""
    if cli_subject is not None and cli_subject.strip():
        return validate_vapid_subject(cli_subject), True

    file_values = dotenv_values(env_file) if env_file.exists() else {}

    def pick(key: str) -> str:
        return (file_values.get(key) or os.environ.get(key) or "").strip()

    configured_subject = pick(VAPID_SUBJECT_ENV)
    if configured_subject:
        return validate_vapid_subject(configured_subject), False

    domain = pick("PRODUCTION_DOMAIN") or vercel_domain.strip()
    if domain:
        return _domain_to_https_subject(domain), False

    return "", False


def _plan_vapid_pair(
    scope: str,
    existing_keys: set[str],
    *,
    rotate_vapid: bool,
    validation_subject: str,
) -> tuple[dict[str, str], dict[str, str], list[str], bool]:
    has_pub = VAPID_PUBLIC_KEY_ENV in existing_keys
    has_priv = VAPID_PRIVATE_KEY_ENV in existing_keys
    if has_pub != has_priv and not rotate_vapid:
        present = VAPID_PUBLIC_KEY_ENV if has_pub else VAPID_PRIVATE_KEY_ENV
        missing = VAPID_PRIVATE_KEY_ENV if has_pub else VAPID_PUBLIC_KEY_ENV
        raise RuntimeError(
            f"Incomplete VAPID key pair in Vercel ({scope}): {present} is set but "
            f"{missing} is missing. Re-run with --rotate-vapid to write a matching pair."
        )
    if has_pub and has_priv and not rotate_vapid:
        return {}, {}, [VAPID_PUBLIC_KEY_ENV, VAPID_PRIVATE_KEY_ENV], False

    public_key, private_key = generate_vapid_keypair()
    VapidKeys.from_config(
        public_key=public_key,
        private_key=private_key,
        subject=validation_subject or _VALIDATION_FALLBACK_SUBJECT,
    )
    # Private key is always written create-only: either absent already or explicitly removed
    # before writing during rotation so a partial failure or concurrent write cannot slip by.
    to_create: dict[str, str] = {VAPID_PRIVATE_KEY_ENV: private_key}
    to_update: dict[str, str] = {}
    if has_pub:
        to_update[VAPID_PUBLIC_KEY_ENV] = public_key
    else:
        to_create = {VAPID_PUBLIC_KEY_ENV: public_key, VAPID_PRIVATE_KEY_ENV: private_key}
    return to_create, to_update, [], bool(has_pub or has_priv)


def _plan_subject(
    scope: str,
    existing_keys: set[str],
    options: ReminderProvisionOptions,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    has_subject = VAPID_SUBJECT_ENV in existing_keys
    if has_subject and not options.explicit_subject:
        return {}, {}, [VAPID_SUBJECT_ENV]
    if not options.subject:
        raise RuntimeError(
            f"Could not resolve {VAPID_SUBJECT_ENV} for Vercel ({scope}). "
            "Pass --subject mailto:<address> or --subject https://<domain>."
        )
    validated = validate_vapid_subject(options.subject)
    if has_subject:
        return {}, {VAPID_SUBJECT_ENV: validated}, []
    return {VAPID_SUBJECT_ENV: validated}, {}, []


def plan_reminder_env_updates(
    scope: str,
    existing_keys: set[str],
    options: ReminderProvisionOptions,
) -> ReminderEnvPlan:
    """Determine which reminder env vars to create, update, or keep in Vercel."""
    to_create: dict[str, str] = {}
    to_update: dict[str, str] = {}
    kept: list[str] = []

    subject_create, subject_update, subject_kept = _plan_subject(scope, existing_keys, options)
    subject_value = (
        subject_create.get(VAPID_SUBJECT_ENV)
        or subject_update.get(VAPID_SUBJECT_ENV)
        or options.subject
    )
    vapid_create, vapid_update, vapid_kept, rotated_vapid = _plan_vapid_pair(
        scope,
        existing_keys,
        rotate_vapid=options.rotate_vapid,
        validation_subject=subject_value,
    )
    to_create.update(subject_create)
    to_update.update(vapid_update)
    to_update.update(subject_update)
    kept.extend(vapid_kept)
    kept.extend(subject_kept)

    has_cron = CRON_SECRET_ENV in existing_keys
    rotated_cron_secret = False
    if has_cron and not options.rotate_cron_secret:
        kept.append(CRON_SECRET_ENV)
    elif has_cron:
        to_update[CRON_SECRET_ENV] = generate_cron_secret()
        rotated_cron_secret = True
    else:
        to_create[CRON_SECRET_ENV] = generate_cron_secret()

    # Keep VAPID creates last (so WEB_PUSH_VAPID_PRIVATE_KEY is created last during rotation);
    # a create failure while the private key now exists then unambiguously indicates a race.
    to_create.update(vapid_create)

    return ReminderEnvPlan(
        scope=scope,
        to_create=to_create,
        to_update=to_update,
        kept=tuple(kept),
        rotated_vapid=rotated_vapid,
        rotated_cron_secret=rotated_cron_secret,
    )


def _default_lock_dir() -> Path:
    override = os.environ.get(_LOCK_DIR_ENV, "").strip()
    if override:
        return Path(override)
    cache_home = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(cache_home) if cache_home else Path.home() / ".cache"
    return base / "fitness-coach-agent" / "locks"


def _provision_lock_key(vercel: VercelReminderClient) -> str:
    # Lock project-wide (not per scope) because shared preview+production Vercel env vars
    # are mutated across scopes when splitting or removing targets.
    project_id = getattr(vercel, "project_id", "")
    team_id = getattr(vercel, "team_id", "")
    if project_id:
        return f"vercel:{project_id}:{team_id}"
    return f"client:{id(vercel)}"


def _acquire_file_lock(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_EX)


@contextmanager
def _reminder_provision_lock(
    vercel: VercelReminderClient,
    *,
    lock_dir: Path | None = None,
) -> Iterator[None]:
    """Serialize reminder provisioning and VAPID rotation per Vercel project."""
    directory = lock_dir or _default_lock_dir()
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(_LOCK_DIR_MODE)
    digest = hashlib.sha256(_provision_lock_key(vercel).encode()).hexdigest()[:32]
    lock_path = directory / f"workout-reminders-{digest}.lock"
    fd = os.open(lock_path, _LOCK_OPEN_FLAGS, _LOCK_FILE_MODE)
    try:
        _acquire_file_lock(fd)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _rollback_conflicted_vapid_rotation(
    vercel: VercelReminderClient,
    scope: str,
    create_exc: Exception,
) -> None:
    """Clear WEB_PUSH_VAPID_PUBLIC_KEY if a failed rotation raced with a private-key create.

    Without this cleanup, an overlapping first-time provisioning run on another host could
    leave the rotation's public key paired with the first-time run's private key, which a
    subsequent normal rerun would accept without verifying key agreement.
    """
    try:
        private_now_exists = VAPID_PRIVATE_KEY_ENV in vercel.existing_env_keys(scope)
    except Exception:
        private_now_exists = True
    if not private_now_exists:
        return
    try:
        vercel.remove_env_vars([scope], [VAPID_PUBLIC_KEY_ENV])
    except Exception as cleanup_exc:
        raise RuntimeError(
            f"VAPID rotation for {scope} failed and could not clear {VAPID_PUBLIC_KEY_ENV} "
            f"after a concurrent {VAPID_PRIVATE_KEY_ENV} write ({cleanup_exc}); "
            "re-run with --rotate-vapid."
        ) from create_exc


def provision_reminder_env(
    vercel: VercelReminderClient,
    env: str,
    options: ReminderProvisionOptions,
    *,
    lock_dir: Path | None = None,
) -> ReminderEnvPlan:
    """Provision missing (or explicitly rotated) workout-reminder env vars for one env."""
    scope = vercel_scope_for_env(env)
    with _reminder_provision_lock(vercel, lock_dir=lock_dir):
        existing = vercel.existing_env_keys(scope)
        plan = plan_reminder_env_updates(scope, existing, options)
        if plan.rotated_vapid and VAPID_PRIVATE_KEY_ENV in existing:
            # Remove the old private key before writing the replacement pair so a mid-rotation
            # failure leaves a half-configured pair that normal reruns detect and reject instead
            # of silently treating a mismatched public/private pair as valid.
            vercel.remove_env_vars([scope], [VAPID_PRIVATE_KEY_ENV])
        if plan.to_update:
            vercel.upsert_env_vars([scope], plan.to_update)
        if plan.to_create:
            # Create-only POSTs abort on conflict if another run already created the var after
            # our presence check, preventing silent credential overwrite without rotation flags.
            try:
                vercel.create_env_vars([scope], plan.to_create)
            except Exception as create_exc:
                if plan.rotated_vapid:
                    _rollback_conflicted_vapid_rotation(vercel, scope, create_exc)
                raise
        return plan


def _print_env_plan(env: str, plan: ReminderEnvPlan, *, dry_run: bool) -> None:
    verb = "would set" if dry_run else "configured"
    print(f"\n[{env}] Vercel target: {plan.scope}")
    for key in plan.to_upsert:
        kind = "sensitive" if key in SENSITIVE_ENV_KEYS else "encrypted"
        if key == VAPID_SUBJECT_ENV:
            print(f"  {key:<28}: {verb} ({plan.to_upsert[key]}) [{kind}]")
        else:
            print(f"  {key:<28}: {verb} [{kind}]")
    for key in plan.kept:
        print(f"  {key:<28}: kept existing")
    if plan.rotated_vapid:
        print(
            f"  Warning: VAPID keys were rotated for {plan.scope} — redeploy so the new keys "
            "take effect; once live, existing browser push subscriptions must re-save "
            "reminder settings to resubscribe."
        )
    if plan.rotated_cron_secret:
        print(
            f"  Note: CRON_SECRET was rotated for {plan.scope} — redeploy before the next "
            "scheduled run."
        )


def _fetch_fallback_domain(vercel: VercelClient) -> str:
    try:
        return vercel.get_production_domain()
    except Exception as exc:
        print(f"  Warning: could not fetch Vercel domain for default VAPID subject: {exc}")
        return ""


def run(envs: list[str], options: RunOptions) -> list[ReminderEnvPlan]:
    if options.dry_run:
        print("=== DRY RUN — no changes will be made ===\n")

    identity = verify_vercel_cli_auth()
    print(f"Vercel CLI: {identity}")
    project_id, team_id = load_vercel_project_metadata()
    team_label = team_id or "(personal)"
    print(f"Vercel project: {project_id} (team: {team_label})")

    vercel = VercelClient(project_id, team_id, dry_run=options.dry_run)
    plans: list[ReminderEnvPlan] = []
    try:
        subject, explicit_subject = resolve_subject(
            cli_subject=options.subject,
            env_file=options.env_file,
            vercel_domain="",
        )
        if not subject:
            subject, explicit_subject = resolve_subject(
                cli_subject=options.subject,
                env_file=options.env_file,
                vercel_domain=_fetch_fallback_domain(vercel),
            )
        prov_options = ReminderProvisionOptions(
            subject=subject,
            explicit_subject=explicit_subject,
            rotate_vapid=options.rotate_vapid,
            rotate_cron_secret=options.rotate_cron_secret,
        )
        for env in envs:
            plan = provision_reminder_env(vercel, env, prov_options)
            _print_env_plan(env, plan, dry_run=options.dry_run)
            plans.append(plan)
    finally:
        vercel.close()

    print("\nPrivate keys and CRON_SECRET are written directly to Vercel as sensitive vars and")
    print("are never printed to stdout.")
    print("\nNext steps:")
    print("  • Confirm vars with: vercel env ls")
    print(
        "  • Redeploy affected environment(s) so deployments capture the new VAPID keys and "
        "CRON_SECRET."
    )
    print("  • Verify schedule after prod deploy: vercel schedules inspect workout-reminders")
    print("  • Test a preview branch: vercel schedules invoke workout-reminders --git-branch <br>")
    return plans


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Provision Web Push VAPID keys and CRON_SECRET for workout reminders in Vercel."
    )
    parser.add_argument(
        "--env",
        required=True,
        choices=[*ENV_CHOICES, "both"],
        help="Target Vercel environment(s): preview, prod, or both (separate keys per env).",
    )
    parser.add_argument(
        "--subject",
        default=None,
        help=(
            "VAPID contact URL (mailto:<address> or https://<domain>). Defaults to "
            "WEB_PUSH_VAPID_SUBJECT in .env.bootstrap or https://<production-domain>."
        ),
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env.bootstrap"),
        help="Optional dotenv file checked for WEB_PUSH_VAPID_SUBJECT / PRODUCTION_DOMAIN.",
    )
    parser.add_argument(
        "--rotate-vapid",
        action="store_true",
        help=(
            "Replace existing WEB_PUSH_VAPID_PUBLIC_KEY and WEB_PUSH_VAPID_PRIVATE_KEY in "
            "Vercel (redeploy afterward; once live, existing browser push subscriptions in "
            "that environment must re-save reminder settings)."
        ),
    )
    parser.add_argument(
        "--rotate-cron-secret",
        action="store_true",
        help="Replace existing CRON_SECRET in Vercel (redeploy afterward).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show planned creates, updates, and skips without modifying Vercel.",
    )
    args = parser.parse_args()
    envs = list(ENV_CHOICES) if args.env == "both" else [args.env]
    try:
        run(
            envs,
            RunOptions(
                subject=args.subject,
                env_file=args.env_file,
                rotate_vapid=args.rotate_vapid,
                rotate_cron_secret=args.rotate_cron_secret,
                dry_run=args.dry_run,
            ),
        )
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
