"""End-to-end tests for the single-user OAuth authorization server.

These run the real HTTP app (routes, PKCE verification, token issuance) over
an actual socket and drive it with plain HTTP requests - there's no external
service to mock at a boundary here, since the whole point is that this
authorization server has no third-party dependency.
"""

import base64
import hashlib
import os
import secrets
import threading
import time

import httpx
import pytest

TEST_PORT = 8765
BASE_URL = f"http://127.0.0.1:{TEST_PORT}"
OWNER_PASSWORD = "correct-horse-battery-staple"
REDIRECT_URI = "http://localhost:9999/callback"


@pytest.fixture(scope="module")
def live_server():
    env_vars = {
        "MCP_TRANSPORT": "http",
        "PORT": str(TEST_PORT),
        "OAUTH_OWNER_PASSWORD": OWNER_PASSWORD,
        "PUBLIC_BASE_URL": BASE_URL,
    }
    previous = {key: os.environ.get(key) for key in env_vars}
    previous["MCP_AUTH_TOKEN"] = os.environ.get("MCP_AUTH_TOKEN")
    os.environ.update(env_vars)
    os.environ.pop("MCP_AUTH_TOKEN", None)

    import garmin_connect_mcp.server as server_module

    thread = threading.Thread(target=server_module.main, daemon=True)
    thread.start()

    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            httpx.get(f"{BASE_URL}/health", timeout=1)
            break
        except httpx.TransportError:
            time.sleep(0.2)
    else:
        raise RuntimeError("server did not start in time")

    with httpx.Client(base_url=BASE_URL, timeout=5, follow_redirects=False) as client:
        yield client

    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def register_client(client: httpx.Client) -> str:
    response = client.post(
        "/register",
        json={"redirect_uris": [REDIRECT_URI], "token_endpoint_auth_method": "none"},
    )
    assert response.status_code == 201
    return response.json()["client_id"]


def start_authorization(client: httpx.Client, client_id: str, challenge: str, state: str) -> str:
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        },
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{BASE_URL}/oauth/login?request_id=")
    return location.split("request_id=")[1]


def obtain_auth_code(client: httpx.Client, verifier_challenge=None) -> tuple[str, str, str]:
    """Registers a client, completes the login flow, and returns (code, client_id, verifier)."""
    client_id = register_client(client)
    verifier, challenge = verifier_challenge or pkce_pair()
    request_id = start_authorization(client, client_id, challenge, state="test-state")

    response = client.post(
        "/oauth/login", data={"request_id": request_id, "password": OWNER_PASSWORD}
    )
    assert response.status_code == 302
    redirect = response.headers["location"]
    assert redirect.startswith(REDIRECT_URI)
    assert "state=test-state" in redirect
    code = redirect.split("code=")[1].split("&")[0]
    return code, client_id, verifier


def test_discovery_metadata_advertises_pkce_and_dcr(live_server):
    response = live_server.get("/.well-known/oauth-authorization-server")

    assert response.status_code == 200
    metadata = response.json()
    assert metadata["authorization_endpoint"] == f"{BASE_URL}/authorize"
    assert metadata["token_endpoint"] == f"{BASE_URL}/token"
    assert metadata["registration_endpoint"] == f"{BASE_URL}/register"
    assert metadata["code_challenge_methods_supported"] == ["S256"]
    assert "authorization_code" in metadata["grant_types_supported"]
    assert "refresh_token" in metadata["grant_types_supported"]


def test_protected_resource_metadata_points_back_at_this_server(live_server):
    response = live_server.get("/.well-known/oauth-protected-resource/mcp")

    assert response.status_code == 200
    metadata = response.json()
    assert metadata["resource"] == f"{BASE_URL}/mcp"
    assert metadata["authorization_servers"] == [f"{BASE_URL}/"]


def test_unauthenticated_mcp_request_gets_401_with_resource_metadata(live_server):
    response = live_server.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Accept": "application/json, text/event-stream"},
    )

    assert response.status_code == 401
    www_authenticate = response.headers["www-authenticate"]
    assert www_authenticate.startswith("Bearer ")
    assert f'resource_metadata="{BASE_URL}/.well-known/oauth-protected-resource/mcp"' in (
        www_authenticate
    )


def test_dynamic_client_registration_issues_a_client_id_with_no_secret(live_server):
    response = live_server.post(
        "/register",
        json={"redirect_uris": [REDIRECT_URI], "token_endpoint_auth_method": "none"},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["client_id"]
    assert "client_secret" not in body


def test_authorize_redirects_to_password_prompt_not_straight_to_client(live_server):
    client_id = register_client(live_server)
    _, challenge = pkce_pair()

    request_id = start_authorization(live_server, client_id, challenge, state="s1")

    login_page = live_server.get(f"/oauth/login?request_id={request_id}")
    assert login_page.status_code == 200
    assert "password" in login_page.text.lower()


def test_wrong_password_is_rejected(live_server):
    client_id = register_client(live_server)
    _, challenge = pkce_pair()
    request_id = start_authorization(live_server, client_id, challenge, state="s2")

    response = live_server.post(
        "/oauth/login", data={"request_id": request_id, "password": "not-the-password"}
    )

    assert response.status_code == 401


def test_full_authorization_code_flow_issues_working_tokens(live_server):
    code, client_id, verifier = obtain_auth_code(live_server)

    response = live_server.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
    )

    assert response.status_code == 200
    tokens = response.json()
    assert tokens["token_type"] == "Bearer"
    assert tokens["access_token"]
    assert tokens["refresh_token"]

    mcp_response = live_server.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {tokens['access_token']}",
        },
    )
    assert mcp_response.status_code != 401


def test_authorization_code_cannot_be_replayed(live_server):
    code, client_id, verifier = obtain_auth_code(live_server)
    token_request = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier,
    }
    first = live_server.post("/token", data=token_request)
    assert first.status_code == 200

    second = live_server.post("/token", data=token_request)
    assert second.status_code == 401
    assert second.json()["error"] == "invalid_grant"


def test_wrong_pkce_verifier_is_rejected(live_server):
    code, client_id, _correct_verifier = obtain_auth_code(live_server)

    response = live_server.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": "totally-wrong-verifier",
        },
    )

    assert response.status_code >= 400


def test_refresh_token_grant_issues_a_new_access_token(live_server):
    code, client_id, verifier = obtain_auth_code(live_server)
    tokens = live_server.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
    ).json()

    response = live_server.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )

    assert response.status_code == 200
    refreshed = response.json()
    assert refreshed["access_token"] != tokens["access_token"]


def test_expired_or_unknown_request_id_shows_a_clear_message_not_a_crash(live_server):
    response = live_server.get("/oauth/login?request_id=does-not-exist")

    assert response.status_code == 400
    assert "expired" in response.text.lower()
