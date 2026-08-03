"""Transport and auth configuration for running the MCP server locally or as a hosted service.

Local usage (uvx, Claude Desktop) runs over stdio and needs no configuration here.
Remote hosting (e.g. Railway) sets MCP_TRANSPORT=http so the server listens on a
port instead, using PORT (set automatically by most PaaS platforms) or HOST/PORT
for the bind address.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass

SUPPORTED_HTTP_TRANSPORTS = {"http", "streamable-http", "sse"}
SUPPORTED_TRANSPORTS = {"stdio", *SUPPORTED_HTTP_TRANSPORTS}


@dataclass(frozen=True)
class HttpTarget:
    """Host/port to bind an HTTP-based transport to."""

    host: str
    port: int


def resolve_transport(env: Mapping[str, str] | None = None) -> str:
    """Determine which MCP transport to run, defaulting to stdio for local use."""
    env = env if env is not None else os.environ
    transport = env.get("MCP_TRANSPORT", "stdio").strip().lower()
    if transport not in SUPPORTED_TRANSPORTS:
        raise ValueError(
            f"Unsupported MCP_TRANSPORT: {transport!r} (expected one of {sorted(SUPPORTED_TRANSPORTS)})"
        )
    return transport


def resolve_http_target(env: Mapping[str, str] | None = None) -> HttpTarget:
    """Determine the host/port for HTTP-based transports, honouring Railway's PORT."""
    env = env if env is not None else os.environ
    host = env.get("HOST", "0.0.0.0")
    port = int(env.get("PORT", env.get("FASTMCP_PORT", "8000")))
    return HttpTarget(host=host, port=port)


def build_auth_provider(env: Mapping[str, str] | None = None):
    """Build a bearer-token auth provider from MCP_AUTH_TOKEN, if configured.

    Auth is only enforced for HTTP-based transports; stdio sessions bypass it
    entirely, so local uvx/Docker usage is unaffected whether or not this is set.
    """
    env = env if env is not None else os.environ
    token = env.get("MCP_AUTH_TOKEN")
    if not token:
        return None

    from fastmcp.server.auth import StaticTokenVerifier

    return StaticTokenVerifier(tokens={token: {"client_id": "garmin-connect-mcp"}})
