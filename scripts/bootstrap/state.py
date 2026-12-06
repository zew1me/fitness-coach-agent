"""Persistent state for bootstrap secrets that can only be captured once.

Stored in scripts/bootstrap/.state.{env}.json (gitignored).
"""

import json
import os
import secrets
import tempfile
from pathlib import Path


def _state_path(env: str) -> Path:
    # BOOTSTRAP_STATE_DIR lets a linked worktree keep the one-time secrets in a durable
    # checkout instead of a directory that is deleted with the worktree.
    state_dir = os.environ.get("BOOTSTRAP_STATE_DIR", "scripts/bootstrap")
    return Path(state_dir) / f".state.{env}.json"


def ensure_state_dir() -> Path:
    """Create the state directory if needed and confirm it is writable.

    Call this before minting anything whose secret is shown only once: a token created
    when its secret cannot be stored has to be replaced.
    """
    state_dir = _state_path("probe").parent
    state_dir.mkdir(parents=True, exist_ok=True)
    if not os.access(state_dir, os.W_OK | os.X_OK):
        raise PermissionError(f"bootstrap state directory {state_dir} is not writable")
    return state_dir


def load_state(env: str) -> dict:
    path = _state_path(env)
    if path.exists():
        return json.loads(path.read_text())
    return {}


def write_private_file(path: Path, text: str) -> None:
    """Write `text` to `path` so it is never readable by anyone but the owner.

    The content goes to a temp file created 0600 in the same directory, then replaces
    `path` atomically. Writing to `path` and chmod-ing afterwards would leave the secrets
    readable at the umask's mode in between, or keep an existing permissive mode.
    """
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        Path(temp_name).replace(path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def save_state(env: str, state: dict) -> None:
    # Owner-only: the file contains production secrets.
    write_private_file(_state_path(env), json.dumps(state, indent=2))


def get_or_generate_jwt_secret(env: str, state: dict) -> str:
    """Return a stable JWT secret, generating and persisting one if absent."""
    if state.get("app_jwt_secret"):
        return state["app_jwt_secret"]
    secret = secrets.token_hex(32)
    state["app_jwt_secret"] = secret
    return secret
