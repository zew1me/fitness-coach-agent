"""Start the FastAPI backend on a shifted clock, for local eval runs only.

The eval harness (``evals/``) gives each scenario a fixed "today". The backend reads the clock in
dozens of places (``date.today()``, ``datetime.now(UTC)``), so rather than threading a clock seam
through application code, this wrapper moves the whole process's wall clock with time-machine and
then serves the unmodified ``api.index:app``. The clock *ticks* from the scenario instant, so lease
TTLs, token expiry and retry back-off still behave; only the date the backend believes it is moves.

``time.monotonic`` is deliberately left alone by time-machine, so asyncio scheduling is unaffected.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlparse

import time_machine
import uvicorn

_LOOPBACK_HOSTNAMES = frozenset({"localhost"})


class UnsafeTargetError(RuntimeError):
    """Raised when the backend would point at anything other than a local Supabase stack."""


@dataclass(frozen=True)
class ServeOptions:
    app_dir: Path
    host: str
    port: int
    now: datetime | None


def is_loopback_url(url: str) -> bool:
    hostname = urlparse(url).hostname
    if not hostname:
        return False
    if hostname in _LOOPBACK_HOSTNAMES:
        return True
    try:
        return ip_address(hostname).is_loopback
    except ValueError:
        return False


def _read_dotenv(path: Path) -> dict[str, str]:
    """Read key=value entries from a dotenv file if it exists."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, val = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        val = val.strip()
        if len(val) > 1 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        values[key] = val
    return values


def effective_environ(environ: Mapping[str, str], *dotenv_dirs: Path) -> dict[str, str]:
    """Merge local ``.env`` files under ``environ`` matching pydantic-settings precedence."""
    merged: dict[str, str] = {}
    seen: set[Path] = set()
    for directory in dotenv_dirs:
        dotenv_path = directory / ".env"
        resolved = dotenv_path.resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        merged.update(_read_dotenv(dotenv_path))
    merged.update(environ)
    return merged


def require_local_target(environ: Mapping[str, str]) -> None:
    """Refuse to start unless every data target is a loopback address.

    Evals call a real model and write fixtures; preview and production are never eval targets
    (#610 decision 9), so a stray hosted ``SUPABASE_URL`` or R2 configuration must stop the
    run before any write.
    """
    supabase_url = environ.get("SUPABASE_URL", "")
    if not is_loopback_url(supabase_url):
        raise UnsafeTargetError(
            "SUPABASE_URL must point at local Supabase (127.0.0.1/localhost), "
            f"got {supabase_url!r}."
        )
    if environ.get("APP_ENV", "") == "production":
        raise UnsafeTargetError("APP_ENV=production is never an eval target.")
    if environ.get("R2_ACCOUNT_ID", "").strip():
        raise UnsafeTargetError(
            "R2_ACCOUNT_ID is never an eval target; use a loopback R2_ENDPOINT_URL."
        )
    for key in ("R2_ENDPOINT_URL", "R2_PUBLIC_BASE_URL"):
        value = environ.get(key, "").strip()
        if value and not is_loopback_url(value):
            raise UnsafeTargetError(
                f"{key} must point at a loopback URL (127.0.0.1/localhost), got {value!r}."
            )


def parse_instant(value: str) -> datetime:
    """Parse an ISO-8601 instant; a naive value is taken as UTC."""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def serve(options: ServeOptions) -> None:
    require_local_target(effective_environ(os.environ, options.app_dir, Path.cwd()))
    traveller = time_machine.travel(options.now, tick=True) if options.now else None
    if traveller is not None:
        traveller.start()
    try:
        # The import string (not an imported app object) defers loading api.index until after the
        # clock moved, so module-level clock reads see the scenario date too.
        uvicorn.run(
            "api.index:app",
            app_dir=str(options.app_dir),
            host=options.host,
            port=options.port,
            log_level="warning",
        )
    finally:
        if traveller is not None:
            traveller.stop()
