"""Tests for scripts.bootstrap.workout_reminders (#665)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from backend.services.web_push import VapidKeys
from scripts.bootstrap import main as bootstrap_main
from scripts.bootstrap import workout_reminders as wr
from scripts.bootstrap.config import BootstrapSettings


class FakeVercelReminderClient:
    def __init__(
        self,
        existing: dict[str, set[str]] | None = None,
        domain: str = "",
        *,
        project_id: str = "",
        team_id: str = "",
    ) -> None:
        self.existing: dict[str, set[str]] = {
            scope: set(keys) for scope, keys in (existing or {}).items()
        }
        self.values: dict[str, dict[str, str]] = {
            scope: {key: f"initial-{key}" for key in keys}
            for scope, keys in (existing or {}).items()
        }
        self.domain = domain
        self.project_id = project_id
        self.team_id = team_id
        self.creates: list[tuple[list[str], dict[str, str]]] = []
        self.removals: list[tuple[list[str], list[str]]] = []
        self.upserts: list[tuple[list[str], dict[str, str]]] = []
        self.closed = False

    def existing_env_keys(self, scope: str) -> set[str]:
        return set(self.existing.get(scope, set()))

    def create_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
        created: dict[str, str] = {}
        for key, value in vars.items():
            for scope in target:
                existing = self.existing.setdefault(scope, set())
                if key in existing:
                    raise RuntimeError(f"ENV_ALREADY_EXISTS: {key} ({scope})")
                existing.add(key)
                self.values.setdefault(scope, {})[key] = value
            created[key] = value
        self.creates.append((list(target), created))

    def remove_env_vars(self, target: list[str], keys: list[str]) -> None:
        self.removals.append((list(target), list(keys)))
        for scope in target:
            self.existing.setdefault(scope, set()).difference_update(keys)
            scope_values = self.values.setdefault(scope, {})
            for key in keys:
                scope_values.pop(key, None)

    def upsert_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
        self.upserts.append((list(target), dict(vars)))
        for scope in target:
            self.existing.setdefault(scope, set()).update(vars.keys())
            self.values.setdefault(scope, {}).update(vars)

    def get_production_domain(self) -> str:
        return self.domain

    def close(self) -> None:
        self.closed = True


def test_generated_vapid_keypair_validates_with_web_push() -> None:
    pub1, priv1 = wr.generate_vapid_keypair()
    pub2, priv2 = wr.generate_vapid_keypair()

    assert pub1 != pub2
    assert priv1 != priv2
    loaded = VapidKeys.from_config(
        public_key=pub1,
        private_key=priv1,
        subject="mailto:ops@example.com",
    )
    assert loaded.public_key == pub1


def test_generate_cron_secret_is_64_lowercase_hex_chars() -> None:
    first = wr.generate_cron_secret()
    second = wr.generate_cron_secret()

    assert first != second
    assert len(first) == 64
    assert all(ch in "0123456789abcdef" for ch in first)


@pytest.mark.parametrize(
    "valid",
    [
        "mailto:ops@example.com",
        "  mailto:coach@sub.example.dev  ",
        "https://coach.example.dev",
        "https://coach.example.dev/contact",
    ],
)
def test_validate_vapid_subject_accepts_mailto_and_https(valid: str) -> None:
    assert wr.validate_vapid_subject(valid) == valid.strip()


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "   ",
        "http://coach.example.dev",
        "mailto:",
        "mailto:not-an-email",
        "mailto:ops@localhost",
        "mailto:ops@.example.com",
        "https://",
        "mailto:ops@example.com\nextra",
        "https://coach.example.dev/with space",
    ],
)
def test_validate_vapid_subject_rejects_malformed_values(invalid: str) -> None:
    with pytest.raises(ValueError, match="WEB_PUSH_VAPID_SUBJECT"):
        wr.validate_vapid_subject(invalid)


def test_resolve_subject_precedence(monkeypatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env.bootstrap"
    env_file.write_text(
        "WEB_PUSH_VAPID_SUBJECT=mailto:file@example.com\nPRODUCTION_DOMAIN=file.example.dev\n"
    )
    monkeypatch.setenv("WEB_PUSH_VAPID_SUBJECT", "mailto:shell@example.com")
    monkeypatch.setenv("PRODUCTION_DOMAIN", "shell.example.dev")

    # 1. Explicit CLI flag wins over everything.
    assert wr.resolve_subject(
        cli_subject="mailto:cli@example.com",
        env_file=env_file,
        vercel_domain="vercel.example.dev",
    ) == ("mailto:cli@example.com", True)

    # 2. .env.bootstrap WEB_PUSH_VAPID_SUBJECT beats shell and domain.
    assert wr.resolve_subject(
        cli_subject=None,
        env_file=env_file,
        vercel_domain="vercel.example.dev",
    ) == ("mailto:file@example.com", False)

    # 3. Shell WEB_PUSH_VAPID_SUBJECT when env file lacks it.
    env_file.write_text("PRODUCTION_DOMAIN=file.example.dev\n")
    assert wr.resolve_subject(
        cli_subject=None,
        env_file=env_file,
        vercel_domain="vercel.example.dev",
    ) == ("mailto:shell@example.com", False)

    # 4. PRODUCTION_DOMAIN falls back to https://<domain>.
    monkeypatch.delenv("WEB_PUSH_VAPID_SUBJECT")
    assert wr.resolve_subject(
        cli_subject=None,
        env_file=env_file,
        vercel_domain="vercel.example.dev",
    ) == ("https://file.example.dev", False)

    # 5. Vercel alias fallback when no env file or shell domain exists.
    monkeypatch.delenv("PRODUCTION_DOMAIN")
    assert wr.resolve_subject(
        cli_subject=None,
        env_file=tmp_path / "missing.env",
        vercel_domain="coach.vercel.app",
    ) == ("https://coach.vercel.app", False)


def test_provision_creates_distinct_keys_per_env_and_is_idempotent() -> None:
    vercel = FakeVercelReminderClient()
    opts = wr.ReminderProvisionOptions(subject="mailto:ops@example.com")

    preview_plan = wr.provision_reminder_env(vercel, "preview", opts)
    prod_plan = wr.provision_reminder_env(vercel, "prod", opts)

    # Initial provisioning uses create-only writes and never PATCHes/upserts existing vars.
    assert vercel.upserts == []
    assert len(vercel.creates) == 2
    assert vercel.creates[0][0] == ["preview"]
    assert vercel.creates[1][0] == ["production"]
    preview_vars = preview_plan.to_upsert
    prod_vars = prod_plan.to_upsert
    assert preview_plan.to_create == preview_vars
    assert preview_plan.to_update == {}
    assert set(preview_vars) == {
        "WEB_PUSH_VAPID_PUBLIC_KEY",
        "WEB_PUSH_VAPID_PRIVATE_KEY",
        "WEB_PUSH_VAPID_SUBJECT",
        "CRON_SECRET",
    }
    assert preview_vars["WEB_PUSH_VAPID_PUBLIC_KEY"] != prod_vars["WEB_PUSH_VAPID_PUBLIC_KEY"]
    assert preview_vars["WEB_PUSH_VAPID_PRIVATE_KEY"] != prod_vars["WEB_PUSH_VAPID_PRIVATE_KEY"]
    assert preview_vars["CRON_SECRET"] != prod_vars["CRON_SECRET"]

    # Re-running makes zero writes and keeps all existing keys untouched.
    rerun = wr.provision_reminder_env(vercel, "prod", opts)
    assert rerun.to_upsert == {}
    assert set(rerun.kept) == set(prod_vars)
    assert len(vercel.creates) == 2
    assert vercel.upserts == []


def test_provision_aborts_if_concurrent_run_creates_missing_credentials_first() -> None:
    class ConcurrentCreateClient(FakeVercelReminderClient):
        def existing_env_keys(self, scope: str) -> set[str]:
            keys = super().existing_env_keys(scope)
            # Another run creates the credentials after our initial presence check.
            self.existing.setdefault(scope, set()).update(
                {
                    "WEB_PUSH_VAPID_PUBLIC_KEY",
                    "WEB_PUSH_VAPID_PRIVATE_KEY",
                    "WEB_PUSH_VAPID_SUBJECT",
                    "CRON_SECRET",
                }
            )
            return keys

    client = ConcurrentCreateClient()
    with pytest.raises(RuntimeError, match="ENV_ALREADY_EXISTS"):
        wr.provision_reminder_env(
            client,
            "prod",
            wr.ReminderProvisionOptions(subject="mailto:ops@example.com"),
        )
    assert client.creates == []
    assert client.upserts == []


def test_provision_refuses_half_configured_vapid_without_rotate_flag() -> None:
    vercel = FakeVercelReminderClient(existing={"production": {"WEB_PUSH_VAPID_PUBLIC_KEY"}})
    opts = wr.ReminderProvisionOptions(subject="https://coach.example.dev")

    with pytest.raises(RuntimeError, match="--rotate-vapid"):
        wr.provision_reminder_env(vercel, "prod", opts)
    assert vercel.upserts == []

    rotated = wr.provision_reminder_env(
        vercel,
        "prod",
        wr.ReminderProvisionOptions(subject="https://coach.example.dev", rotate_vapid=True),
    )
    assert rotated.rotated_vapid is True
    assert "WEB_PUSH_VAPID_PUBLIC_KEY" in rotated.to_update
    assert "WEB_PUSH_VAPID_PRIVATE_KEY" in rotated.to_create
    assert len(vercel.upserts) == 1
    assert len(vercel.creates) == 1


def test_rotate_flags_and_explicit_subject_only_touch_requested_vars() -> None:
    all_keys = {
        "WEB_PUSH_VAPID_PUBLIC_KEY",
        "WEB_PUSH_VAPID_PRIVATE_KEY",
        "WEB_PUSH_VAPID_SUBJECT",
        "CRON_SECRET",
    }

    # Rotate VAPID only: CRON_SECRET and subject stay untouched even without --subject.
    vapid_client = FakeVercelReminderClient(existing={"production": all_keys})
    vapid_plan = wr.provision_reminder_env(
        vapid_client,
        "prod",
        wr.ReminderProvisionOptions(rotate_vapid=True),
    )
    assert set(vapid_plan.to_upsert) == {
        "WEB_PUSH_VAPID_PUBLIC_KEY",
        "WEB_PUSH_VAPID_PRIVATE_KEY",
    }
    assert set(vapid_plan.kept) == {"WEB_PUSH_VAPID_SUBJECT", "CRON_SECRET"}
    assert vapid_plan.rotated_vapid is True
    assert vapid_plan.rotated_cron_secret is False
    assert vapid_client.removals == [(["production"], ["WEB_PUSH_VAPID_PRIVATE_KEY"])]
    assert len(vapid_client.upserts) == 1
    assert set(vapid_client.upserts[0][1]) == {"WEB_PUSH_VAPID_PUBLIC_KEY"}
    assert len(vapid_client.creates) == 1
    assert set(vapid_client.creates[0][1]) == {"WEB_PUSH_VAPID_PRIVATE_KEY"}

    # Rotate CRON_SECRET only: VAPID pair and subject stay untouched.
    cron_client = FakeVercelReminderClient(existing={"production": all_keys})
    cron_plan = wr.provision_reminder_env(
        cron_client,
        "prod",
        wr.ReminderProvisionOptions(rotate_cron_secret=True),
    )
    assert set(cron_plan.to_upsert) == {"CRON_SECRET"}
    assert set(cron_plan.kept) == {
        "WEB_PUSH_VAPID_PUBLIC_KEY",
        "WEB_PUSH_VAPID_PRIVATE_KEY",
        "WEB_PUSH_VAPID_SUBJECT",
    }
    assert cron_plan.rotated_cron_secret is True

    # Explicit --subject updates subject only without touching VAPID or CRON_SECRET.
    subj_client = FakeVercelReminderClient(existing={"production": all_keys})
    subj_plan = wr.provision_reminder_env(
        subj_client,
        "prod",
        wr.ReminderProvisionOptions(subject="mailto:new@example.com", explicit_subject=True),
    )
    assert subj_plan.to_upsert == {"WEB_PUSH_VAPID_SUBJECT": "mailto:new@example.com"}
    assert set(subj_plan.kept) == {
        "WEB_PUSH_VAPID_PUBLIC_KEY",
        "WEB_PUSH_VAPID_PRIVATE_KEY",
        "CRON_SECRET",
    }


def test_partial_vapid_rotation_failure_is_rejected_on_normal_rerun() -> None:
    class FailingOnPrivateWrite(FakeVercelReminderClient):
        def create_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
            for key in vars:
                if key == "WEB_PUSH_VAPID_PRIVATE_KEY":
                    raise RuntimeError("transient write error")
                for scope in target:
                    self.existing.setdefault(scope, set()).add(key)

    client = FailingOnPrivateWrite(
        existing={
            "production": {
                "WEB_PUSH_VAPID_PUBLIC_KEY",
                "WEB_PUSH_VAPID_PRIVATE_KEY",
                "WEB_PUSH_VAPID_SUBJECT",
                "CRON_SECRET",
            }
        }
    )

    with pytest.raises(RuntimeError, match="transient write error"):
        wr.provision_reminder_env(
            client,
            "prod",
            wr.ReminderProvisionOptions(rotate_vapid=True),
        )

    # Normal rerun sees the incomplete pair and refuses instead of keeping a mismatched pair.
    with pytest.raises(RuntimeError, match="--rotate-vapid"):
        wr.provision_reminder_env(client, "prod", wr.ReminderProvisionOptions())


class _SlowProvisionClient(FakeVercelReminderClient):
    def __init__(
        self,
        pub_written: threading.Event,
        rotation_started: threading.Event,
        order: list[str],
    ) -> None:
        super().__init__(project_id="proj-lock", team_id="team-lock")
        self._pub_written = pub_written
        self._rotation_started = rotation_started
        self._order = order

    def _write_one_key(self, target: list[str], key: str, value: str) -> None:
        for scope in target:
            if key in self.existing.setdefault(scope, set()):
                raise RuntimeError(f"ENV_ALREADY_EXISTS: {key} ({scope})")
            self.existing[scope].add(key)
            self.values.setdefault(scope, {})[key] = value

    def create_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
        for key, value in vars.items():
            if key == wr.VAPID_PRIVATE_KEY_ENV and "provision_priv" not in self._order:
                self._order.append("provision_priv")
            self._write_one_key(target, key, value)
            if key == wr.VAPID_PUBLIC_KEY_ENV:
                self._order.append("provision_pub")
                self._pub_written.set()
                self._rotation_started.wait(timeout=2.0)
        self.creates.append((list(target), dict(vars)))

    def remove_env_vars(self, target: list[str], keys: list[str]) -> None:
        self._order.append("rotate_remove_priv")
        super().remove_env_vars(target, keys)


def test_provision_and_rotation_serialize_via_lock_preventing_mismatched_pair(
    monkeypatch,
    tmp_path: Path,
) -> None:
    pub_written = threading.Event()
    rotation_at_lock = threading.Event()
    lock_calls = 0
    lock_calls_guard = threading.Lock()
    real_acquire = wr._acquire_file_lock

    def observed_acquire(fd: int) -> None:
        nonlocal lock_calls
        with lock_calls_guard:
            lock_calls += 1
            call_number = lock_calls
        if call_number == 2:
            # Signal right as the second caller reaches the flock acquisition boundary.
            rotation_at_lock.set()
        real_acquire(fd)

    monkeypatch.setattr(wr, "_acquire_file_lock", observed_acquire)

    order: list[str] = []
    shared = _SlowProvisionClient(pub_written, rotation_at_lock, order)
    errors: list[BaseException] = []

    def run_provision() -> None:
        try:
            wr.provision_reminder_env(
                shared,
                "prod",
                wr.ReminderProvisionOptions(subject="mailto:ops@example.com"),
                lock_dir=tmp_path,
            )
        except BaseException as exc:
            errors.append(exc)

    def run_rotation() -> None:
        pub_written.wait(timeout=2.0)
        try:
            wr.provision_reminder_env(
                shared,
                "prod",
                wr.ReminderProvisionOptions(rotate_vapid=True),
                lock_dir=tmp_path,
            )
        except BaseException as exc:
            errors.append(exc)

    thread_a = threading.Thread(target=run_provision)
    thread_b = threading.Thread(target=run_rotation)
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=5.0)
    thread_b.join(timeout=5.0)

    assert errors == []
    assert rotation_at_lock.is_set()
    assert order == ["provision_pub", "provision_priv", "rotate_remove_priv"]
    stored = shared.values["production"]
    loaded = VapidKeys.from_config(
        public_key=stored[wr.VAPID_PUBLIC_KEY_ENV],
        private_key=stored[wr.VAPID_PRIVATE_KEY_ENV],
        subject=stored[wr.VAPID_SUBJECT_ENV],
    )
    assert loaded.public_key == stored[wr.VAPID_PUBLIC_KEY_ENV]


class _BackingReminderClientProxy(FakeVercelReminderClient):
    def __init__(self, backing: FakeVercelReminderClient) -> None:
        super().__init__()
        self._backing = backing

    def existing_env_keys(self, scope: str) -> set[str]:
        return self._backing.existing_env_keys(scope)

    def remove_env_vars(self, target: list[str], keys: list[str]) -> None:
        self._backing.remove_env_vars(target, keys)

    def upsert_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
        self._backing.upsert_env_vars(target, vars)

    def create_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
        self._backing.create_env_vars(target, vars)


class _InterleavingRotationClient(_BackingReminderClientProxy):
    def __init__(self, backing: FakeVercelReminderClient, on_pub_updated) -> None:
        super().__init__(backing)
        self._on_pub_updated = on_pub_updated

    def upsert_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
        super().upsert_env_vars(target, vars)
        if wr.VAPID_PUBLIC_KEY_ENV in vars:
            self._on_pub_updated()


class _InterleavingProvisionClient(_BackingReminderClientProxy):
    def __init__(
        self,
        backing: FakeVercelReminderClient,
        host_b_lock_dir: Path,
        rotation_errors: list[BaseException],
    ) -> None:
        super().__init__(backing)
        self._host_b_lock_dir = host_b_lock_dir
        self._rotation_errors = rotation_errors
        self._interleaved = False

    def _run_overlapping_rotation(self, scopes: tuple[str, ...], priv_value: str) -> None:
        def finish_a_private_write() -> None:
            self._backing.create_env_vars(list(scopes), {wr.VAPID_PRIVATE_KEY_ENV: priv_value})

        client_b = _InterleavingRotationClient(self._backing, finish_a_private_write)
        try:
            wr.provision_reminder_env(
                client_b,
                "prod",
                wr.ReminderProvisionOptions(subject="mailto:ops@example.com", rotate_vapid=True),
                lock_dir=self._host_b_lock_dir,
            )
        except BaseException as exc:
            self._rotation_errors.append(exc)

    def create_env_vars(self, target: list[str], vars: dict[str, str]) -> None:
        for key, value in vars.items():
            if key == wr.VAPID_PRIVATE_KEY_ENV and not self._interleaved:
                self._interleaved = True
                self._run_overlapping_rotation(tuple(target), value)
                continue
            self._backing.create_env_vars(target, {key: value})


def test_cross_host_interleaving_between_provision_and_rotation_never_leaves_mismatched_pair(
    tmp_path: Path,
) -> None:
    """Exercise the exact cross-host interleaving where locks are not shared.

    Run A creates PUB_A, Run B (--rotate-vapid) sees partial state and overwrites PUB_B,
    Run A then creates PRIV_A, and Run B's PRIV_B create fails with ENV_ALREADY_EXISTS.
    Run B must clear PUB_B so the pair stays incomplete and rejected on normal reruns
    rather than leaving PUB_B paired with PRIV_A.
    """
    shared_state = FakeVercelReminderClient()
    rotation_errors: list[BaseException] = []
    client_a = _InterleavingProvisionClient(shared_state, tmp_path / "host-b", rotation_errors)

    wr.provision_reminder_env(
        client_a,
        "prod",
        wr.ReminderProvisionOptions(subject="mailto:ops@example.com"),
        lock_dir=tmp_path / "host-a",
    )

    assert len(rotation_errors) == 1
    assert "ENV_ALREADY_EXISTS" in str(rotation_errors[0])
    # PUB_B was cleared on conflict, leaving only PRIV_A (incomplete, never mismatched).
    assert wr.VAPID_PUBLIC_KEY_ENV not in shared_state.existing_env_keys("production")
    assert wr.VAPID_PRIVATE_KEY_ENV in shared_state.existing_env_keys("production")
    # Subsequent ordinary rerun must refuse the incomplete pair and require --rotate-vapid.
    with pytest.raises(RuntimeError, match="--rotate-vapid"):
        wr.provision_reminder_env(
            shared_state,
            "prod",
            wr.ReminderProvisionOptions(subject="mailto:ops@example.com"),
            lock_dir=tmp_path / "host-c",
        )


def test_run_never_prints_private_key_or_cron_secret(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.delenv("WEB_PUSH_VAPID_SUBJECT", raising=False)
    monkeypatch.delenv("PRODUCTION_DOMAIN", raising=False)
    fake_client = FakeVercelReminderClient(domain="coach.example.dev")
    monkeypatch.setattr(wr, "verify_vercel_cli_auth", lambda: "Logged in as zew1me")
    monkeypatch.setattr(wr, "load_vercel_project_metadata", lambda: ("proj-1", "team-1"))
    monkeypatch.setattr(wr, "VercelClient", lambda *_a, **_kw: fake_client)

    plans = wr.run(
        ["preview", "prod"],
        wr.RunOptions(env_file=tmp_path / "missing.env"),
    )

    out = capsys.readouterr()
    assert len(plans) == 2
    assert fake_client.closed is True
    for plan in plans:
        assert plan.to_upsert["WEB_PUSH_VAPID_PRIVATE_KEY"] not in out.out
        assert plan.to_upsert["WEB_PUSH_VAPID_PRIVATE_KEY"] not in out.err
        assert plan.to_upsert["CRON_SECRET"] not in out.out
        assert plan.to_upsert["CRON_SECRET"] not in out.err
    assert "https://coach.example.dev" in out.out
    assert "Logged in as zew1me" in out.out
    assert "proj-1" in out.out
    assert "team-1" in out.out
    assert "new VAPID keys and CRON_SECRET" in out.out


def test_run_rotate_vapid_warns_to_redeploy_before_new_keys_take_effect(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    fake_client = FakeVercelReminderClient(
        existing={
            "production": {
                wr.VAPID_PUBLIC_KEY_ENV,
                wr.VAPID_PRIVATE_KEY_ENV,
                wr.VAPID_SUBJECT_ENV,
                wr.CRON_SECRET_ENV,
            }
        },
        domain="coach.example.dev",
    )
    monkeypatch.setattr(wr, "verify_vercel_cli_auth", lambda: "Logged in as zew1me")
    monkeypatch.setattr(wr, "load_vercel_project_metadata", lambda: ("proj-1", "team-1"))
    monkeypatch.setattr(wr, "VercelClient", lambda *_a, **_kw: fake_client)

    wr.run(
        ["prod"],
        wr.RunOptions(env_file=tmp_path / "missing.env", rotate_vapid=True),
    )

    out = capsys.readouterr().out
    assert "VAPID keys were rotated for production — redeploy" in out
    assert "new VAPID keys and CRON_SECRET" in out


def test_main_bootstrap_helper_provisions_missing_reminders_and_skips_when_subject_missing(
    capsys,
) -> None:
    # When subject is known, missing reminder vars are created and subsequent calls keep them.
    client = FakeVercelReminderClient()
    assert bootstrap_main._ensure_workout_reminder_env_vars(
        client, "prod", "https://coach.example.dev"
    )
    assert client.upserts == []
    assert len(client.creates) == 1
    assert set(client.creates[0][1]) == {
        "WEB_PUSH_VAPID_PUBLIC_KEY",
        "WEB_PUSH_VAPID_PRIVATE_KEY",
        "WEB_PUSH_VAPID_SUBJECT",
        "CRON_SECRET",
    }

    assert bootstrap_main._ensure_workout_reminder_env_vars(
        client, "prod", "https://coach.example.dev"
    )
    assert len(client.creates) == 1
    assert client.upserts == []
    assert "kept existing (production)" in capsys.readouterr().out

    # When no subject can be resolved and Vercel does not already have one, warn and skip.
    empty_client = FakeVercelReminderClient()
    assert not bootstrap_main._ensure_workout_reminder_env_vars(empty_client, "preview", "")
    assert empty_client.upserts == []
    assert "bun run setup:reminders -- --env preview" in capsys.readouterr().out


def test_resolve_bootstrap_reminder_subject_prefers_explicit_setting(monkeypatch) -> None:
    monkeypatch.setenv("WEB_PUSH_VAPID_SUBJECT", "mailto:from-shell@example.com")
    settings = BootstrapSettings(
        cf_api_token="cf",
        cf_account_id="acct",
        openai_api_key="oa",
        tavily_api_key="tv",
        web_push_vapid_subject="mailto:alerts@example.com",
    )
    assert (
        bootstrap_main._resolve_bootstrap_reminder_subject(
            settings, "https://coach.example.dev", "coach.vercel.app"
        )
        == "mailto:alerts@example.com"
    )

    # Preview leaves app_base_url blank; production_domain takes precedence over vercel_domain.
    domain_settings = BootstrapSettings(
        cf_api_token="cf",
        cf_account_id="acct",
        openai_api_key="oa",
        tavily_api_key="tv",
        production_domain="coach.example.dev",
        web_push_vapid_subject="",
    )
    assert (
        bootstrap_main._resolve_bootstrap_reminder_subject(domain_settings, "", "coach.vercel.app")
        == "https://coach.example.dev"
    )
