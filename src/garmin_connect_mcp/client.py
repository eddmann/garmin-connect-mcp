"""Garmin Connect API client wrapper with error handling."""

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

from .auth import GarminConfig, get_token_base64_path, get_token_store, is_inline_token_data


class GarminAPIError(Exception):
    """Custom exception for Garmin API errors."""

    def __init__(self, message: str, original_error: Exception | None = None):
        self.message = message
        self.original_error = original_error
        super().__init__(self.message)


class GarminRateLimitError(GarminAPIError):
    """Exception raised when rate limit is exceeded (HTTP 429)."""

    def __init__(self, original_error: Exception | None = None):
        super().__init__(
            "Rate limit exceeded. Please wait a few minutes before trying again.",
            original_error=original_error,
        )


class GarminNotFoundError(GarminAPIError):
    """Exception raised when resource is not found (HTTP 404)."""

    def __init__(self, resource: str = "Resource", original_error: Exception | None = None):
        super().__init__(
            f"{resource} not found. Please check the ID or date and try again.",
            original_error=original_error,
        )


class GarminAuthenticationError(GarminAPIError):
    """Exception raised when authentication fails (HTTP 401/403)."""

    def __init__(self, original_error: Exception | None = None):
        super().__init__(
            "Authentication failed. Please run 'garmin-connect-mcp auth' to re-authenticate.",
            original_error=original_error,
        )


def init_garmin_client(
    config: GarminConfig, prompt_mfa: Callable[[], str] | None = None
) -> Garmin | None:
    """
    Initialize and authenticate Garmin client.

    Follows the authentication pattern from the original garmin_mcp project:
    1. Try token-based login first
    2. Fall back to credential-based login with MFA support
    3. Persist tokens for future use

    Args:
        config: Garmin configuration with credentials
        prompt_mfa: Optional callback for interactive MFA prompts. Only pass this from
            interactive setup flows, not MCP runtime.

    Returns:
        Authenticated Garmin client or None on failure
    """
    try:
        tokenstore = get_token_store()
        token_base64_path = get_token_base64_path()

        # Try token-based login first: a token directory, then a base64 dump (as a
        # file, or supplied directly via GARMINTOKENS_BASE64 for headless deployments
        # like Railway, whose filesystem doesn't persist tokens between restarts).
        try:
            token_path = Path(tokenstore)
            if token_path.exists() and any(token_path.iterdir()):
                garmin = Garmin()
                garmin.login(tokenstore)
                print("Logged in using token data from directory.", file=sys.stderr)
                return garmin

            base64_tokens = None
            if is_inline_token_data(token_base64_path):
                base64_tokens = token_base64_path
            elif Path(token_base64_path).is_file():
                base64_tokens = Path(token_base64_path).read_text().strip()

            if base64_tokens:
                garmin = Garmin()
                garmin.login(base64_tokens)
                print("Logged in using base64 token data.", file=sys.stderr)
                return garmin

            raise FileNotFoundError("No tokens found")

        except (
            FileNotFoundError,
            GarminConnectAuthenticationError,
            GarminConnectConnectionError,
        ) as e:
            # Token login failed, try credential login
            print(f"Token login failed: {e}. Attempting credential-based login...", file=sys.stderr)

            # Create Garmin client with credentials. MFA prompts are only enabled when
            # an interactive caller explicitly supplies a callback.
            garmin = Garmin(
                email=config.garmin_email,
                password=config.garmin_password,
                prompt_mfa=prompt_mfa,
            )

            # Attempt credential-based login.
            garmin.login()

            # Save tokens for future use
            garmin.client.dump(tokenstore)
            print(f"OAuth tokens saved to directory: {tokenstore}", file=sys.stderr)

            # Also save base64 encoded tokens, unless GARMINTOKENS_BASE64 was itself
            # set to inline token data rather than a file path to write to.
            if not is_inline_token_data(token_base64_path):
                Path(token_base64_path).write_text(garmin.client.dumps())
                print(f"OAuth tokens encoded as base64: {token_base64_path}", file=sys.stderr)

            return garmin

    except GarminConnectAuthenticationError as err:
        print(f"Authentication error: {err}", file=sys.stderr)
        return None

    except GarminConnectTooManyRequestsError as err:
        print(f"Rate limit error: {err}", file=sys.stderr)
        return None

    except Exception as err:
        print(f"Unexpected error during login: {err}", file=sys.stderr)
        import traceback

        traceback.print_exc(file=sys.stderr)
        return None


class GarminClientWrapper:
    """Wrapper around Garmin client for consistent error handling."""

    def __init__(self, client: Garmin):
        self.client = client

    def safe_call(self, method_name: str, *args, **kwargs) -> Any:
        """
        Safely call a Garmin client method with error handling.

        This method uses `Any` as the return type because it dynamically proxies calls
        to the external garminconnect library, which doesn't have type stubs. The actual
        return type depends on which Garmin API method is called.

        Args:
            method_name: Name of the Garmin client method to call
            *args: Positional arguments for the method
            **kwargs: Keyword arguments for the method

        Returns:
            Method result or raises GarminAPIError

        Raises:
            GarminAuthenticationError: Authentication failed (401/403)
            GarminNotFoundError: Resource not found (404)
            GarminRateLimitError: Rate limit exceeded (429)
            GarminAPIError: Other API errors
        """
        try:
            method = getattr(self.client, method_name)
            return method(*args, **kwargs)
        except AttributeError as e:
            raise GarminAPIError(
                f"Method '{method_name}' not found on Garmin client", original_error=e
            ) from e
        except GarminConnectAuthenticationError as e:
            raise GarminAuthenticationError(original_error=e) from e
        except GarminConnectTooManyRequestsError as e:
            raise GarminRateLimitError(original_error=e) from e
        except GarminConnectConnectionError as e:
            # Parse HTTP status code from error
            error_str = str(e)
            if "429" in error_str or "Too Many Requests" in error_str:
                raise GarminRateLimitError(original_error=e) from e
            elif "404" in error_str or "Not Found" in error_str:
                raise GarminNotFoundError(original_error=e) from e
            elif "401" in error_str or "403" in error_str or "Unauthorized" in error_str:
                raise GarminAuthenticationError(original_error=e) from e
            else:
                raise GarminAPIError(f"Garmin API error: {str(e)}", original_error=e) from e
        except Exception as e:
            raise GarminAPIError(f"Unexpected error: {str(e)}", original_error=e) from e
