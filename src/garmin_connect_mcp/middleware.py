"""Middleware for Garmin Connect MCP server.

This module provides middleware components that run before tool execution.
"""

from collections.abc import Callable
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext

from .auth import load_config, validate_credentials
from .client import GarminClientWrapper, get_last_auth_error, init_garmin_client


class ConfigMiddleware(Middleware):
    """Middleware that initializes Garmin client for all tool calls.

    This middleware:
    1. Loads the Garmin config from environment variables
    2. Validates that credentials are properly configured
    3. Initializes the Garmin client
    4. Injects the client into the context state for tools to access via ctx.get_state("client")
    5. Raises ToolError if authentication fails
    """

    async def on_call_tool(self, context: MiddlewareContext, call_next: Callable[..., Any]):
        """Initialize Garmin client before every tool call."""
        # Load and validate configuration
        config = load_config()

        if not validate_credentials(config):
            raise ToolError(
                "Garmin credentials not configured. "
                "Please run 'garmin-connect-mcp auth' to set up authentication."
            )

        # Initialize Garmin client
        client = init_garmin_client(config)
        if client is None:
            # Report the actual reason. Blaming the credentials unconditionally sends a
            # rate limit (HTTP 429) down the wrong diagnostic path entirely.
            error = get_last_auth_error()
            if error is not None:
                raise ToolError(str(error))
            raise ToolError(
                "Failed to initialize Garmin client. "
                "Please run 'garmin-connect-mcp auth' to authenticate interactively. "
                "If the problem persists, check your Garmin credentials."
            )

        client_wrapper = GarminClientWrapper(client)

        # Inject client into context state for tools to access
        if context.fastmcp_context:
            await context.fastmcp_context.set_state(
                "client",
                client_wrapper,
                serializable=False,
            )

        # Continue to the tool execution
        return await call_next(context)
