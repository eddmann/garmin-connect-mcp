"""Tests for transport/auth configuration used when hosting remotely (e.g. Railway)."""

import pytest

from garmin_connect_mcp.runtime import (
    build_auth_provider,
    resolve_http_target,
    resolve_transport,
)


def test_resolve_transport_defaults_to_stdio():
    assert resolve_transport({}) == "stdio"


def test_resolve_transport_reads_env_var():
    assert resolve_transport({"MCP_TRANSPORT": "http"}) == "http"


def test_resolve_transport_is_case_insensitive():
    assert resolve_transport({"MCP_TRANSPORT": "HTTP"}) == "http"


def test_resolve_transport_rejects_unknown_value():
    with pytest.raises(ValueError, match="unknown-thing"):
        resolve_transport({"MCP_TRANSPORT": "unknown-thing"})


def test_resolve_http_target_defaults():
    target = resolve_http_target({})
    assert target.host == "0.0.0.0"
    assert target.port == 8000


def test_resolve_http_target_honours_platform_port():
    target = resolve_http_target({"PORT": "12345"})
    assert target.port == 12345


def test_resolve_http_target_honours_host_override():
    target = resolve_http_target({"HOST": "127.0.0.1", "PORT": "9000"})
    assert target.host == "127.0.0.1"
    assert target.port == 9000


def test_build_auth_provider_returns_none_without_token():
    assert build_auth_provider({}) is None


async def test_build_auth_provider_verifies_configured_token():
    provider = build_auth_provider({"MCP_AUTH_TOKEN": "secret-token"})

    assert provider is not None
    assert await provider.verify_token("secret-token") is not None
    assert await provider.verify_token("wrong-token") is None
