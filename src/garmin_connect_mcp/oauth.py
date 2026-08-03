"""Minimal single-user OAuth 2.1 authorization server for the MCP HTTP transport.

Claude's remote connector UI requires a real OAuth authorization code + PKCE
flow (a plain bearer token has no login step for it to drive). This provides
just enough of an authorization server to satisfy that - dynamic client
registration (RFC 7591) so Claude can register itself automatically, and a
password-gated consent screen so only whoever knows the owner password can
ever complete a login - without delegating to a third-party identity provider.

Everything (registered clients, pending logins, auth codes, tokens) lives in
memory only. Restarting the process invalidates all of it: connected clients
will need to reconnect (Claude will normally prompt to reauthorize once its
refresh token is rejected).
"""

import secrets
import time
from dataclasses import dataclass

from fastmcp.server.auth.auth import OAuthProvider
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

AUTH_CODE_EXPIRY_SECONDS = 5 * 60
ACCESS_TOKEN_EXPIRY_SECONDS = 60 * 60
PENDING_AUTHORIZATION_EXPIRY_SECONDS = 10 * 60

LOGIN_PATH = "/oauth/login"


@dataclass
class _PendingAuthorization:
    client: OAuthClientInformationFull
    params: AuthorizationParams
    expires_at: float


class SingleUserOAuthProvider(OAuthProvider):
    """An OAuth authorization server that only ever authorizes one person.

    Any OAuth client may dynamically register itself (Claude does this
    automatically on first connect); each one still has to pass the password
    prompt at ``/oauth/login`` before a token is ever issued to it.
    """

    def __init__(self, *, base_url: str, owner_password: str):
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
        )
        self.owner_password = owner_password

        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.pending_authorizations: dict[str, _PendingAuthorization] = {}
        self.auth_codes: dict[str, AuthorizationCode] = {}
        self.access_tokens: dict[str, AccessToken] = {}
        self.refresh_tokens: dict[str, RefreshToken] = {}
        self._access_to_refresh: dict[str, str] = {}
        self._refresh_to_access: dict[str, str] = {}

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path)
        routes.append(Route(LOGIN_PATH, endpoint=self._handle_login, methods=["GET", "POST"]))
        return routes

    # -- Dynamic client registration (RFC 7591) --------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if client_info.client_id is None:
            raise ValueError("client_id is required for client registration")
        self.clients[client_info.client_id] = client_info

    # -- Authorization: redirect to our own password prompt instead of
    # -- auto-approving, so only the owner can ever complete a login.
    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if client.client_id is None:
            raise AuthorizeError(error="invalid_request", error_description="Client ID is required")

        request_id = secrets.token_urlsafe(24)
        self.pending_authorizations[request_id] = _PendingAuthorization(
            client=client,
            params=params,
            expires_at=time.time() + PENDING_AUTHORIZATION_EXPIRY_SECONDS,
        )
        return f"{str(self.base_url).rstrip('/')}{LOGIN_PATH}?request_id={request_id}"

    async def _handle_login(self, request: Request) -> Response:
        if request.method == "GET":
            request_id = request.query_params.get("request_id", "")
        else:
            form = await request.form()
            request_id = str(form.get("request_id", ""))

        pending = self.pending_authorizations.get(request_id)
        if pending is None or pending.expires_at < time.time():
            self.pending_authorizations.pop(request_id, None)
            return HTMLResponse(
                self._page("This sign-in link has expired. Please try connecting again."),
                status_code=400,
            )

        if request.method == "GET":
            return HTMLResponse(self._login_page(request_id))

        form = await request.form()
        password = str(form.get("password", ""))
        if not secrets.compare_digest(password, self.owner_password):
            return HTMLResponse(
                self._login_page(request_id, error="Incorrect password."), status_code=401
            )

        del self.pending_authorizations[request_id]

        auth_code_value = f"garmin_mcp_{secrets.token_hex(24)}"
        self.auth_codes[auth_code_value] = AuthorizationCode(
            code=auth_code_value,
            client_id=pending.client.client_id,  # type: ignore[arg-type]
            redirect_uri=pending.params.redirect_uri,
            redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
            scopes=pending.params.scopes or [],
            expires_at=time.time() + AUTH_CODE_EXPIRY_SECONDS,
            code_challenge=pending.params.code_challenge,
            resource=pending.params.resource,
        )

        redirect_url = construct_redirect_uri(
            str(pending.params.redirect_uri), code=auth_code_value, state=pending.params.state
        )
        return RedirectResponse(url=redirect_url, status_code=302)

    @staticmethod
    def _page(body: str) -> str:
        return f"""<!doctype html>
<html>
<head><title>Garmin Connect MCP</title></head>
<body style="font-family: system-ui, sans-serif; max-width: 380px; margin: 4rem auto;">
{body}
</body>
</html>"""

    @classmethod
    def _login_page(cls, request_id: str, error: str | None = None) -> str:
        error_html = f'<p style="color:#b00020">{error}</p>' if error else ""
        return cls._page(f"""
<h2>Garmin Connect MCP</h2>
<p>Enter the owner password to allow this app to connect to your Garmin data.</p>
{error_html}
<form method="POST">
  <input type="hidden" name="request_id" value="{request_id}">
  <input type="password" name="password" placeholder="Password" autofocus
         style="width:100%; padding:0.5rem; font-size:1rem; box-sizing:border-box;">
  <button type="submit" style="margin-top:1rem; padding:0.5rem 1rem;">Sign in</button>
</form>""")

    # -- Authorization code exchange -------------------------------------
    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        auth_code = self.auth_codes.get(authorization_code)
        if auth_code is None or auth_code.client_id != client.client_id:
            return None
        if auth_code.expires_at < time.time():
            del self.auth_codes[authorization_code]
            return None
        return auth_code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if authorization_code.code not in self.auth_codes:
            raise TokenError("invalid_grant", "Authorization code not found or already used.")
        del self.auth_codes[authorization_code.code]
        return self._issue_tokens(client, authorization_code.scopes)

    # -- Refresh tokens ----------------------------------------------------
    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        token = self.refresh_tokens.get(refresh_token)
        if token is None or token.client_id != client.client_id:
            return None
        return token

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        self._revoke(refresh_token_str=refresh_token.token)
        return self._issue_tokens(client, scopes or refresh_token.scopes)

    # -- Access tokens -----------------------------------------------------
    async def load_access_token(self, token: str) -> AccessToken | None:
        access_token = self.access_tokens.get(token)
        if access_token is None:
            return None
        if access_token.expires_at is not None and access_token.expires_at < time.time():
            self._revoke(access_token_str=token)
            return None
        return access_token

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if isinstance(token, AccessToken):
            self._revoke(access_token_str=token.token)
        else:
            self._revoke(refresh_token_str=token.token)

    # -- Internals ----------------------------------------------------------
    def _issue_tokens(self, client: OAuthClientInformationFull, scopes: list[str]) -> OAuthToken:
        access_token_value = f"garmin_mcp_at_{secrets.token_hex(32)}"
        refresh_token_value = f"garmin_mcp_rt_{secrets.token_hex(32)}"
        expires_at = int(time.time() + ACCESS_TOKEN_EXPIRY_SECONDS)

        self.access_tokens[access_token_value] = AccessToken(
            token=access_token_value,
            client_id=client.client_id,  # type: ignore[arg-type]
            scopes=scopes,
            expires_at=expires_at,
        )
        self.refresh_tokens[refresh_token_value] = RefreshToken(
            token=refresh_token_value,
            client_id=client.client_id,  # type: ignore[arg-type]
            scopes=scopes,
            expires_at=None,
        )
        self._access_to_refresh[access_token_value] = refresh_token_value
        self._refresh_to_access[refresh_token_value] = access_token_value

        return OAuthToken(
            access_token=access_token_value,
            token_type="Bearer",
            expires_in=ACCESS_TOKEN_EXPIRY_SECONDS,
            refresh_token=refresh_token_value,
            scope=" ".join(scopes),
        )

    def _revoke(
        self, access_token_str: str | None = None, refresh_token_str: str | None = None
    ) -> None:
        if access_token_str:
            self.access_tokens.pop(access_token_str, None)
            associated_refresh = self._access_to_refresh.pop(access_token_str, None)
            if associated_refresh:
                self.refresh_tokens.pop(associated_refresh, None)
                self._refresh_to_access.pop(associated_refresh, None)

        if refresh_token_str:
            self.refresh_tokens.pop(refresh_token_str, None)
            associated_access = self._refresh_to_access.pop(refresh_token_str, None)
            if associated_access:
                self.access_tokens.pop(associated_access, None)
                self._access_to_refresh.pop(associated_access, None)
