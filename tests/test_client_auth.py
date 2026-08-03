"""Tests for token-based login resolution, including the base64 fallback used for
headless deployments (e.g. Railway) where the filesystem doesn't persist tokens
between restarts and MFA can't be completed interactively."""

from pathlib import Path

import pytest
from garminconnect import GarminConnectAuthenticationError

from garmin_connect_mcp import client as client_module
from garmin_connect_mcp.auth import GarminConfig
from garmin_connect_mcp.client import init_garmin_client


class FakeGarminApiClient:
    """Stands in for the underlying garth client that talks to Garmin's servers."""

    def __init__(self):
        self.dumped_to = None

    def dump(self, path):
        self.dumped_to = path

    def dumps(self):
        return "FAKE_BASE64_TOKEN_DUMP"


class FakeGarmin:
    """Stands in for garminconnect.Garmin - the network boundary we mock at.

    login_calls is tracked at the class level (not per-instance) because the
    real init_garmin_client constructs a fresh Garmin() for the token-based
    attempt and a separate Garmin(email=..., ...) for the credential fallback.
    """

    fail_tokenstore_login = False
    login_calls: list[str | None] = []

    def __init__(self, email=None, password=None, prompt_mfa=None):
        self.email = email
        self.password = password
        self.prompt_mfa = prompt_mfa
        self.client = FakeGarminApiClient()

    def login(self, tokenstore=None):
        FakeGarmin.login_calls.append(tokenstore)
        if tokenstore is not None and FakeGarmin.fail_tokenstore_login:
            raise GarminConnectAuthenticationError("stored tokens rejected")
        if tokenstore is None and not (self.email and self.password):
            raise GarminConnectAuthenticationError("credentials required")
        return None, None


@pytest.fixture
def fake_garmin(monkeypatch):
    monkeypatch.setattr(client_module, "Garmin", FakeGarmin)
    monkeypatch.setattr(FakeGarmin, "login_calls", [])


@pytest.fixture
def empty_token_dir(tmp_path, monkeypatch):
    token_dir = tmp_path / "tokens"
    monkeypatch.setenv("GARMINTOKENS", str(token_dir))
    monkeypatch.setenv("GARMINTOKENS_BASE64", str(tmp_path / "tokens_base64.txt"))
    return token_dir


def make_config(**overrides) -> GarminConfig:
    return GarminConfig(
        garmin_email=overrides.get("garmin_email", "athlete@example.com"),
        garmin_password=overrides.get("garmin_password", "hunter2"),
    )


def test_logs_in_with_existing_token_directory(fake_garmin, empty_token_dir):
    empty_token_dir.mkdir(parents=True)
    (empty_token_dir / "oauth1_token.json").write_text("{}")

    init_garmin_client(make_config())

    assert FakeGarmin.login_calls == [str(empty_token_dir)]


def test_logs_in_with_base64_token_file(fake_garmin, empty_token_dir, tmp_path):
    base64_path = tmp_path / "tokens_base64.txt"
    base64_path.write_text("saved-token-blob\n")

    init_garmin_client(make_config())

    assert FakeGarmin.login_calls == ["saved-token-blob"]


def test_logs_in_with_inline_base64_env_var(fake_garmin, tmp_path, monkeypatch):
    monkeypatch.setenv("GARMINTOKENS", str(tmp_path / "tokens"))
    inline_blob = "x" * 600  # over the 512-char inline-data threshold
    monkeypatch.setenv("GARMINTOKENS_BASE64", inline_blob)

    init_garmin_client(make_config())

    assert FakeGarmin.login_calls == [inline_blob]


def test_falls_back_to_credentials_and_persists_tokens(fake_garmin, empty_token_dir, tmp_path):
    client = init_garmin_client(make_config())

    assert isinstance(client, FakeGarmin)
    assert FakeGarmin.login_calls == [None]
    assert client.email == "athlete@example.com"
    assert client.client.dumped_to == str(empty_token_dir)  # type: ignore[attr-defined]
    assert Path(tmp_path / "tokens_base64.txt").read_text() == "FAKE_BASE64_TOKEN_DUMP"


def test_credential_fallback_skips_writing_when_base64_is_inline(
    fake_garmin, tmp_path, monkeypatch
):
    monkeypatch.setenv("GARMINTOKENS", str(tmp_path / "tokens"))
    inline_blob = "x" * 600  # e.g. a stale/rejected token supplied via env var
    monkeypatch.setenv("GARMINTOKENS_BASE64", inline_blob)
    monkeypatch.setattr(FakeGarmin, "fail_tokenstore_login", True)

    init_garmin_client(make_config())

    # Falls back to credentials once the inline tokens are rejected, and doesn't
    # attempt to write a base64 dump back to what is actually the env var's value
    # (which would otherwise crash trying to treat a 600-char blob as a file path).
    assert FakeGarmin.login_calls == [inline_blob, None]
    assert [p.name for p in tmp_path.iterdir()] == ["tokens"]
