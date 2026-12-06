from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fitness_coach_eval_backend import server
from fitness_coach_eval_backend.cli import app
from fitness_coach_eval_backend.server import (
    ServeOptions,
    UnsafeTargetError,
    effective_environ,
    is_loopback_url,
    parse_instant,
    require_local_target,
)
from typer.testing import CliRunner


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:54321", True),
        ("http://localhost:54321", True),
        ("http://[::1]:54321", True),
        ("https://abc.supabase.co", False),
        ("http://10.0.0.5:54321", False),
        ("", False),
        ("not a url", False),
    ],
)
def test_is_loopback_url(url: str, expected: bool) -> None:
    assert is_loopback_url(url) is expected


def test_require_local_target_rejects_hosted_supabase() -> None:
    with pytest.raises(UnsafeTargetError, match="local Supabase"):
        require_local_target({"SUPABASE_URL": "https://abc.supabase.co"})


def test_require_local_target_rejects_production_env() -> None:
    with pytest.raises(UnsafeTargetError, match="production"):
        require_local_target({"SUPABASE_URL": "http://127.0.0.1:54321", "APP_ENV": "production"})


def test_require_local_target_accepts_local_stack() -> None:
    require_local_target(
        {
            "SUPABASE_URL": "http://127.0.0.1:54321",
            "APP_ENV": "development",
            "R2_ENDPOINT_URL": "http://127.0.0.1:9000",
            "R2_PUBLIC_BASE_URL": "http://127.0.0.1:9000/eval-uploads",
        }
    )


def test_require_local_target_rejects_hosted_r2() -> None:
    with pytest.raises(UnsafeTargetError, match="R2_ACCOUNT_ID"):
        require_local_target({"SUPABASE_URL": "http://127.0.0.1:54321", "R2_ACCOUNT_ID": "acct"})
    for key in ("R2_ENDPOINT_URL", "R2_PUBLIC_BASE_URL"):
        with pytest.raises(UnsafeTargetError, match=key):
            require_local_target(
                {
                    "SUPABASE_URL": "http://127.0.0.1:54321",
                    key: "https://bucket.r2.cloudflarestorage.com",
                }
            )


def test_parse_instant_defaults_naive_values_to_utc() -> None:
    assert parse_instant("2026-11-20T09:00:00") == datetime(2026, 11, 20, 9, tzinfo=UTC)
    assert parse_instant("2026-11-20T09:00:00+00:00").tzinfo is not None


def test_serve_moves_clock_before_importing_app(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seen: dict[str, object] = {}

    def fake_run(app_ref: str, **kwargs: object) -> None:
        seen["app"] = app_ref
        seen["today"] = date.today()
        seen.update(kwargs)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(server.uvicorn, "run", fake_run)
    monkeypatch.setenv("SUPABASE_URL", "http://127.0.0.1:54321")
    monkeypatch.setenv("APP_ENV", "development")

    server.serve(
        ServeOptions(
            app_dir=tmp_path,
            host="127.0.0.1",
            port=8123,
            now=datetime(2001, 2, 3, 9, tzinfo=UTC),
        )
    )

    assert seen["app"] == "api.index:app"
    assert seen["today"] == date(2001, 2, 3)
    assert seen["port"] == 8123
    assert seen["app_dir"] == str(tmp_path)
    # The clock is restored once the server returns.
    assert date.today() != date(2001, 2, 3)


def test_serve_checks_dotenv_r2_fallback_and_allows_empty_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text(
        'R2_ACCOUNT_ID="hosted-acct"\nR2_ENDPOINT_URL="https://hosted.r2.cloudflarestorage.com"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SUPABASE_URL", "http://127.0.0.1:54321")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.delenv("R2_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("R2_ENDPOINT_URL", raising=False)

    with pytest.raises(UnsafeTargetError, match="R2_ACCOUNT_ID"):
        server.serve(ServeOptions(app_dir=tmp_path, host="127.0.0.1", port=8123, now=None))

    monkeypatch.setenv("R2_ACCOUNT_ID", "")
    with pytest.raises(UnsafeTargetError, match="R2_ENDPOINT_URL"):
        server.serve(ServeOptions(app_dir=tmp_path, host="127.0.0.1", port=8123, now=None))

    monkeypatch.setenv("R2_ENDPOINT_URL", "http://127.0.0.1:9000")
    merged = effective_environ(
        {
            "SUPABASE_URL": "http://127.0.0.1:54321",
            "R2_ACCOUNT_ID": "",
            "R2_ENDPOINT_URL": "http://127.0.0.1:9000",
        },
        tmp_path,
    )
    require_local_target(merged)


def test_cli_refuses_hosted_supabase(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUPABASE_URL", "https://abc.supabase.co")
    result = CliRunner().invoke(app, ["serve", "--port", "8123"])
    assert result.exit_code == 2
    assert "local Supabase" in result.output
