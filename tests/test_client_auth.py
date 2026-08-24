"""Tests for client initialization, token persistence and rate-limit handling.

Regression cover for the failure mode these changes address: the token-login path never
wrote the refreshed OAuth2 token back to disk, so every tool call re-ran the
OAuth1->OAuth2 exchange and Garmin eventually answered HTTP 429 — which was then reported
to the user as a credentials problem.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from garminconnect import GarminConnectTooManyRequestsError

from garmin_connect_mcp import client as client_module
from garmin_connect_mcp.auth import GarminConfig
from garmin_connect_mcp.client import (
    GarminRateLimitError,
    get_last_auth_error,
    init_garmin_client,
    reset_client_cache,
)


@pytest.fixture(autouse=True)
def _clean_cache():
    """Each test starts without a cached client, cached error or cooldown."""
    reset_client_cache()
    yield
    reset_client_cache()


@pytest.fixture
def tokenstore(tmp_path, monkeypatch):
    """A token store directory that looks populated, so the token-login path is taken."""
    store = tmp_path / "tokens"
    store.mkdir()
    (store / "oauth1_token.json").write_text("{}")
    monkeypatch.setattr(client_module, "get_token_store", lambda: str(store))
    monkeypatch.setattr(
        client_module, "get_token_base64_path", lambda: str(tmp_path / "tokens_base64")
    )
    return store


@pytest.fixture
def config():
    return GarminConfig(garmin_email="user@example.com", garmin_password="secret")


def _install_fake_garmin(monkeypatch, login_side_effect=None, dump_side_effect=None):
    """Replace the Garmin class in the client module with a mock and return the instance."""
    instance = MagicMock()
    if login_side_effect is not None:
        instance.login.side_effect = login_side_effect
    instance.client.dumps.return_value = "base64-token-blob"

    def _dump(dir_path):
        """Write token files the way client.dump() does, into whatever dir it is given.

        When *dump_side_effect* is set the first file is written before the failure, which
        is how a real mid-dump error behaves: both files are truncated and rewritten in
        sequence, so a failure between them leaves the pair inconsistent.
        """
        target = Path(dir_path)
        target.mkdir(parents=True, exist_ok=True)
        (target / "oauth1_token.json").write_text('{"oauth_token": "fresh-1"}')
        if dump_side_effect is not None:
            raise dump_side_effect
        (target / "oauth2_token.json").write_text('{"access_token": "fresh-2"}')

    instance.client.dump.side_effect = _dump
    monkeypatch.setattr(client_module, "Garmin", MagicMock(return_value=instance))
    return instance


def test_token_login_persists_refreshed_tokens(monkeypatch, tokenstore, config):
    """A successful token login must write the (possibly refreshed) tokens back."""
    garmin = _install_fake_garmin(monkeypatch)

    result = init_garmin_client(config)

    assert result is garmin
    garmin.login.assert_called_once_with(str(tokenstore))
    # The bug: this write never happened on the token path, so the refreshed OAuth2 token
    # was discarded and re-exchanged on every single call. Assert on the resulting files
    # rather than on the dump target, which is a staging directory.
    assert garmin.client.dump.call_count == 1
    assert (tokenstore / "oauth2_token.json").read_text() == '{"access_token": "fresh-2"}'
    assert (tokenstore / "oauth1_token.json").read_text() == '{"oauth_token": "fresh-1"}'


def test_client_is_cached_between_calls(monkeypatch, tokenstore, config):
    """Repeated calls reuse one client instead of re-authenticating each time."""
    garmin = _install_fake_garmin(monkeypatch)

    first = init_garmin_client(config)
    second = init_garmin_client(config)

    assert first is second
    assert garmin.login.call_count == 1


def test_force_refresh_reauthenticates(monkeypatch, tokenstore, config):
    """force_refresh bypasses the cache."""
    garmin = _install_fake_garmin(monkeypatch)

    init_garmin_client(config)
    init_garmin_client(config, force_refresh=True)

    assert garmin.login.call_count == 2


def test_interactive_mfa_caller_bypasses_cache(monkeypatch, tokenstore, config):
    """Passing prompt_mfa means the caller is deliberately re-authenticating."""
    garmin = _install_fake_garmin(monkeypatch)

    init_garmin_client(config)
    init_garmin_client(config, prompt_mfa=lambda: "123456")

    assert garmin.login.call_count == 2


def test_rate_limit_is_reported_as_rate_limit(monkeypatch, tokenstore, config):
    """HTTP 429 must surface as GarminRateLimitError, not as a credentials problem."""
    _install_fake_garmin(
        monkeypatch,
        login_side_effect=GarminConnectTooManyRequestsError("429 Client Error: Too Many Requests"),
    )

    result = init_garmin_client(config)

    assert result is None
    error = get_last_auth_error()
    assert isinstance(error, GarminRateLimitError)
    assert "rate limit" in str(error).lower()


def test_rate_limit_does_not_fall_back_to_credential_login(monkeypatch, tokenstore, config):
    """A 429 on the token path must not trigger a second request to the same endpoint."""
    garmin = _install_fake_garmin(
        monkeypatch,
        login_side_effect=GarminConnectTooManyRequestsError("429 Client Error: Too Many Requests"),
    )

    assert init_garmin_client(config) is None

    # Exactly one login attempt: the token login. A credential fallback would be a second
    # call against the endpoint that is already refusing us, extending the block.
    assert garmin.login.call_count == 1


def test_rate_limit_triggers_cooldown(monkeypatch, tokenstore, config):
    """While rate limited the server must stop attempting logins — retries extend the block."""
    garmin = _install_fake_garmin(
        monkeypatch,
        login_side_effect=GarminConnectTooManyRequestsError("429 Client Error: Too Many Requests"),
    )

    assert init_garmin_client(config) is None
    assert garmin.login.call_count == 1

    # Second call during the cooldown window must not touch the network at all.
    assert init_garmin_client(config) is None
    assert garmin.login.call_count == 1

    assert isinstance(get_last_auth_error(), GarminRateLimitError)


def test_cooldown_expires(monkeypatch, tokenstore, config):
    """Once the cooldown has elapsed, a login is attempted again."""
    garmin = _install_fake_garmin(
        monkeypatch,
        login_side_effect=GarminConnectTooManyRequestsError("429 Client Error: Too Many Requests"),
    )

    assert init_garmin_client(config) is None
    assert garmin.login.call_count == 1

    # Jump past the cooldown window.
    monkeypatch.setattr(
        client_module.time,
        "monotonic",
        lambda: client_module._rate_limited_until + 1,
    )

    assert init_garmin_client(config) is None
    assert garmin.login.call_count == 2


def test_failed_persist_leaves_existing_tokens_intact(monkeypatch, tokenstore, config):
    """A dump that blows up must not damage the tokens already on disk.

    dump() truncates both files in place, so a failure mid-write used to be able to leave a
    half-written token behind. Staging the write makes the old pair survive.
    """
    (tokenstore / "oauth1_token.json").write_text('{"oauth_token": "existing-1"}')
    (tokenstore / "oauth2_token.json").write_text('{"access_token": "existing-2"}')
    garmin = _install_fake_garmin(monkeypatch, dump_side_effect=OSError("disk full"))

    # The login itself still succeeds — persistence is best effort.
    assert init_garmin_client(config) is garmin

    # Both files must still be the *old* pair. Writing straight into the store would have
    # replaced oauth1 and left oauth2 stale, i.e. a mismatched pair that fails to resume.
    assert (tokenstore / "oauth1_token.json").read_text() == '{"oauth_token": "existing-1"}'
    assert (tokenstore / "oauth2_token.json").read_text() == '{"access_token": "existing-2"}'


def test_persist_leaves_no_staging_directories(monkeypatch, tokenstore, config):
    """The staging directory must be cleaned up on both the success and failure paths."""
    _install_fake_garmin(monkeypatch)
    assert init_garmin_client(config) is not None

    reset_client_cache()
    _install_fake_garmin(monkeypatch, dump_side_effect=OSError("disk full"))
    init_garmin_client(config)

    leftovers = list(tokenstore.parent.glob(".garmintokens-tmp-*")) + list(
        tokenstore.parent.glob(".*.tmp")
    )
    assert leftovers == []


def test_base64_token_file_is_written(monkeypatch, tokenstore, config, tmp_path):
    """The base64 blob is written too, and lands as a complete file."""
    _install_fake_garmin(monkeypatch)

    assert init_garmin_client(config) is not None

    assert (tmp_path / "tokens_base64").read_text() == "base64-token-blob"


def test_failed_login_is_not_cached(monkeypatch, tokenstore, config):
    """A failed authentication must not poison the cache with None forever."""
    _install_fake_garmin(monkeypatch, login_side_effect=RuntimeError("boom"))

    assert init_garmin_client(config) is None

    # A later call (no cooldown involved for a generic failure) must try again.
    garmin = _install_fake_garmin(monkeypatch)
    assert init_garmin_client(config) is garmin
