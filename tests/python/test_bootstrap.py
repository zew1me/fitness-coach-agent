import json
import signal
from html import unescape
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from scripts.bootstrap import config as bootstrap_config
from scripts.bootstrap import main as bootstrap_main
from scripts.bootstrap import supabase_client
from scripts.bootstrap.cloudflare_client import CloudflareClient
from scripts.bootstrap.config import BootstrapSettings
from scripts.bootstrap.supabase_client import SupabaseClient
from scripts.bootstrap.vercel_client import VercelClient, verify_vercel_cli_auth


def test_apply_migrations_links_project_then_pushes_with_password(monkeypatch, tmp_path) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "0001_schema.sql").write_text("select 1;")
    monkeypatch.setattr(supabase_client, "_MIGRATIONS_DIR", migrations_dir)

    calls: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(supabase_client.subprocess, "run", fake_run)

    client = SupabaseClient("token", "org")
    client.apply_migrations("project-ref", "db-secret")
    client.close()

    assert calls == [
        [
            "supabase",
            "link",
            "--project-ref",
            "project-ref",
            "--password",
            "db-secret",
            "--yes",
        ],
        ["supabase", "db", "push", "--password", "db-secret", "--yes"],
    ]
    assert "--project-ref" not in calls[1]


def test_supabase_api_unauthorized_mentions_access_token() -> None:
    class FakeHTTP:
        def get(self, _url: str) -> httpx.Response:
            request = httpx.Request("GET", "https://api.supabase.com/v1/projects/ref")
            return httpx.Response(401, request=request)

        def configure_auth_settings(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    client = SupabaseClient("bad-token", "org")
    client._http = FakeHTTP()

    with pytest.raises(RuntimeError, match="SUPABASE_ACCESS_TOKEN"):
        client._get("/projects/ref")


def test_get_api_keys_can_use_supabase_cli(monkeypatch) -> None:
    def fake_run(command: list[str], **_kwargs):
        assert command == [
            "supabase",
            "projects",
            "api-keys",
            "--project-ref",
            "project-ref",
            "--output",
            "json",
        ]
        return SimpleNamespace(
            returncode=0,
            stdout=(
                '[{"name":"anon","api_key":"anon-key"},'
                '{"name":"service_role","api_key":"service-key"}]'
            ),
        )

    monkeypatch.setattr(supabase_client.subprocess, "run", fake_run)

    client = SupabaseClient("", "")
    keys = client.get_api_keys("project-ref", use_cli=True)
    client.close()

    assert keys == {
        "url": "https://project-ref.supabase.co",
        "anon_key": "anon-key",
        "service_role_key": "service-key",
    }


def test_supabase_cli_subprocesses_receive_access_token_in_env(monkeypatch, tmp_path) -> None:
    # The Supabase CLI authenticates via SUPABASE_ACCESS_TOKEN. The bootstrap
    # script must forward its own PAT to the CLI subprocess; otherwise the CLI
    # falls back to the operator's shell env, which may have no/stale token.
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "0001_schema.sql").write_text("select 1;")
    monkeypatch.setattr(supabase_client, "_MIGRATIONS_DIR", migrations_dir)
    monkeypatch.delenv("SUPABASE_ACCESS_TOKEN", raising=False)

    captured_envs: list[dict[str, str]] = []

    def fake_run(_command: list[str], **kwargs):
        captured_envs.append(kwargs.get("env") or {})
        return SimpleNamespace(returncode=0, stdout="[]")

    monkeypatch.setattr(supabase_client.subprocess, "run", fake_run)

    client = SupabaseClient("sbp_test_token", "org")
    client._get_api_keys_from_cli("project-ref")
    client.apply_migrations("project-ref", "db-pw")
    client.close()

    assert len(captured_envs) == 3
    for env in captured_envs:
        assert env.get("SUPABASE_ACCESS_TOKEN") == "sbp_test_token"


def test_supabase_cli_env_falls_back_when_token_blank(monkeypatch) -> None:
    # When the bootstrap PAT is blank, do not stomp on an existing shell token —
    # the operator may rely on `supabase login` / shell-exported token.
    monkeypatch.setenv("SUPABASE_ACCESS_TOKEN", "shell-token")

    client = SupabaseClient("", "")
    env = client._cli_env()
    client.close()

    assert env["SUPABASE_ACCESS_TOKEN"] == "shell-token"


def test_bootstrap_settings_env_file_overrides_shell_env(monkeypatch, tmp_path) -> None:
    # A stale SUPABASE_ACCESS_TOKEN in the shell must not silently mask the
    # value in .env.bootstrap. This is the bug that caused production OTP setup
    # to PATCH the Supabase Management API with the wrong token and 401.
    env_file = tmp_path / ".env.bootstrap"
    env_file.write_text(
        "SUPABASE_ACCESS_TOKEN=sbp_from_file\n"
        "CF_API_TOKEN=cf-required\n"
        "CF_ACCOUNT_ID=acct-required\n"
        "OPENAI_API_KEY=openai-required\n"
        "TAVILY_API_KEY=tavily-required\n"
    )
    monkeypatch.setenv("SUPABASE_ACCESS_TOKEN", "stale_from_shell")

    # pydantic-settings accepts _env_file and reads required fields from it at
    # runtime; the type checker sees neither through the generated __init__.
    settings = BootstrapSettings(_env_file=str(env_file))  # type: ignore[call-arg]

    assert settings.supabase_access_token == "sbp_from_file"


def test_warns_when_shell_supabase_token_conflicts_with_env_file(
    monkeypatch, tmp_path, capsys
) -> None:
    env_file = tmp_path / ".env.bootstrap"
    env_file.write_text("SUPABASE_ACCESS_TOKEN=file-secret\n")
    monkeypatch.setenv("SUPABASE_ACCESS_TOKEN", "shell-secret")

    bootstrap_config.warn_about_supabase_token_source(env_file=env_file)

    warning = capsys.readouterr().err
    assert "conflicts" in warning
    assert ".env.bootstrap" in warning
    assert "unset SUPABASE_ACCESS_TOKEN" in warning
    assert "file-secret" not in warning
    assert "shell-secret" not in warning


def test_warns_when_supabase_token_is_shell_only(monkeypatch, tmp_path, capsys) -> None:
    env_file = tmp_path / ".env.bootstrap"
    env_file.write_text("SUPABASE_ACCESS_TOKEN=\n")
    monkeypatch.setenv("SUPABASE_ACCESS_TOKEN", "shell-secret")

    bootstrap_config.warn_about_supabase_token_source(env_file=env_file)

    warning = capsys.readouterr().err
    assert "shell-exported SUPABASE_ACCESS_TOKEN" in warning
    assert "move it to .env.bootstrap" in warning
    assert "shell-secret" not in warning


@pytest.mark.parametrize("shell_token", [None, "file-secret"])
def test_does_not_warn_for_safe_supabase_token_sources(
    monkeypatch, tmp_path, capsys, shell_token
) -> None:
    env_file = tmp_path / ".env.bootstrap"
    env_file.write_text("SUPABASE_ACCESS_TOKEN=file-secret\n")
    if shell_token is None:
        monkeypatch.delenv("SUPABASE_ACCESS_TOKEN", raising=False)
    else:
        monkeypatch.setenv("SUPABASE_ACCESS_TOKEN", shell_token)

    bootstrap_config.warn_about_supabase_token_source(env_file=env_file)

    assert capsys.readouterr().err == ""


def test_run_warns_about_token_source_before_external_operations(monkeypatch) -> None:
    events: list[str] = []

    monkeypatch.setattr(
        bootstrap_main,
        "load_settings",
        lambda: (_settings(), "vercel-project", "vercel-team"),
    )
    monkeypatch.setattr(bootstrap_main, "load_state", lambda _env: {})
    monkeypatch.setattr(
        bootstrap_main,
        "warn_about_supabase_token_source",
        lambda: events.append("preflight"),
        raising=False,
    )

    class ExternalOperationReachedError(Exception):
        pass

    def stop_at_first_external_operation(*_args, **_kwargs):
        events.append("external")
        raise ExternalOperationReachedError

    monkeypatch.setattr(bootstrap_main, "verify_vercel_cli_auth", stop_at_first_external_operation)
    monkeypatch.setattr(bootstrap_main, "_fetch_vercel_domain", stop_at_first_external_operation)

    with pytest.raises(ExternalOperationReachedError):
        bootstrap_main.run("prod", skip_migrations=False, dry_run=False)

    assert events == ["preflight", "external"]


def test_setup_supabase_saves_new_db_password_before_migration_failure(monkeypatch) -> None:
    saved_states: list[dict] = []

    class FakeSupabaseClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def ensure_project(self, _env: str, project_ref: str = "") -> tuple[str, str]:
            assert project_ref == ""
            return "new-ref", "generated-password"

        def get_api_keys(self, ref: str, use_cli: bool = False) -> dict:
            assert ref == "new-ref"
            assert use_cli is False
            return {
                "url": "https://new-ref.supabase.co",
                "anon_key": "anon",
                "service_role_key": "svc",
            }

        def apply_migrations(self, ref: str, db_password: str) -> None:
            assert ref == "new-ref"
            assert db_password == "generated-password"
            raise RuntimeError("migration failed")

        def configure_auth_settings(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(bootstrap_main, "SupabaseClient", FakeSupabaseClient)
    monkeypatch.setattr(
        bootstrap_main,
        "save_state",
        lambda env, state: saved_states.append({"env": env, **state}),
    )

    settings = _settings()
    state: dict = {}

    with pytest.raises(RuntimeError, match="migration failed"):
        bootstrap_main._setup_supabase(settings, "preview", state, False, False)

    assert saved_states == [
        {
            "env": "preview",
            "supabase_project_ref": "new-ref",
            "supabase_db_password": "generated-password",
        }
    ]


def test_setup_supabase_requires_db_password_for_existing_project(monkeypatch) -> None:
    class FakeSupabaseClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def ensure_project(self, _env: str, project_ref: str = "") -> tuple[str, None]:
            assert project_ref == "existing-ref"
            return "existing-ref", None

        def get_api_keys(self, ref: str, use_cli: bool = False) -> dict:
            assert ref == "existing-ref"
            assert use_cli is True
            return {
                "url": "https://existing-ref.supabase.co",
                "anon_key": "anon",
                "service_role_key": "svc",
            }

        def apply_migrations(self, _ref: str, _db_password: str) -> None:
            raise AssertionError("apply_migrations should not be called without a DB password")

        def configure_auth_settings(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(bootstrap_main, "SupabaseClient", FakeSupabaseClient)

    settings = _settings(supabase_project_ref_preview="existing-ref")

    with pytest.raises(RuntimeError, match="SUPABASE_DB_PASSWORD_PREVIEW"):
        bootstrap_main._setup_supabase(settings, "preview", {}, False, False)


def test_setup_supabase_uses_configured_keys_for_existing_project(monkeypatch) -> None:
    applied: list[tuple[str, str]] = []

    class FakeSupabaseClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def ensure_project(self, _env: str, project_ref: str = "") -> tuple[str, None]:
            return project_ref, None

        def get_api_keys(self, _ref: str, use_cli: bool = False) -> dict:
            raise AssertionError("dashboard-provided keys should skip CLI key lookup")

        def apply_migrations(self, ref: str, db_password: str) -> None:
            applied.append((ref, db_password))

        def configure_auth_settings(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(bootstrap_main, "SupabaseClient", FakeSupabaseClient)

    settings = _settings(
        supabase_project_ref_preview="existing-ref",
        supabase_db_password_preview="db-password",
        supabase_url_preview="https://existing-ref.supabase.co",
        supabase_anon_key_preview="anon",
        supabase_service_role_key_preview="service-role",
    )

    supabase = bootstrap_main._setup_supabase(settings, "preview", {}, False, False)

    assert supabase == {
        "ref": "existing-ref",
        "url": "https://existing-ref.supabase.co",
        "anon_key": "anon",
        "service_role_key": "service-role",
    }
    assert applied == [("existing-ref", "db-password")]


def test_setup_supabase_rejects_partial_configured_keys() -> None:
    settings = _settings(
        supabase_project_ref_preview="existing-ref",
        supabase_url_preview="https://existing-ref.supabase.co",
    )

    with pytest.raises(RuntimeError, match="Incomplete Supabase API key configuration"):
        bootstrap_main._configured_supabase_keys(settings, "preview", "existing-ref")


def test_setup_supabase_uses_state_db_password_for_existing_project(monkeypatch) -> None:
    applied: list[tuple[str, str]] = []

    class FakeSupabaseClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def ensure_project(self, _env: str, project_ref: str = "") -> tuple[str, None]:
            assert project_ref == "existing-ref"
            return "existing-ref", None

        def get_api_keys(self, ref: str, use_cli: bool = False) -> dict:
            assert ref == "existing-ref"
            assert use_cli is True
            return {
                "url": "https://existing-ref.supabase.co",
                "anon_key": "anon",
                "service_role_key": "svc",
            }

        def apply_migrations(self, ref: str, db_password: str) -> None:
            applied.append((ref, db_password))

        def configure_auth_settings(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(bootstrap_main, "SupabaseClient", FakeSupabaseClient)

    settings = _settings(
        supabase_project_ref_preview="existing-ref",
        supabase_db_password_preview="env-password",
    )
    state = {"supabase_db_password": "state-password"}

    bootstrap_main._setup_supabase(settings, "preview", state, False, False)

    assert applied == [("existing-ref", "state-password")]


def test_setup_r2_creates_bucket_then_requests_runtime_credentials(monkeypatch) -> None:
    calls: list[str] = []

    class FakeCloudflareClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def ensure_bucket(self, env: str) -> str:
            calls.append(f"ensure_bucket:{env}")
            return "fitness-coach-agent-preview"

        def ensure_cors(self, *_args, **_kwargs) -> None:
            raise AssertionError("bootstrap should not configure R2 CORS")

        def ensure_r2_token(self, bucket_name: str, env: str, **_kwargs) -> dict:
            calls.append(f"ensure_r2_token:{bucket_name}:{env}")
            return {"access_key_id": "minted-id", "secret_access_key": "minted-secret"}

        def ensure_public_access(self, bucket_name: str) -> str:
            calls.append(f"ensure_public_access:{bucket_name}")
            return "https://pub-test.r2.dev"

        def endpoint_url(self) -> str:
            return "https://account-id.r2.cloudflarestorage.com"

        def close(self) -> None:
            calls.append("close")

    monkeypatch.setattr(bootstrap_main, "CloudflareClient", FakeCloudflareClient)

    result = bootstrap_main._setup_r2(_settings(), "preview", {}, False)

    assert result["access_key_id"] == "minted-id"
    assert result["secret_access_key"] == "minted-secret"
    assert result["public_base_url"] == "https://pub-test.r2.dev"
    assert calls == [
        "ensure_bucket:preview",
        "ensure_r2_token:fitness-coach-agent-preview:preview",
        "ensure_public_access:fitness-coach-agent-preview",
        "close",
    ]


def test_setup_r2_uses_configured_credentials_without_creating_token(monkeypatch) -> None:
    calls: list[str] = []

    class FakeCloudflareClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def ensure_bucket(self, env: str) -> str:
            calls.append(f"ensure_bucket:{env}")
            return "fitness-coach-agent-preview"

        def ensure_r2_token(self, *_args, **_kwargs) -> dict:
            raise AssertionError("dashboard-provided credentials should skip token creation")

        def ensure_public_access(self, bucket_name: str) -> str:
            calls.append(f"ensure_public_access:{bucket_name}")
            return "https://pub-test.r2.dev"

        def endpoint_url(self) -> str:
            return "https://account-id.r2.cloudflarestorage.com"

        def close(self) -> None:
            calls.append("close")

    monkeypatch.setattr(bootstrap_main, "CloudflareClient", FakeCloudflareClient)

    r2 = bootstrap_main._setup_r2(
        _settings(
            r2_access_key_id_preview="configured-access",
            r2_secret_access_key_preview="configured-secret",
        ),
        "preview",
        {},
        False,
    )

    assert calls == [
        "ensure_bucket:preview",
        "ensure_public_access:fitness-coach-agent-preview",
        "close",
    ]
    assert r2 == {
        "bucket_name": "fitness-coach-agent-preview",
        "access_key_id": "configured-access",
        "secret_access_key": "configured-secret",
        "public_base_url": "https://pub-test.r2.dev",
        "endpoint_url": "https://account-id.r2.cloudflarestorage.com",
    }


def test_setup_r2_rejects_partial_configured_credentials() -> None:
    with pytest.raises(RuntimeError, match="Incomplete R2 credential configuration"):
        bootstrap_main._configured_r2_credentials(
            _settings(r2_access_key_id_preview="configured-access"),
            "preview",
        )


def test_cloudflare_r2_token_uses_user_token_api_and_hashes_token_value() -> None:
    calls: list[tuple[str, str, dict | None]] = []

    class FakeHTTP:
        def get(self, url: str, **_kwargs) -> httpx.Response:
            calls.append(("GET", url, None))
            request = httpx.Request("GET", url)
            if url.endswith("/user/tokens"):
                return httpx.Response(200, json={"result": []}, request=request)
            if url.endswith("/user/tokens/permission_groups"):
                return httpx.Response(
                    200,
                    json={
                        "result": [
                            {
                                "id": "write-group",
                                "name": "Workers R2 Storage Bucket Item Write",
                            },
                            {
                                "id": "read-group",
                                "name": "Workers R2 Storage Bucket Item Read",
                            },
                        ]
                    },
                    request=request,
                )
            raise AssertionError(f"unexpected GET {url}")

        def post(self, url: str, json: dict) -> httpx.Response:
            calls.append(("POST", url, json))
            request = httpx.Request("POST", url)
            assert url.endswith("/user/tokens")
            return httpx.Response(
                200,
                json={"result": {"id": "access-key-id", "value": "plain-token-value"}},
                request=request,
            )

        def configure_auth_settings(self, *_args, **_kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    client = CloudflareClient("token", "account-id")
    client._http = FakeHTTP()

    creds = client.ensure_r2_token("bucket-name", "preview")
    client.close()

    assert creds == {
        "access_key_id": "access-key-id",
        "secret_access_key": ("c80226c1c8a33783f2e85578e53b8e77b9334cf9dc68cab45968af4eba4bf259"),
    }
    assert calls == [
        ("GET", "https://api.cloudflare.com/client/v4/user/tokens", None),
        (
            "GET",
            "https://api.cloudflare.com/client/v4/user/tokens/permission_groups",
            None,
        ),
        (
            "POST",
            "https://api.cloudflare.com/client/v4/user/tokens",
            {
                "name": "fitness-coach-agent-preview",
                "policies": [
                    {
                        "effect": "allow",
                        "resources": {
                            "com.cloudflare.edge.r2.bucket.account-id_default_bucket-name": "*"
                        },
                        "permission_groups": [
                            {"id": "write-group"},
                            {"id": "read-group"},
                        ],
                    }
                ],
            },
        ),
    ]


def test_ensure_public_access_enables_managed_domain_and_returns_url() -> None:
    calls: list[tuple[str, str, dict | None]] = []

    class FakeHTTP:
        def put(self, url: str, json: dict) -> httpx.Response:
            calls.append(("PUT", url, json))
            request = httpx.Request("PUT", url)
            return httpx.Response(
                200,
                json={"result": {"domain": "pub-abc123.r2.dev", "enabled": True}},
                request=request,
            )

        def close(self) -> None:
            pass

    client = CloudflareClient("token", "account-id")
    client._http = FakeHTTP()

    url = client.ensure_public_access("fitness-coach-agent-preview")
    client.close()

    assert url == "https://pub-abc123.r2.dev"
    assert calls == [
        (
            "PUT",
            "https://api.cloudflare.com/client/v4/accounts/account-id/r2/buckets/"
            "fitness-coach-agent-preview/domains/managed",
            {"enabled": True},
        ),
    ]


def test_ensure_public_access_fallback_get_when_put_returns_no_domain() -> None:
    calls: list[tuple[str, str, dict | None]] = []

    class FakeHTTP:
        def put(self, url: str, json: dict) -> httpx.Response:
            calls.append(("PUT", url, json))
            request = httpx.Request("PUT", url)
            # PUT succeeds but omits domain field (only returns enabled)
            return httpx.Response(200, json={"result": {"enabled": True}}, request=request)

        def get(self, url: str, **_kwargs) -> httpx.Response:
            calls.append(("GET", url, None))
            request = httpx.Request("GET", url)
            # GET returns both enabled and domain
            return httpx.Response(
                200,
                json={"result": {"domain": "pub-fallback.r2.dev", "enabled": True}},
                request=request,
            )

        def close(self) -> None:
            pass

    client = CloudflareClient("token", "account-id")
    client._http = FakeHTTP()

    url = client.ensure_public_access("fitness-coach-agent-preview")
    client.close()

    assert url == "https://pub-fallback.r2.dev"
    assert calls == [
        (
            "PUT",
            "https://api.cloudflare.com/client/v4/accounts/account-id/r2/buckets/"
            "fitness-coach-agent-preview/domains/managed",
            {"enabled": True},
        ),
        (
            "GET",
            "https://api.cloudflare.com/client/v4/accounts/account-id/r2/buckets/"
            "fitness-coach-agent-preview/domains/managed",
            None,
        ),
    ]


def test_ensure_public_access_raises_when_no_domain_returned() -> None:
    class FakeHTTP:
        def put(self, url: str, json: dict) -> httpx.Response:
            request = httpx.Request("PUT", url)
            return httpx.Response(200, json={"result": {"enabled": True}}, request=request)

        def get(self, url: str, **_kwargs) -> httpx.Response:
            request = httpx.Request("GET", url)
            return httpx.Response(200, json={"result": {"enabled": True}}, request=request)

        def close(self) -> None:
            pass

    client = CloudflareClient("token", "account-id")
    client._http = FakeHTTP()

    with pytest.raises(RuntimeError, match="returned no"):
        client.ensure_public_access("fitness-coach-agent-preview")
    client.close()


def test_vercel_remove_env_vars_deletes_matching_preview_key(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    fake_run = _make_fake_vercel_run(
        calls,
        {
            ("GET", "/v10/projects/project-id/env?teamId=team-id"): {
                "envs": [
                    {"id": "env-preview", "key": "APP_BASE_URL", "target": ["preview"]},
                    {
                        "id": "env-branch",
                        "key": "APP_BASE_URL",
                        "target": ["preview"],
                        "gitBranch": "feature-branch",
                    },
                    {"id": "env-prod", "key": "APP_BASE_URL", "target": ["production"]},
                ]
            },
            ("DELETE", "/v10/projects/project-id/env/env-preview?teamId=team-id"): {},
        },
    )
    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    client.remove_env_vars(["preview"], ["APP_BASE_URL"])
    client.close()

    assert calls == [
        ("GET", "/v10/projects/project-id/env?teamId=team-id"),
        ("DELETE", "/v10/projects/project-id/env/env-preview?teamId=team-id"),
    ]


def test_vercel_remove_env_vars_dry_run_only_reports(monkeypatch, capsys) -> None:
    calls: list[tuple[str, str]] = []
    fake_run = _make_fake_vercel_run(
        calls,
        {
            ("GET", "/v10/projects/project-id/env?teamId=team-id"): {
                "envs": [
                    {"id": "env-preview", "key": "APP_BASE_URL", "target": ["preview"]},
                ]
            },
        },
    )
    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id", dry_run=True)
    client.remove_env_vars(["preview"], ["APP_BASE_URL"])
    client.close()

    delete_calls = [c for c in calls if c[0] == "DELETE"]
    assert delete_calls == []
    assert "Would delete APP_BASE_URL (preview)" in capsys.readouterr().out


def test_vercel_remove_env_vars_preserves_other_targets(monkeypatch) -> None:
    calls: list[tuple[str, str, dict | None]] = []
    fake_run = _make_fake_vercel_run(
        calls,
        {
            ("GET", "/v10/projects/project-id/env?teamId=team-id"): {
                "envs": [
                    {
                        "id": "env-shared",
                        "key": "APP_BASE_URL",
                        "target": ["preview", "production"],
                    },
                ]
            },
            ("PATCH", "/v10/projects/project-id/env/env-shared?teamId=team-id"): {},
        },
        capture_body=True,
    )
    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    client.remove_env_vars(["preview"], ["APP_BASE_URL"])
    client.close()

    assert calls == [
        ("GET", "/v10/projects/project-id/env?teamId=team-id", None),
        (
            "PATCH",
            "/v10/projects/project-id/env/env-shared?teamId=team-id",
            {"target": ["production"]},
        ),
    ]


def test_vercel_upsert_marks_intervals_secrets_sensitive(monkeypatch) -> None:
    calls: list[tuple[str, str, dict | None]] = []
    fake_run = _make_fake_vercel_run(
        calls,
        {
            ("GET", "/v10/projects/project-id/env?teamId=team-id"): {"envs": []},
            ("POST", "/v10/projects/project-id/env?teamId=team-id"): {},
        },
        capture_body=True,
    )
    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    client.upsert_env_vars(
        ["production"],
        {
            "INTERVALS_CLIENT_ID": "client-123",
            "INTERVALS_CLIENT_SECRET": "secret-123",
            "INTERVALS_TOKEN_ENCRYPTION_SECRET": "token-key-123",
        },
    )
    client.close()

    assert calls == [
        ("GET", "/v10/projects/project-id/env?teamId=team-id", None),
        (
            "POST",
            "/v10/projects/project-id/env?teamId=team-id",
            {
                "key": "INTERVALS_CLIENT_ID",
                "target": ["production"],
                "type": "encrypted",
                "value": "client-123",
            },
        ),
        (
            "POST",
            "/v10/projects/project-id/env?teamId=team-id",
            {
                "key": "INTERVALS_CLIENT_SECRET",
                "target": ["production"],
                "type": "sensitive",
                "value": "secret-123",
            },
        ),
        (
            "POST",
            "/v10/projects/project-id/env?teamId=team-id",
            {
                "key": "INTERVALS_TOKEN_ENCRYPTION_SECRET",
                "target": ["production"],
                "type": "sensitive",
                "value": "token-key-123",
            },
        ),
    ]


def test_vercel_upsert_marks_reminder_secrets_sensitive_and_keeps_public_keys_readable(
    monkeypatch,
) -> None:
    calls: list[tuple[str, str, dict | None]] = []
    fake_run = _make_fake_vercel_run(
        calls,
        {
            ("GET", "/v10/projects/project-id/env?teamId=team-id"): {"envs": []},
            ("POST", "/v10/projects/project-id/env?teamId=team-id"): {},
        },
        capture_body=True,
    )
    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    client.upsert_env_vars(
        ["production"],
        {
            "WEB_PUSH_VAPID_PUBLIC_KEY": "pub-key",
            "WEB_PUSH_VAPID_PRIVATE_KEY": "priv-key",
            "WEB_PUSH_VAPID_SUBJECT": "mailto:ops@example.com",
            "CRON_SECRET": "cron-secret",
        },
    )
    client.close()

    by_key = {body["key"]: body["type"] for method, _, body in calls if method == "POST" and body}
    assert by_key == {
        "WEB_PUSH_VAPID_PUBLIC_KEY": "encrypted",
        "WEB_PUSH_VAPID_PRIVATE_KEY": "sensitive",
        "WEB_PUSH_VAPID_SUBJECT": "encrypted",
        "CRON_SECRET": "sensitive",
    }


def test_vercel_create_env_vars_posts_directly_without_patching(monkeypatch) -> None:
    calls: list[tuple[str, str, dict | None]] = []
    fake_run = _make_fake_vercel_run(
        calls,
        {("POST", "/v10/projects/project-id/env?teamId=team-id"): {}},
        capture_body=True,
    )
    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    client.create_env_vars(
        ["production"],
        {
            "WEB_PUSH_VAPID_PUBLIC_KEY": "pub-key",
            "WEB_PUSH_VAPID_PRIVATE_KEY": "priv-key",
        },
    )
    client.close()

    assert calls == [
        (
            "POST",
            "/v10/projects/project-id/env?teamId=team-id",
            {
                "key": "WEB_PUSH_VAPID_PUBLIC_KEY",
                "target": ["production"],
                "type": "encrypted",
                "value": "pub-key",
            },
        ),
        (
            "POST",
            "/v10/projects/project-id/env?teamId=team-id",
            {
                "key": "WEB_PUSH_VAPID_PRIVATE_KEY",
                "target": ["production"],
                "type": "sensitive",
                "value": "priv-key",
            },
        ),
    ]


def test_vercel_create_env_vars_aborts_on_conflict_instead_of_overwriting(monkeypatch) -> None:
    methods: list[str] = []

    def fake_run(cmd: list[str], **_kwargs):
        method = cmd[cmd.index("--method") + 1]
        methods.append(method)
        return SimpleNamespace(returncode=1, stdout="", stderr="ENV_ALREADY_EXISTS")

    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    with pytest.raises(RuntimeError, match="ENV_ALREADY_EXISTS"):
        client.create_env_vars(["production"], {"CRON_SECRET": "new-secret"})
    client.close()

    assert methods == ["POST"]


def test_vercel_upsert_splits_multi_target_env_var_instead_of_clobbering_other_scopes(
    monkeypatch,
) -> None:
    calls: list[tuple[str, str, dict | None]] = []
    fake_run = _make_fake_vercel_run(
        calls,
        {
            ("GET", "/v10/projects/project-id/env?teamId=team-id"): {
                "envs": [
                    {
                        "id": "env-shared",
                        "key": "WEB_PUSH_VAPID_SUBJECT",
                        "target": ["preview", "production"],
                    }
                ]
            },
            ("PATCH", "/v10/projects/project-id/env/env-shared?teamId=team-id"): {},
            ("POST", "/v10/projects/project-id/env?teamId=team-id"): {},
        },
        capture_body=True,
    )
    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    client.upsert_env_vars(["preview"], {"WEB_PUSH_VAPID_SUBJECT": "mailto:preview@example.com"})
    client.close()

    assert calls == [
        ("GET", "/v10/projects/project-id/env?teamId=team-id", None),
        (
            "PATCH",
            "/v10/projects/project-id/env/env-shared?teamId=team-id",
            {"target": ["production"]},
        ),
        (
            "POST",
            "/v10/projects/project-id/env?teamId=team-id",
            {
                "key": "WEB_PUSH_VAPID_SUBJECT",
                "target": ["preview"],
                "type": "encrypted",
                "value": "mailto:preview@example.com",
            },
        ),
    ]


def test_vercel_upsert_split_restores_original_targets_when_post_fails(monkeypatch) -> None:
    calls: list[tuple[str, str, dict | None]] = []

    def fake_run(cmd: list[str], **kwargs):
        path = cmd[2]
        method = cmd[cmd.index("--method") + 1]
        raw_input = kwargs.get("input")
        body = json.loads(raw_input) if raw_input else None
        calls.append((method, path, body))
        if method == "GET":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "envs": [
                            {
                                "id": "env-shared",
                                "key": "WEB_PUSH_VAPID_SUBJECT",
                                "target": ["preview", "production"],
                            }
                        ]
                    }
                ),
                stderr="",
            )
        if method == "POST":
            return SimpleNamespace(returncode=1, stdout="", stderr="500 upstream error")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    with pytest.raises(RuntimeError, match="500 upstream error"):
        client.upsert_env_vars(
            ["preview"], {"WEB_PUSH_VAPID_SUBJECT": "mailto:preview@example.com"}
        )
    client.close()

    assert calls == [
        ("GET", "/v10/projects/project-id/env?teamId=team-id", None),
        (
            "PATCH",
            "/v10/projects/project-id/env/env-shared?teamId=team-id",
            {"target": ["production"]},
        ),
        (
            "POST",
            "/v10/projects/project-id/env?teamId=team-id",
            {
                "key": "WEB_PUSH_VAPID_SUBJECT",
                "target": ["preview"],
                "type": "encrypted",
                "value": "mailto:preview@example.com",
            },
        ),
        (
            "PATCH",
            "/v10/projects/project-id/env/env-shared?teamId=team-id",
            {"target": ["preview", "production"]},
        ),
    ]


def test_vercel_upsert_split_restores_targets_after_ambiguous_patch_failure(monkeypatch) -> None:
    calls: list[tuple[str, dict | None]] = []

    def fake_run(cmd: list[str], **kwargs):
        method = cmd[cmd.index("--method") + 1]
        raw_input = kwargs.get("input")
        body = json.loads(raw_input) if raw_input else None
        calls.append((method, body))
        if method == "GET":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "envs": [
                            {
                                "id": "env-shared",
                                "key": "WEB_PUSH_VAPID_SUBJECT",
                                "target": ["preview", "production"],
                            }
                        ]
                    }
                ),
                stderr="",
            )
        if len(calls) == 2:
            return SimpleNamespace(returncode=1, stdout="", stderr="lost response")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)
    client = VercelClient("project-id", "team-id")
    with pytest.raises(RuntimeError, match="lost response"):
        client.upsert_env_vars(["preview"], {"WEB_PUSH_VAPID_SUBJECT": "mailto:a@example.com"})
    client.close()
    assert calls == [
        ("GET", None),
        ("PATCH", {"target": ["production"]}),
        ("PATCH", {"target": ["preview", "production"]}),
    ]


def test_vercel_upsert_split_restores_original_targets_on_keyboard_interrupt(monkeypatch) -> None:
    calls: list[tuple[str, str, dict | None]] = []

    def fake_run(cmd: list[str], **kwargs):
        path = cmd[2]
        method = cmd[cmd.index("--method") + 1]
        raw_input = kwargs.get("input")
        body = json.loads(raw_input) if raw_input else None
        calls.append((method, path, body))
        if method == "GET":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "envs": [
                            {
                                "id": "env-shared",
                                "key": "APP_JWT_SECRET",
                                "target": ["preview", "production"],
                            }
                        ]
                    }
                ),
                stderr="",
            )
        if method == "POST":
            raise KeyboardInterrupt
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    with pytest.raises(KeyboardInterrupt):
        client.upsert_env_vars(["preview"], {"APP_JWT_SECRET": "new-preview-jwt"})
    client.close()

    assert calls == [
        ("GET", "/v10/projects/project-id/env?teamId=team-id", None),
        (
            "PATCH",
            "/v10/projects/project-id/env/env-shared?teamId=team-id",
            {"target": ["production"]},
        ),
        (
            "POST",
            "/v10/projects/project-id/env?teamId=team-id",
            {
                "key": "APP_JWT_SECRET",
                "target": ["preview"],
                "type": "sensitive",
                "value": "new-preview-jwt",
            },
        ),
        (
            "PATCH",
            "/v10/projects/project-id/env/env-shared?teamId=team-id",
            {"target": ["preview", "production"]},
        ),
    ]


def test_vercel_upsert_split_defers_termination_signal_until_split_completes(monkeypatch) -> None:
    events: list[str] = []

    def fake_run(cmd: list[str], **_kwargs):
        method = cmd[cmd.index("--method") + 1]
        events.append(method)
        if method == "GET":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "envs": [
                            {
                                "id": "env-shared",
                                "key": "APP_JWT_SECRET",
                                "target": ["preview", "production"],
                            }
                        ]
                    }
                ),
                stderr="",
            )
        if method == "PATCH":
            signal.raise_signal(signal.SIGTERM)
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)
    previous_handler = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda _sig, _frame: events.append("SIGTERM"))
    try:
        client = VercelClient("project-id", "team-id")
        client.upsert_env_vars(["preview"], {"APP_JWT_SECRET": "new-preview-jwt"})
        client.close()
    finally:
        signal.signal(signal.SIGTERM, previous_handler)

    # SIGTERM arrived during PATCH but must only run after POST completes the split.
    assert events == ["GET", "PATCH", "POST", "SIGTERM"]


def test_vercel_existing_env_keys_ignores_branch_specific_vars(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    fake_run = _make_fake_vercel_run(
        calls,
        {
            ("GET", "/v10/projects/project-id/env?teamId=team-id"): {
                "envs": [
                    {"id": "1", "key": "CRON_SECRET", "target": ["preview"]},
                    {
                        "id": "2",
                        "key": "WEB_PUSH_VAPID_PUBLIC_KEY",
                        "target": ["preview"],
                        "gitBranch": "feature-branch",
                    },
                    {"id": "3", "key": "WEB_PUSH_VAPID_SUBJECT", "target": ["production"]},
                ]
            }
        },
    )
    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    client = VercelClient("project-id", "team-id")
    assert client.existing_env_keys("preview") == {"CRON_SECRET"}
    assert client.existing_env_keys("production") == {"WEB_PUSH_VAPID_SUBJECT"}
    client.close()


def test_verify_vercel_cli_auth_returns_identity_and_uses_non_interactive(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env") or {}
        return SimpleNamespace(
            returncode=0,
            stdout="Vercel CLI 59.0.0\n> Logged in as zew1me\n> Active team: team-a\n",
            stderr="",
        )

    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", fake_run)

    identity = verify_vercel_cli_auth()
    assert identity == "Logged in as zew1me | Active team: team-a"
    assert captured["cmd"] == ["vercel", "whoami", "--non-interactive"]
    assert captured["env"].get("NO_UPDATE_NOTIFIER") == "1"


def test_verify_vercel_cli_auth_guides_unauthenticated_operator_to_vercel_login(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "scripts.bootstrap.vercel_client.subprocess.run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="Error: Not logged in"),
    )

    with pytest.raises(RuntimeError, match="vercel login"):
        verify_vercel_cli_auth()


def test_verify_vercel_cli_auth_reports_missing_cli(monkeypatch) -> None:
    def raise_missing(*_args, **_kwargs):
        raise FileNotFoundError("vercel")

    monkeypatch.setattr("scripts.bootstrap.vercel_client.subprocess.run", raise_missing)

    with pytest.raises(RuntimeError, match="not installed"):
        verify_vercel_cli_auth()


def test_load_vercel_project_metadata_normalizes_json_nulls(monkeypatch) -> None:
    monkeypatch.setattr(
        bootstrap_config,
        "_read_vercel_project_json",
        lambda: {"projectId": None, "orgId": None},
    )
    with pytest.raises(RuntimeError, match="projectId"):
        bootstrap_config.load_vercel_project_metadata()

    monkeypatch.setattr(
        bootstrap_config,
        "_read_vercel_project_json",
        lambda: {"projectId": " proj-1 ", "orgId": None},
    )
    assert bootstrap_config.load_vercel_project_metadata() == ("proj-1", "")


def test_sync_vercel_env_vars_removes_preview_app_base_url_before_upsert() -> None:
    calls: list[tuple[str, list[str], dict | list[str]]] = []

    class FakeVercel:
        def remove_env_vars(self, target: list[str], keys: list[str]) -> None:
            calls.append(("remove", target, keys))

        def upsert_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
            calls.append(("upsert", target, vars))

    bootstrap_main._sync_vercel_env_vars(FakeVercel(), ["preview"], {"APP_ENV": "preview"})

    assert calls == [
        ("remove", ["preview"], ["APP_BASE_URL"]),
        ("upsert", ["preview"], {"APP_ENV": "preview"}),
    ]


def _supabase_dict() -> dict:
    return {"url": "https://x.supabase.co", "anon_key": "anon", "service_role_key": "service"}


def _r2_dict() -> dict:
    return {
        "bucket_name": "bucket",
        "access_key_id": "akid",
        "secret_access_key": "secret",
        "public_base_url": "",
        "endpoint_url": "https://x.r2.cloudflarestorage.com",
    }


def test_build_env_vars_sets_distinct_server_and_client_sentry_dsns() -> None:
    settings = _settings(
        sentry_dsn="https://server@o1.ingest.sentry.io/1",
        sentry_public_dsn="https://client@o1.ingest.sentry.io/2",
        sentry_auth_token="sntrys_x",
    )

    env_vars = bootstrap_main._build_env_vars(
        "prod", "", "jwt", _supabase_dict(), _r2_dict(), settings
    )

    # Each DSN flows to its own key — guards against regressing to a single DSN
    # fanned out to both (the bug this two-key split fixed).
    assert env_vars["SENTRY_DSN"] == "https://server@o1.ingest.sentry.io/1"
    assert env_vars["NEXT_PUBLIC_SENTRY_DSN"] == "https://client@o1.ingest.sentry.io/2"
    assert env_vars["SENTRY_AUTH_TOKEN"] == "sntrys_x"


def test_build_env_vars_sets_only_the_sentry_dsns_that_are_configured() -> None:
    # The public browser DSN can be provisioned without the server one (or vice versa).
    settings = _settings(sentry_public_dsn="https://client@o1.ingest.sentry.io/2")

    env_vars = bootstrap_main._build_env_vars(
        "prod", "", "jwt", _supabase_dict(), _r2_dict(), settings
    )

    assert env_vars["NEXT_PUBLIC_SENTRY_DSN"] == "https://client@o1.ingest.sentry.io/2"
    assert "SENTRY_DSN" not in env_vars
    assert "SENTRY_AUTH_TOKEN" not in env_vars


def test_build_env_vars_sets_intervals_oauth_vars() -> None:
    settings = _settings(
        intervals_client_id="client-123",
        intervals_client_secret="secret-123",
        intervals_token_encryption_secret="token-key-123",
    )

    env_vars = bootstrap_main._build_env_vars(
        "prod", "", "jwt", _supabase_dict(), _r2_dict(), settings
    )

    assert env_vars["INTERVALS_CLIENT_ID"] == "client-123"
    assert env_vars["INTERVALS_CLIENT_SECRET"] == "secret-123"
    assert env_vars["INTERVALS_TOKEN_ENCRYPTION_SECRET"] == "token-key-123"


def test_build_env_vars_writes_auth_token_with_only_the_public_dsn() -> None:
    # Source-map upload should be provisioned for a browser-only Sentry setup, not just
    # when the server DSN is present — guards the `or sentry_public_dsn` half of the gate.
    settings = _settings(
        sentry_public_dsn="https://client@o1.ingest.sentry.io/2",
        sentry_auth_token="sntrys_x",
    )

    env_vars = bootstrap_main._build_env_vars(
        "prod", "", "jwt", _supabase_dict(), _r2_dict(), settings
    )

    assert env_vars["SENTRY_AUTH_TOKEN"] == "sntrys_x"
    assert "SENTRY_DSN" not in env_vars


def test_build_env_vars_omits_sentry_keys_when_unset() -> None:
    settings = _settings()

    env_vars = bootstrap_main._build_env_vars(
        "prod", "", "jwt", _supabase_dict(), _r2_dict(), settings
    )

    assert "SENTRY_DSN" not in env_vars
    assert "NEXT_PUBLIC_SENTRY_DSN" not in env_vars
    assert "SENTRY_AUTH_TOKEN" not in env_vars


def test_build_env_vars_omits_sentry_auth_token_when_dsn_unset() -> None:
    settings = _settings(sentry_auth_token="sntrys_token")

    env_vars = bootstrap_main._build_env_vars(
        "prod", "", "jwt", _supabase_dict(), _r2_dict(), settings
    )

    assert "SENTRY_DSN" not in env_vars
    assert "NEXT_PUBLIC_SENTRY_DSN" not in env_vars
    assert "SENTRY_AUTH_TOKEN" not in env_vars


def _settings(**overrides: str) -> BootstrapSettings:
    defaults: dict[str, Any] = {
        "supabase_access_token": "token",
        "supabase_org_id": "org",
        "supabase_project_ref_preview": "",
        "supabase_project_ref_prod": "",
        "supabase_db_password_preview": "",
        "supabase_db_password_prod": "",
        "supabase_url_preview": "",
        "supabase_url_prod": "",
        "supabase_anon_key_preview": "",
        "supabase_anon_key_prod": "",
        "supabase_service_role_key_preview": "",
        "supabase_service_role_key_prod": "",
        "cf_api_token": "cf-token",
        "cf_account_id": "account-id",
        "r2_access_key_id_preview": "",
        "r2_access_key_id_prod": "",
        "r2_secret_access_key_preview": "",
        "r2_secret_access_key_prod": "",
        "openai_api_key": "openai-key",
        "tavily_api_key": "tavily-key",
        "intervals_client_id": "",
        "intervals_client_secret": "",
        "intervals_token_encryption_secret": "",
        "production_domain": "",
        "smtp_host": "smtp.resend.com",
        "smtp_port": 465,
        "smtp_user": "resend",
        "smtp_pass": "",
        "smtp_admin_email": "",
        "smtp_sender_name": "",
    }
    defaults.update(overrides)
    return BootstrapSettings.model_construct(**defaults)


def _make_fake_vercel_run(
    calls: list,
    responses: dict[tuple[str, str], Any],
    *,
    capture_body: bool = False,
):
    """Stub for subprocess.run mimicking `vercel api` invocations.

    `responses` maps (method, path) -> dict to return as JSON stdout.
    When `capture_body` is True, calls record (method, path, body_dict).
    """

    def fake_run(command: list[str], **kwargs):
        path = command[2]
        method = command[command.index("--method") + 1]
        body = kwargs.get("input")
        body_dict = None
        if body is not None:
            body_dict = json.loads(body)
        if capture_body:
            calls.append((method, path, body_dict))
        else:
            calls.append((method, path))
        payload = responses.get((method, path), {})

        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    return fake_run


def test_configure_auth_settings_patches_management_api(monkeypatch) -> None:
    patched: list[tuple[str, dict]] = []

    def fake_patch(self, path: str, body: dict) -> dict:
        patched.append((path, body))
        return {}

    monkeypatch.setattr(SupabaseClient, "_patch", fake_patch)

    client = SupabaseClient("my-access-token", "my-org")
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://example.vercel.app",
        extra_redirect_urls=["https://*.vercel.app/**", "http://localhost:3000/**"],
    )
    client.close()

    assert len(patched) == 1
    path, body = patched[0]
    assert path == "/projects/proj-ref/config/auth"
    assert body["site_url"] == "https://example.vercel.app"
    assert body["mailer_autoconfirm"] is True
    assert body["mailer_otp_length"] == 6
    assert "https://example.vercel.app" in body["uri_allow_list"]
    assert "https://*.vercel.app/**" in body["uri_allow_list"]
    for key in ("mailer_templates_magic_link_content", "mailer_templates_confirmation_content"):
        template = body[key]
        assert "{{ .Token }}" in template
        assert "{{ .ConfirmationURL }}" not in template
        redirect_to = "https://preview.example.com/auth/callback?return_to=%2Fprofile"
        rendered = template.replace("{{ .RedirectTo }}", redirect_to).replace(
            "{{ .TokenHash }}", "test-token-hash"
        )
        href = unescape(rendered.split('href="', 1)[1].split('"', 1)[0])
        link = urlsplit(href)
        assert link.netloc == "preview.example.com"
        assert link.path == "/auth/callback"
        assert parse_qs(link.query) == {
            "return_to": ["/profile"],
            "token_hash": ["test-token-hash"],
            "type": ["email"],
        }


def test_configure_auth_settings_prints_instructions_when_no_token(capsys) -> None:
    client = SupabaseClient("", "")
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://example.vercel.app",
        extra_redirect_urls=["https://*.vercel.app/**"],
    )
    client.close()

    out = capsys.readouterr().out
    assert "manually" in out
    assert "URL Configuration" in out
    assert "Confirm email" in out


def test_configure_auth_settings_dry_run(monkeypatch, capsys) -> None:
    def fail_patch(self, path: str, body: dict) -> dict:
        raise AssertionError("_patch should not be called in dry-run mode")

    monkeypatch.setattr(SupabaseClient, "_patch", fail_patch)

    client = SupabaseClient("my-token", "my-org", dry_run=True)
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://prod.example.com",
        extra_redirect_urls=["http://localhost:3000/**"],
    )
    client.close()

    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "https://prod.example.com" in out


def test_build_auth_redirect_urls_preview_includes_scoped_wildcard_and_domain() -> None:
    domain = "fitness-coach-agent.vercel.app"
    urls = bootstrap_main._build_auth_redirect_urls(_settings(), "preview", domain)
    assert "https://fitness-coach-agent-*-nigel-stukes-projects.vercel.app/**" in urls
    assert "https://fitness-coach-agent.vercel.app/**" in urls
    assert "http://localhost:3000/**" in urls


def test_build_auth_redirect_urls_prod_includes_site_origin_wildcard() -> None:
    # Regression for issue #172: production must allow-list its own /auth/callback
    # path via a /** wildcard, or Supabase drops redirect_to and the magic link
    # arrives without the auth code. The Vercel-assigned alias is allowed too.
    domain = "fitness-coach-agent-phi.vercel.app"
    urls = bootstrap_main._build_auth_redirect_urls(
        _settings(production_domain="coach.example.com"), "prod", domain
    )
    assert "https://coach.example.com/**" in urls
    assert "https://fitness-coach-agent-phi.vercel.app/**" in urls
    assert "http://localhost:3000/**" in urls


def test_build_auth_redirect_urls_prod_without_custom_domain_uses_vercel_alias() -> None:
    domain = "fitness-coach-agent-phi.vercel.app"
    urls = bootstrap_main._build_auth_redirect_urls(_settings(), "prod", domain)
    # Only one wildcard for the origin — no duplicate when site URL == alias.
    assert urls.count("https://fitness-coach-agent-phi.vercel.app/**") == 1


def test_build_auth_redirect_urls_rejects_unknown_env() -> None:
    # Guard against a typo'd env silently inheriting the production allow-list.
    with pytest.raises(ValueError, match="Unknown env"):
        bootstrap_main._build_auth_redirect_urls(_settings(), "staging", "example.vercel.app")


def test_build_smtp_settings_returns_none_without_credentials() -> None:
    assert bootstrap_main._build_smtp_settings(_settings()) is None
    # Sender address alone is not enough — the password (Resend key) is required.
    assert (
        bootstrap_main._build_smtp_settings(_settings(smtp_admin_email="login@example.com")) is None
    )
    # ...and the password alone is not enough either — the sender address is required.
    assert bootstrap_main._build_smtp_settings(_settings(smtp_pass="re_secret")) is None


def test_build_smtp_settings_returns_resend_config_when_present() -> None:
    smtp = bootstrap_main._build_smtp_settings(
        _settings(smtp_pass="re_secret", smtp_admin_email="login@example.com")
    )
    assert smtp == {
        "host": "smtp.resend.com",
        "port": 465,
        "user": "resend",
        "pass": "re_secret",
        "admin_email": "login@example.com",
        "sender_name": "",
    }


def test_configure_auth_settings_includes_smtp_when_provided(monkeypatch) -> None:
    patched: list[tuple[str, dict]] = []

    def fake_patch(self, path: str, body: dict) -> dict:
        patched.append((path, body))
        return {}

    monkeypatch.setattr(SupabaseClient, "_patch", fake_patch)

    client = SupabaseClient("my-access-token", "my-org")
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://example.vercel.app",
        extra_redirect_urls=["https://example.vercel.app/**"],
        smtp={
            "host": "smtp.resend.com",
            "port": 465,
            "user": "resend",
            "pass": "re_secret",
            "admin_email": "login@example.com",
            "sender_name": "Coach",
        },
    )
    client.close()

    _, body = patched[0]
    assert body["smtp_host"] == "smtp.resend.com"
    assert body["smtp_port"] == 465
    assert body["smtp_user"] == "resend"
    assert body["smtp_pass"] == "re_secret"
    assert body["smtp_admin_email"] == "login@example.com"
    assert body["smtp_sender_name"] == "Coach"


def test_configure_auth_settings_omits_smtp_when_absent(monkeypatch) -> None:
    patched: list[tuple[str, dict]] = []

    monkeypatch.setattr(
        SupabaseClient, "_patch", lambda self, path, body: patched.append((path, body)) or {}
    )

    client = SupabaseClient("my-access-token", "my-org")
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://example.vercel.app",
        extra_redirect_urls=["https://example.vercel.app/**"],
    )
    client.close()

    _, body = patched[0]
    assert not any(key.startswith("smtp_") for key in body)


def test_configure_auth_settings_falls_back_to_smtp_instructions_on_api_error(
    monkeypatch, capsys
) -> None:
    def fake_patch(self, path: str, body: dict) -> dict:
        raise RuntimeError("boom")

    monkeypatch.setattr(SupabaseClient, "_patch", fake_patch)

    client = SupabaseClient("my-access-token", "my-org")
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://example.vercel.app",
        extra_redirect_urls=["https://example.vercel.app/**"],
        smtp={
            "host": "smtp.resend.com",
            "port": 465,
            "user": "resend",
            "pass": "re_secret",
            "admin_email": "login@example.com",
            "sender_name": "Coach",
        },
    )
    client.close()

    out = capsys.readouterr().out
    assert "could not configure auth settings" in out
    # The manual fallback prints the SMTP block so the operator can finish by hand...
    assert "SMTP Settings" in out
    assert "smtp.resend.com" in out
    # ...but never echoes the Resend API key.
    assert "re_secret" not in out


# ---------------------------------------------------------------------------
# Additional tests from CodeRabbit UTG covering gaps after PR #220
# ---------------------------------------------------------------------------


def test_build_smtp_settings_includes_custom_sender_name() -> None:
    smtp = bootstrap_main._build_smtp_settings(
        _settings(
            smtp_pass="re_secret",
            smtp_admin_email="login@example.com",
            smtp_sender_name="My App",
        )
    )
    assert smtp is not None
    assert smtp["sender_name"] == "My App"


def test_build_auth_redirect_urls_preview_without_domain_omits_domain_wildcard() -> None:
    urls = bootstrap_main._build_auth_redirect_urls(_settings(), "preview", "")
    assert "https://fitness-coach-agent-*-nigel-stukes-projects.vercel.app/**" in urls
    assert "http://localhost:3000/**" in urls
    assert "http://localhost:3001/**" in urls
    # No concrete (non-pattern) HTTPS URL should be present when domain is empty.
    assert not any(u.startswith("https://") and "/**" in u and "*" not in u for u in urls)


def test_build_auth_redirect_urls_always_includes_localhost_3001() -> None:
    urls_preview = bootstrap_main._build_auth_redirect_urls(_settings(), "preview", "")
    urls_prod = bootstrap_main._build_auth_redirect_urls(
        _settings(), "prod", "fitness-coach-agent-phi.vercel.app"
    )
    assert "http://localhost:3001/**" in urls_preview
    assert "http://localhost:3001/**" in urls_prod


def test_build_auth_redirect_urls_prod_with_only_vercel_domain() -> None:
    domain = "fitness-coach-agent-phi.vercel.app"
    urls = bootstrap_main._build_auth_redirect_urls(_settings(), "prod", domain)
    assert f"https://{domain}/**" in urls
    # No duplicate entry when production_domain is blank and vercel_domain is used.
    assert urls.count(f"https://{domain}/**") == 1


def test_print_auth_config_instructions_without_smtp_omits_smtp_section(capsys) -> None:
    supabase_client._print_auth_config_instructions(
        "https://example.vercel.app",
        ["https://example.vercel.app/**"],
        smtp=None,
    )
    out = capsys.readouterr().out
    assert "SMTP" not in out
    assert "smtp.resend.com" not in out
    assert "URL Configuration" in out
    assert "manually" in out


def test_print_auth_config_instructions_with_smtp_prints_smtp_section(capsys) -> None:
    supabase_client._print_auth_config_instructions(
        "https://example.vercel.app",
        ["https://example.vercel.app/**"],
        smtp={
            "host": "smtp.resend.com",
            "port": 465,
            "user": "resend",
            "admin_email": "login@example.com",
            "sender_name": "Coach App",
        },
    )
    out = capsys.readouterr().out
    assert "SMTP Settings" in out
    assert "smtp.resend.com" in out
    assert "465" in out
    assert "resend" in out
    assert "login@example.com" in out
    assert "Coach App" in out


def test_configure_auth_settings_dry_run_with_smtp_shows_smtp_host(monkeypatch, capsys) -> None:
    def fail_patch(self, path: str, body: dict) -> dict:
        raise AssertionError("_patch should not be called in dry-run mode")

    monkeypatch.setattr(SupabaseClient, "_patch", fail_patch)

    client = SupabaseClient("my-token", "my-org", dry_run=True)
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://prod.example.com",
        extra_redirect_urls=["http://localhost:3000/**"],
        smtp={
            "host": "smtp.resend.com",
            "port": 465,
            "user": "resend",
            "pass": "re_secret",
            "admin_email": "login@example.com",
            "sender_name": "",
        },
    )
    client.close()

    out = capsys.readouterr().out
    assert "dry-run" in out
    assert "smtp.resend.com" in out


def test_configure_auth_settings_no_token_with_smtp_prints_smtp_instructions(capsys) -> None:
    client = SupabaseClient("", "")
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://example.vercel.app",
        extra_redirect_urls=["https://example.vercel.app/**"],
        smtp={
            "host": "smtp.resend.com",
            "port": 465,
            "user": "resend",
            "pass": "re_secret",
            "admin_email": "login@example.com",
            "sender_name": "",
        },
    )
    client.close()

    out = capsys.readouterr().out
    assert "SMTP Settings" in out
    assert "smtp.resend.com" in out
    assert "login@example.com" in out


def test_configure_auth_settings_api_failure_with_smtp_prints_smtp_instructions(
    monkeypatch, capsys
) -> None:
    def raising_patch(self, path: str, body: dict) -> dict:
        raise RuntimeError("API unavailable")

    monkeypatch.setattr(SupabaseClient, "_patch", raising_patch)

    client = SupabaseClient("my-token", "my-org")
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://example.vercel.app",
        extra_redirect_urls=["https://example.vercel.app/**"],
        smtp={
            "host": "smtp.resend.com",
            "port": 465,
            "user": "resend",
            "pass": "re_secret",
            "admin_email": "login@example.com",
            "sender_name": "Coach",
        },
    )
    client.close()

    out = capsys.readouterr().out
    assert "Warning" in out
    assert "SMTP Settings" in out
    assert "smtp.resend.com" in out


def test_configure_auth_settings_api_failure_without_smtp_omits_smtp_from_fallback(
    monkeypatch, capsys
) -> None:
    def raising_patch(self, path: str, body: dict) -> dict:
        raise RuntimeError("API unavailable")

    monkeypatch.setattr(SupabaseClient, "_patch", raising_patch)

    client = SupabaseClient("my-token", "my-org")
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://example.vercel.app",
        extra_redirect_urls=["https://example.vercel.app/**"],
    )
    client.close()

    out = capsys.readouterr().out
    assert "Warning" in out
    assert "SMTP" not in out


def test_configure_auth_settings_smtp_does_not_clobber_base_auth_fields(monkeypatch) -> None:
    patched: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        SupabaseClient, "_patch", lambda self, path, body: patched.append((path, body)) or {}
    )

    client = SupabaseClient("my-token", "my-org")
    client.configure_auth_settings(
        "proj-ref",
        site_url="https://example.vercel.app",
        extra_redirect_urls=[],
        smtp={
            "host": "smtp.resend.com",
            "port": 465,
            "user": "resend",
            "pass": "re_secret",
            "admin_email": "login@example.com",
            "sender_name": "",
        },
    )
    client.close()

    _, body = patched[0]
    assert body["mailer_autoconfirm"] is True
    assert body["mailer_otp_length"] == 6
    assert "{{ .Token }}" in body["mailer_templates_magic_link_content"]
    assert "{{ .TokenHash }}" in body["mailer_templates_confirmation_content"]


def test_bootstrap_settings_smtp_defaults() -> None:
    s = _settings()
    assert s.smtp_host == "smtp.resend.com"
    assert s.smtp_port == 465
    assert s.smtp_user == "resend"
    assert s.smtp_pass == ""
    assert s.smtp_admin_email == ""
    assert s.smtp_sender_name == ""


def test_bootstrap_settings_smtp_fields_loaded_from_env_file(tmp_path) -> None:
    env_file = tmp_path / ".env.bootstrap"
    env_file.write_text(
        "SUPABASE_ACCESS_TOKEN=sbp_token\n"
        "CF_API_TOKEN=cf-token\n"
        "CF_ACCOUNT_ID=acct\n"
        "OPENAI_API_KEY=openai-key\n"
        "TAVILY_API_KEY=tavily-key\n"
        "SMTP_HOST=smtp.example.com\n"
        "SMTP_PORT=587\n"
        "SMTP_USER=apikey\n"
        "SMTP_PASS=re_supersecret\n"
        "SMTP_ADMIN_EMAIL=alerts@example.com\n"
        "SMTP_SENDER_NAME=MyApp Notifications\n"
    )
    # pydantic-settings accepts _env_file and reads required fields from it at
    # runtime; the type checker sees neither through the generated __init__.
    settings = BootstrapSettings(_env_file=str(env_file))  # type: ignore[call-arg]
    assert settings.smtp_host == "smtp.example.com"
    assert settings.smtp_port == 587
    assert settings.smtp_user == "apikey"
    assert settings.smtp_pass == "re_supersecret"
    assert settings.smtp_admin_email == "alerts@example.com"
    assert settings.smtp_sender_name == "MyApp Notifications"
