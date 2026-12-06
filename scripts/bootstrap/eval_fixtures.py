"""Provision the private eval fixture store (issue #612).

Creates two private R2 buckets for real athlete fixtures that must stay out of the public
repo, and mints bucket-scoped tokens for each:

    coach-eval-fixtures-stable      what evals normally run against
    coach-eval-fixtures-candidate   where dataset changes are tried first

Each bucket gets a read-only token and a write token. Evals never target preview or
production, and these bucket names deliberately avoid those environment names. This is a
separate entry point from `scripts.bootstrap.main`, so it never touches Supabase or Vercel
or re-mints the chat-upload tokens.

Usage:
    uv run python -m scripts.bootstrap.eval_fixtures --track both
    uv run python -m scripts.bootstrap.eval_fixtures --track candidate --dry-run
    uv run python -m scripts.bootstrap.eval_fixtures --track candidate --rotate

Cloudflare shows a token secret only once, so secrets are saved to
`scripts/bootstrap/.state.eval-fixtures-{track}.json` (gitignored; override the directory
with BOOTSTRAP_STATE_DIR) before anything else can fail.
"""

import argparse
import os
import sys
from pathlib import Path

from dotenv import dotenv_values

from scripts.bootstrap.cloudflare_client import CloudflareClient
from scripts.bootstrap.state import (
    ensure_state_dir,
    load_state,
    save_state,
    write_private_file,
)

TRACKS = ("stable", "candidate")
ACCESS_LEVELS = ("write", "read")
_MASK_CHARS = 4


def bucket_name(track: str) -> str:
    return f"coach-eval-fixtures-{track}"


def token_name(track: str, access: str) -> str:
    return f"coach-eval-fixtures-{track}-{access}"


def state_env(track: str) -> str:
    """The `env` key under which `scripts.bootstrap.state` stores this track's secrets."""
    return f"eval-fixtures-{track}"


def env_updates(account_id: str, track: str, state: dict) -> dict[str, str]:
    """Variables the `eval:private` tool reads, for one track.

    They are named `PRIVATE_FIXTURES_*`, never `EVAL_*`: the eval harness loads every
    `EVAL_*` key from its env file into the eval process, and these credentials must not
    reach one.
    """
    prefix = f"PRIVATE_FIXTURES_R2_{track.upper()}"
    updates = {
        "PRIVATE_FIXTURES_R2_ACCOUNT_ID": account_id,
        f"{prefix}_BUCKET": bucket_name(track),
    }
    for access in ACCESS_LEVELS:
        key_id = state.get(f"{access}_access_key_id", "")
        secret = state.get(f"{access}_secret_access_key", "")
        if key_id and secret:
            updates[f"{prefix}_{access.upper()}_ACCESS_KEY_ID"] = key_id
            updates[f"{prefix}_{access.upper()}_SECRET_ACCESS_KEY"] = secret
    return updates


def _assigned_key(line: str) -> str | None:
    """The variable a dotenv line assigns, or None for comments, blanks and other lines."""
    stripped = line.strip()
    if stripped.startswith("#") or "=" not in stripped:
        return None
    key = stripped.split("=", 1)[0].strip()
    return key.removeprefix("export ").strip()


def write_env_file(path: Path, updates: dict[str, str]) -> None:
    """Merge `updates` into a dotenv file, keeping unrelated lines, with mode 0600.

    Every existing assignment of an updated key is replaced by one line at the position of
    the first, because the reader takes the last assignment of a repeated key.
    """
    lines = path.read_text().splitlines() if path.exists() else []
    remaining = dict(updates)
    merged = []
    for line in lines:
        key = _assigned_key(line)
        if key not in updates:
            merged.append(line)
        elif key in remaining:
            merged.append(f"{key}={remaining.pop(key)}")
    merged.extend(f"{key}={value}" for key, value in remaining.items())
    write_private_file(path, "\n".join(merged) + "\n")


def _mask(value: str) -> str:
    if len(value) <= _MASK_CHARS:
        return "****"
    return f"{'*' * (len(value) - _MASK_CHARS)}{value[-_MASK_CHARS:]}"


def load_cloudflare_settings(env_file: Path) -> tuple[str, str]:
    """Return (api_token, account_id) from the env file, falling back to the shell."""
    file_values = dotenv_values(env_file) if env_file.exists() else {}

    def pick(key: str) -> str:
        return (file_values.get(key) or os.environ.get(key) or "").strip()

    token, account = pick("CF_API_TOKEN"), pick("CF_ACCOUNT_ID")
    if not token or not account:
        raise RuntimeError(
            f"CF_API_TOKEN and CF_ACCOUNT_ID are required (looked in {env_file}). The token "
            "must be a user API token with Workers R2 Storage:Edit and API Tokens:Edit; see "
            "BOOTSTRAP.md."
        )
    return token, account


def provision_track(
    cf: CloudflareClient, track: str, *, rotate: bool, dry_run: bool
) -> dict[str, str]:
    """Create the bucket and both tokens for one track. Returns the saved state."""
    print(f"\nTrack {track!r}")
    if not dry_run:
        ensure_state_dir()
    state = load_state(state_env(track))
    bucket = cf.ensure_bucket_named(bucket_name(track))
    cf.ensure_private_bucket(bucket)
    for access in ACCESS_LEVELS:
        creds = cf.ensure_named_r2_token(
            bucket,
            token_name(track, access),
            access,
            cached={
                "access_key_id": state.get(f"{access}_access_key_id", ""),
                "secret_access_key": state.get(f"{access}_secret_access_key", ""),
            },
            rotate=rotate,
        )
        state[f"{access}_access_key_id"] = creds["access_key_id"]
        state[f"{access}_secret_access_key"] = creds["secret_access_key"]
        # Persist right away: the secret cannot be fetched again if a later step fails.
        if not dry_run:
            save_state(state_env(track), state)
    return state


def run(
    tracks: list[str],
    *,
    env_file: Path,
    write_env_to: Path | None,
    rotate: bool,
    dry_run: bool,
) -> None:
    if dry_run:
        print("=== DRY RUN: no changes will be made ===")
    api_token, account_id = load_cloudflare_settings(env_file)
    cf = CloudflareClient(api_token, account_id, dry_run=dry_run)
    try:
        for track in tracks:
            state = provision_track(cf, track, rotate=rotate, dry_run=dry_run)
            if write_env_to and not dry_run:
                write_env_file(write_env_to, env_updates(account_id, track, state))
            print(f"  bucket           : {bucket_name(track)}")
            for access in ACCESS_LEVELS:
                print(
                    f"  {access:<5} access key : {_mask(state.get(f'{access}_access_key_id', ''))}"
                )
    finally:
        cf.close()
    print("\nSecrets are in the bootstrap state files; they are never printed.")
    if write_env_to and not dry_run:
        print(f"Wrote PRIVATE_FIXTURES_* values to {write_env_to} (mode 600).")
    print("Next: `bun run eval:private -- push --track both` to load fixtures.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision the private eval fixture buckets.")
    parser.add_argument("--track", required=True, choices=[*TRACKS, "both"])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--rotate",
        action="store_true",
        help=(
            "replace BOTH the read and write token of every selected track, even when their "
            "secrets are cached; every holder of an old credential loses access (use --track "
            "to limit the scope)"
        ),
    )
    parser.add_argument("--env-file", type=Path, default=Path(".env.bootstrap"))
    parser.add_argument(
        "--write-env-file",
        type=Path,
        default=None,
        help="merge the PRIVATE_FIXTURES_* values the eval:private tool reads into this file",
    )
    args = parser.parse_args()
    tracks = list(TRACKS) if args.track == "both" else [args.track]
    try:
        run(
            tracks,
            env_file=args.env_file,
            write_env_to=args.write_env_file,
            rotate=args.rotate,
            dry_run=args.dry_run,
        )
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
