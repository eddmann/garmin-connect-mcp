"""Tests for client initialization, token persistence and rate-limit handling.

Regression cover for the 2026-08-22 incident: the token-login path never wrote the
refreshed OAuth2 token back to disk, so every tool call re-ran the OAuth1->OAuth2 exchange
and Garmin eventually answered HTTP 429 — which was then reported as a credentials problem.
"""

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


def _install_fake_garmin(monkeypatch, login_side_effect=None):
    """Replace the Garmin class in the client module with a mock and return it."""
    instance = MagicMock()
    if login_side_effect is not None:
        instance.login.side_effect = login_side_effect
    instance.garth.dumps.return_value = "base64-token-blob"
    factory = MagicMock(return_value=instance)
    monkeypatch.setattr(client_module, "Garmin", factory)
    return instance


def test_token_login_persists_refreshed_tokens(monkeypatch, tokenstore, config):
    """A successful token login must write the (possibly refreshed) tokens back."""
    garmin = _install_fake_garmin(monkeypatch)

    result = init_garmin_client(config)

    assert result is garmin
    garmin.login.assert_called_once_with(str(tokenstore))
    # The bug: this dump never happened on the token path, so the refreshed OAuth2 token
    # was discarded and re-exchanged on every single call.
    garmin.garth.dump.assert_called_once_with(str(tokenstore))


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


def test_failed_login_is_not_cached(monkeypatch, tokenstore, config):
    """A failed authentication must not poison the cache with None forever."""
    _install_fake_garmin(monkeypatch, login_side_effect=RuntimeError("boom"))

    assert init_garmin_client(config) is None

    # A later call (no cooldown involved for a generic failure) must try again.
    garmin = _install_fake_garmin(monkeypatch)
    assert init_garmin_client(config) is garmin
