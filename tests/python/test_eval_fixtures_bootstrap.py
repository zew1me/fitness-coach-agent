"""Tests for the private eval fixture store bootstrap (issue #612)."""

import os
import stat

import httpx
import pytest

from scripts.bootstrap import eval_fixtures
from scripts.bootstrap.cloudflare_client import CloudflareClient
from scripts.bootstrap.state import load_state, save_state

_BASE = "https://api.cloudflare.com/client/v4"
_GROUPS = [
    {"id": "write-group", "name": "Workers R2 Storage Bucket Item Write"},
    {"id": "read-group", "name": "Workers R2 Storage Bucket Item Read"},
]


class FakeHTTP:
    """Records every request; answers the handful of Cloudflare routes the client uses."""

    def __init__(
        self,
        *,
        tokens: list[dict] | None = None,
        managed: dict | None = None,
        custom_domains: list[dict] | None = None,
        bucket_exists: bool = True,
    ) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self._tokens = tokens or []
        self._managed = managed or {"enabled": False}
        self._custom = custom_domains or []
        self._bucket_exists = bucket_exists

    def _respond(self, method: str, url: str, result, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json={"result": result}, request=httpx.Request(method, url))

    def get(self, url: str, **_kwargs) -> httpx.Response:
        self.calls.append(("GET", url, None))
        path = url.removeprefix(_BASE)
        if path == "/user/tokens":
            return self._respond("GET", url, self._tokens)
        if path == "/user/tokens/permission_groups":
            return self._respond("GET", url, _GROUPS)
        if path.endswith("/r2/buckets"):
            buckets = [{"name": "coach-eval-fixtures-stable"}] if self._bucket_exists else []
            return self._respond("GET", url, {"buckets": buckets})
        if "/domains/" in path and not self._bucket_exists:
            return self._respond("GET", url, None, status=404)
        if path.endswith("/domains/managed"):
            return self._respond("GET", url, self._managed)
        if path.endswith("/domains/custom"):
            return self._respond("GET", url, {"domains": self._custom})
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url: str, json: dict) -> httpx.Response:
        self.calls.append(("POST", url, json))
        if url.endswith("/r2/buckets"):
            return self._respond("POST", url, {"name": json["name"]})
        return self._respond("POST", url, {"id": "new-key-id", "value": "plain-value"})

    def put(self, url: str, json: dict) -> httpx.Response:
        self.calls.append(("PUT", url, json))
        return self._respond("PUT", url, {"enabled": json["enabled"]})

    def delete(self, url: str) -> httpx.Response:
        self.calls.append(("DELETE", url, None))
        return self._respond("DELETE", url, {})

    def close(self) -> None:
        pass

    def writes(self) -> list[tuple[str, str, dict | None]]:
        return [call for call in self.calls if call[0] != "GET"]


def _client(http: FakeHTTP, *, dry_run: bool = False) -> CloudflareClient:
    client = CloudflareClient("token", "acct", dry_run=dry_run)
    client._http = http
    return client


def _token_post(http: FakeHTTP) -> dict:
    posts = [c for c in http.calls if c[0] == "POST" and c[1].endswith("/user/tokens")]
    assert len(posts) == 1
    body = posts[0][2]
    assert body is not None
    return body


def test_read_token_gets_item_read_only_and_is_scoped_to_the_bucket() -> None:
    http = FakeHTTP()
    creds = _client(http).ensure_named_r2_token(
        "coach-eval-fixtures-stable", "coach-eval-fixtures-stable-read", "read"
    )

    body = _token_post(http)
    assert body["name"] == "coach-eval-fixtures-stable-read"
    policy = body["policies"][0]
    assert policy["permission_groups"] == [{"id": "read-group"}]
    assert policy["resources"] == {
        "com.cloudflare.edge.r2.bucket.acct_default_coach-eval-fixtures-stable": "*"
    }
    # The S3 secret is SHA-256 of the one-time token value, never the value itself.
    assert creds["access_key_id"] == "new-key-id"
    assert creds["secret_access_key"] != "plain-value"
    assert len(creds["secret_access_key"]) == 64


def test_write_token_gets_item_read_and_write() -> None:
    http = FakeHTTP()
    _client(http).ensure_named_r2_token("b", "coach-eval-fixtures-stable-write", "write")

    groups = _token_post(http)["policies"][0]["permission_groups"]
    assert {g["id"] for g in groups} == {"read-group", "write-group"}


def test_unknown_access_level_is_rejected_before_any_request() -> None:
    http = FakeHTTP()
    with pytest.raises(ValueError, match="access must be one of"):
        _client(http).ensure_named_r2_token("b", "t", "admin")
    assert http.calls == []


def test_token_names_are_distinct_per_track_and_access() -> None:
    names = {
        eval_fixtures.token_name(track, access)
        for track in eval_fixtures.TRACKS
        for access in eval_fixtures.ACCESS_LEVELS
    }
    assert len(names) == 4
    # None collide with the chat-upload tokens, which bootstrap deletes and re-mints.
    assert not any(name.startswith("fitness-coach-agent-") for name in names)


def test_existing_token_without_cached_secret_is_an_error_not_a_silent_delete() -> None:
    http = FakeHTTP(tokens=[{"id": "old-id", "name": "coach-eval-fixtures-stable-read"}])

    with pytest.raises(RuntimeError, match="--rotate"):
        _client(http).ensure_named_r2_token("b", "coach-eval-fixtures-stable-read", "read")

    assert http.writes() == []


def test_existing_token_with_cached_secret_is_reused_without_writes() -> None:
    http = FakeHTTP(tokens=[{"id": "old-id", "name": "coach-eval-fixtures-stable-read"}])

    creds = _client(http).ensure_named_r2_token(
        "b",
        "coach-eval-fixtures-stable-read",
        "read",
        cached={"access_key_id": "old-id", "secret_access_key": "cached"},
    )

    assert creds == {"access_key_id": "old-id", "secret_access_key": "cached"}
    assert http.writes() == []


@pytest.mark.parametrize("cached_key_id", ["", "replaced-id"])
def test_cached_secret_is_not_paired_with_a_token_it_does_not_belong_to(cached_key_id) -> None:
    # Another checkout ran --rotate: the token name is unchanged but its id (and secret)
    # are new, so this checkout's cached secret no longer authenticates.
    http = FakeHTTP(tokens=[{"id": "new-id", "name": "coach-eval-fixtures-stable-read"}])

    with pytest.raises(RuntimeError, match="--rotate"):
        _client(http).ensure_named_r2_token(
            "b",
            "coach-eval-fixtures-stable-read",
            "read",
            cached={"access_key_id": cached_key_id, "secret_access_key": "stale"},
        )

    assert http.writes() == []


def test_rotate_deletes_the_old_token_then_mints_a_replacement() -> None:
    http = FakeHTTP(tokens=[{"id": "old-id", "name": "coach-eval-fixtures-stable-read"}])

    creds = _client(http).ensure_named_r2_token(
        "b",
        "coach-eval-fixtures-stable-read",
        "read",
        cached={"access_key_id": "old-id", "secret_access_key": "cached"},
        rotate=True,
    )

    assert [c[0] for c in http.writes()] == ["DELETE", "POST"]
    assert http.writes()[0][1] == f"{_BASE}/user/tokens/old-id"
    assert creds["access_key_id"] == "new-key-id"


def test_dry_run_makes_no_changes() -> None:
    http = FakeHTTP(tokens=[{"id": "old-id", "name": "t"}])
    client = _client(http, dry_run=True)

    client.ensure_named_r2_token("b", "t", "read", rotate=True)
    client.ensure_named_r2_token("b", "other", "write")

    assert http.writes() == []


def test_private_bucket_check_disables_the_managed_public_url() -> None:
    http = FakeHTTP(managed={"enabled": True, "domain": "pub-x.r2.dev"})

    _client(http).ensure_private_bucket("coach-eval-fixtures-stable")

    assert http.writes() == [
        (
            "PUT",
            f"{_BASE}/accounts/acct/r2/buckets/coach-eval-fixtures-stable/domains/managed",
            {"enabled": False},
        )
    ]


def test_private_bucket_check_leaves_a_private_bucket_alone() -> None:
    http = FakeHTTP()
    _client(http).ensure_private_bucket("coach-eval-fixtures-stable")
    assert http.writes() == []


def test_private_bucket_check_refuses_custom_domains() -> None:
    http = FakeHTTP(custom_domains=[{"domain": "fixtures.example.com"}])

    with pytest.raises(RuntimeError, match=r"fixtures\.example\.com"):
        _client(http).ensure_private_bucket("coach-eval-fixtures-stable")

    assert http.writes() == []


def test_private_bucket_check_in_dry_run_tolerates_a_bucket_that_does_not_exist_yet() -> None:
    http = FakeHTTP(bucket_exists=False)
    _client(http, dry_run=True).ensure_private_bucket("coach-eval-fixtures-candidate")
    assert http.writes() == []


def test_ensure_bucket_named_creates_only_a_missing_bucket() -> None:
    missing = FakeHTTP(bucket_exists=False)
    _client(missing).ensure_bucket_named("coach-eval-fixtures-candidate")
    assert missing.writes() == [
        ("POST", f"{_BASE}/accounts/acct/r2/buckets", {"name": "coach-eval-fixtures-candidate"})
    ]

    present = FakeHTTP()
    _client(present).ensure_bucket_named("coach-eval-fixtures-stable")
    assert present.writes() == []


def test_provision_track_saves_each_secret_to_state_and_never_enables_public_access(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("BOOTSTRAP_STATE_DIR", str(tmp_path))
    http = FakeHTTP()

    state = eval_fixtures.provision_track(_client(http), "stable", rotate=False, dry_run=False)

    saved = load_state("eval-fixtures-stable")
    assert saved == state
    assert saved["read_access_key_id"] == "new-key-id"
    assert saved["write_access_key_id"] == "new-key-id"
    assert saved["read_secret_access_key"] and saved["write_secret_access_key"]
    assert (tmp_path / ".state.eval-fixtures-stable.json").stat().st_mode & 0o777 == (
        stat.S_IRUSR | stat.S_IWUSR
    )
    assert not any(c[0] == "PUT" for c in http.calls)


def test_provision_track_creates_a_missing_state_directory_before_minting(
    monkeypatch, tmp_path
) -> None:
    state_dir = tmp_path / "durable" / "state"
    monkeypatch.setenv("BOOTSTRAP_STATE_DIR", str(state_dir))

    eval_fixtures.provision_track(_client(FakeHTTP()), "stable", rotate=False, dry_run=False)

    assert (state_dir / ".state.eval-fixtures-stable.json").exists()


def test_provision_track_stops_before_any_cloudflare_write_if_state_cannot_be_saved(
    monkeypatch, tmp_path
) -> None:
    # A file where the directory should be: the secret could never be stored, and a token
    # minted anyway could not be shown again.
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    monkeypatch.setenv("BOOTSTRAP_STATE_DIR", str(blocker))
    http = FakeHTTP()

    with pytest.raises(OSError, match="not-a-directory"):
        eval_fixtures.provision_track(_client(http), "stable", rotate=False, dry_run=False)

    assert http.writes() == []


def test_provision_track_dry_run_writes_no_state(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("BOOTSTRAP_STATE_DIR", str(tmp_path))

    eval_fixtures.provision_track(
        _client(FakeHTTP(), dry_run=True), "candidate", rotate=False, dry_run=True
    )

    assert list(tmp_path.iterdir()) == []


def test_second_run_reuses_cached_secrets(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("BOOTSTRAP_STATE_DIR", str(tmp_path))
    save_state(
        "eval-fixtures-stable",
        {
            "read_access_key_id": "r-id",
            "read_secret_access_key": "r-secret",
            "write_access_key_id": "w-id",
            "write_secret_access_key": "w-secret",
        },
    )
    http = FakeHTTP(
        tokens=[
            {"id": "r-id", "name": "coach-eval-fixtures-stable-read"},
            {"id": "w-id", "name": "coach-eval-fixtures-stable-write"},
        ]
    )

    state = eval_fixtures.provision_track(_client(http), "stable", rotate=False, dry_run=False)

    assert state["read_access_key_id"] == "r-id"
    assert state["write_access_key_id"] == "w-id"
    assert http.writes() == []


def test_env_updates_use_private_fixtures_names_and_omit_missing_credentials() -> None:
    state = {
        "read_access_key_id": "rid",
        "read_secret_access_key": "rsecret",
        "write_access_key_id": "wid",
    }

    updates = eval_fixtures.env_updates("acct", "candidate", state)

    assert updates == {
        "PRIVATE_FIXTURES_R2_ACCOUNT_ID": "acct",
        "PRIVATE_FIXTURES_R2_CANDIDATE_BUCKET": "coach-eval-fixtures-candidate",
        "PRIVATE_FIXTURES_R2_CANDIDATE_READ_ACCESS_KEY_ID": "rid",
        "PRIVATE_FIXTURES_R2_CANDIDATE_READ_SECRET_ACCESS_KEY": "rsecret",
    }
    # `EVAL_*` keys reach the eval process (evals/harness/env.ts), so credentials must not
    # use that prefix.
    assert not any(key.startswith("EVAL_") for key in updates)


def test_write_env_file_merges_keeps_other_lines_and_restricts_permissions(tmp_path) -> None:
    path = tmp_path / ".env.evals-private"
    path.write_text("# mine\nOTHER=keep\nPRIVATE_FIXTURES_R2_ACCOUNT_ID=old\n")

    eval_fixtures.write_env_file(
        path, {"PRIVATE_FIXTURES_R2_ACCOUNT_ID": "new", "PRIVATE_FIXTURES_R2_STABLE_BUCKET": "b"}
    )

    assert path.read_text().splitlines() == [
        "# mine",
        "OTHER=keep",
        "PRIVATE_FIXTURES_R2_ACCOUNT_ID=new",
        "PRIVATE_FIXTURES_R2_STABLE_BUCKET=b",
    ]
    assert path.stat().st_mode & 0o777 == stat.S_IRUSR | stat.S_IWUSR


@pytest.mark.parametrize("existing_mode", [None, 0o644])
def test_env_file_is_never_group_or_world_readable_at_any_point(
    tmp_path, monkeypatch, existing_mode
) -> None:
    # chmod is disabled so only the creation mode counts: the file must be born 0600, and a
    # permissive pre-existing file must be replaced, not rewritten in place.
    path = tmp_path / ".env.evals-private"
    inode = None
    if existing_mode is not None:
        path.write_text("OTHER=1\n")
        path.chmod(existing_mode)
        inode = path.stat().st_ino
    monkeypatch.setattr("pathlib.Path.chmod", lambda *_a, **_k: None)
    previous = os.umask(0)
    try:
        eval_fixtures.write_env_file(path, {"SECRET": "s"})
    finally:
        os.umask(previous)

    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_text().splitlines()[-1] == "SECRET=s"
    assert inode is None or path.stat().st_ino != inode
    assert [p.name for p in tmp_path.iterdir()] == [path.name]


def test_save_state_creates_the_file_as_0600_without_relying_on_chmod(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("BOOTSTRAP_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("pathlib.Path.chmod", lambda *_a, **_k: None)
    previous = os.umask(0)
    try:
        save_state("eval-fixtures-stable", {"secret": "x"})
    finally:
        os.umask(previous)

    assert (tmp_path / ".state.eval-fixtures-stable.json").stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == [".state.eval-fixtures-stable.json"]


def test_write_env_file_replaces_every_assignment_of_an_updated_key(tmp_path) -> None:
    # parseEnv (what the fixture CLI uses) takes the LAST assignment, so a stale later
    # duplicate would silently keep revoked credentials alive.
    path = tmp_path / ".env.evals-private"
    path.write_text(
        "KEEP=1\nA=old1\nexport A=old2\n  A = old3\nB=keep\nA=old4\n# A=comment stays\n"
    )

    eval_fixtures.write_env_file(path, {"A": "new"})

    assert path.read_text().splitlines() == ["KEEP=1", "A=new", "B=keep", "# A=comment stays"]


def test_load_cloudflare_settings_prefers_the_file_and_requires_both_values(
    monkeypatch, tmp_path
) -> None:
    env_file = tmp_path / ".env.bootstrap"
    env_file.write_text("CF_API_TOKEN=from-file\nCF_ACCOUNT_ID=acct\n")
    monkeypatch.setenv("CF_API_TOKEN", "from-shell")
    assert eval_fixtures.load_cloudflare_settings(env_file) == ("from-file", "acct")

    env_file.write_text("CF_ACCOUNT_ID=acct\n")
    monkeypatch.delenv("CF_API_TOKEN")
    with pytest.raises(RuntimeError, match="CF_API_TOKEN"):
        eval_fixtures.load_cloudflare_settings(env_file)
