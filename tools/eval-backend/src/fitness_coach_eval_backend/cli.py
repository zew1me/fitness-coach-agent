"""Typer entry point: ``uv run --package fitness-coach-eval-backend eval-backend serve``."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from fitness_coach_eval_backend.server import ServeOptions, UnsafeTargetError, parse_instant, serve

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.callback()
def _root() -> None:
    """Clock-shifted local backend for the coach eval harness."""


@app.command("serve")
def serve_command(
    port: Annotated[int, typer.Option(help="Loopback port to listen on.")],
    now: Annotated[
        str | None,
        typer.Option(help="ISO-8601 instant the backend clock starts at (ticks from there)."),
    ] = None,
    app_dir: Annotated[
        Path, typer.Option(help="Repository root holding the api/ package.")
    ] = Path(),
) -> None:
    """Serve api.index:app on 127.0.0.1, refusing any non-local Supabase target."""
    try:
        serve(
            ServeOptions(
                app_dir=app_dir.resolve(),
                host="127.0.0.1",
                port=port,
                now=parse_instant(now) if now else None,
            )
        )
    except UnsafeTargetError as exc:
        typer.echo(f"eval-backend: {exc}", err=True)
        raise typer.Exit(code=2) from exc


def main() -> None:
    app()
