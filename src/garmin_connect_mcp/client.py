"""Garmin Connect API client wrapper with error handling."""

import os
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)

from .auth import GarminConfig, get_token_base64_path, get_token_store

# Seconds to stop attempting logins after Garmin returns HTTP 429. Every attempt while
# rate limited extends the block, so the client must back off instead of retrying.
RATE_LIMIT_COOLDOWN_SECONDS = 900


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


_cached_client: Garmin | None = None
_last_auth_error: GarminAPIError | None = None
_rate_limited_until: float = 0.0
_client_lock = threading.RLock()


def get_last_auth_error() -> GarminAPIError | None:
    """Return the error from the most recent failed client initialization, if any."""
    return _last_auth_error


def reset_client_cache() -> None:
    """Drop the cached client, the cached error and any rate-limit cooldown."""
    global _cached_client, _last_auth_error, _rate_limited_until
    with _client_lock:
        _cached_client = None
        _last_auth_error = None
        _rate_limited_until = 0.0


def _atomic_write_text(path: Path, content: str) -> None:
    """Write *content* to *path* so a concurrent reader sees old or new, never half."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _persist_tokens(garmin: Garmin, tokenstore: str) -> None:
    """
    Write the current OAuth tokens back to disk.

    This must run after a token-based login too, not only after a credential login:
    garth transparently exchanges the OAuth1 token for a fresh OAuth2 token whenever the
    stored one has expired, and that exchange is rate limited by Garmin. Without writing
    the refreshed token back, every login repeats the exchange and the server eventually
    collects an HTTP 429.

    The write is staged in a temporary directory and swapped in with os.replace(), because
    dump() truncates and rewrites both token files in place. Several MCP server processes
    can cold-start simultaneously, and an interleaved write would leave a torn token file
    behind, which presents as a fresh authentication failure rather than as the corruption
    it is.
    """
    staging: Path | None = None
    try:
        store = Path(tokenstore)
        store.mkdir(parents=True, exist_ok=True)

        # Stage alongside the store so the final os.replace() stays on one filesystem.
        staging = Path(tempfile.mkdtemp(dir=store.parent, prefix=".garmintokens-tmp-"))
        garmin.client.dump(str(staging))
        for produced in sorted(staging.iterdir()):
            if produced.is_file():
                os.replace(produced, store / produced.name)

        _atomic_write_text(Path(get_token_base64_path()), garmin.client.dumps())
    except Exception as err:  # persistence is best effort — never fail a working login
        print(f"Warning: could not persist refreshed tokens: {err}", file=sys.stderr)
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def init_garmin_client(
    config: GarminConfig,
    prompt_mfa: Callable[[], str] | None = None,
    force_refresh: bool = False,
) -> Garmin | None:
    """
    Return an authenticated Garmin client, reusing the one from previous calls.

    The client is cached for the lifetime of the process. Authenticating on every tool
    call runs one OAuth1->OAuth2 exchange per request, and Garmin rate limits that
    endpoint; one client per process refreshes at most once per OAuth2 lifetime instead.

    Args:
        config: Garmin configuration with credentials
        prompt_mfa: Optional callback for interactive MFA prompts. Only pass this from
            interactive setup flows, not MCP runtime. Supplying it always forces a fresh
            login, because such a caller is deliberately re-authenticating.
        force_refresh: Discard the cached client and authenticate again

    Returns:
        Authenticated Garmin client, or None on failure. On failure the reason is
        available via get_last_auth_error().
    """
    global _cached_client

    with _client_lock:
        if force_refresh or prompt_mfa is not None:
            _cached_client = None

        if _cached_client is not None:
            return _cached_client

        # Back off while Garmin is rate limiting us — retrying extends the block.
        remaining = _rate_limited_until - time.monotonic()
        if remaining > 0:
            print(
                f"Skipping login: rate limited by Garmin, {int(remaining)}s of cooldown left.",
                file=sys.stderr,
            )
            return None

        _cached_client = _authenticate(config, prompt_mfa)
        return _cached_client


def _authenticate(
    config: GarminConfig, prompt_mfa: Callable[[], str] | None = None
) -> Garmin | None:
    """
    Authenticate against Garmin Connect.

    1. Try token-based login first
    2. Fall back to credential-based login with MFA support
    3. Persist tokens for future use

    Args:
        config: Garmin configuration with credentials
        prompt_mfa: Optional callback for interactive MFA prompts

    Returns:
        Authenticated Garmin client or None on failure
    """
    global _last_auth_error, _rate_limited_until

    _last_auth_error = None
    try:
        tokenstore = get_token_store()

        # Try token-based login first
        try:
            # Check if tokens exist
            token_path = Path(tokenstore)
            if token_path.exists() and any(token_path.iterdir()):
                # Try to login with existing tokens
                garmin = Garmin()
                garmin.login(tokenstore)
                print("Logged in using token data from directory.", file=sys.stderr)
                # Write back the token garth may have just refreshed — see _persist_tokens.
                _persist_tokens(garmin, tokenstore)
                return garmin
            else:
                raise FileNotFoundError("No tokens found")

        except GarminConnectTooManyRequestsError as e:
            # Do NOT fall through to a credential login here: that is another request
            # against the endpoint that is already refusing us.
            _rate_limited_until = time.monotonic() + RATE_LIMIT_COOLDOWN_SECONDS
            _last_auth_error = GarminRateLimitError(original_error=e)
            print(
                f"Rate limited by Garmin (HTTP 429). Backing off for "
                f"{RATE_LIMIT_COOLDOWN_SECONDS}s: {e}",
                file=sys.stderr,
            )
            return None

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
            _persist_tokens(garmin, tokenstore)
            print(f"OAuth tokens saved to directory: {tokenstore}", file=sys.stderr)

            return garmin

    except GarminConnectAuthenticationError as err:
        print(f"Authentication error: {err}", file=sys.stderr)
        _last_auth_error = GarminAuthenticationError(original_error=err)
        return None

    except GarminConnectTooManyRequestsError as err:
        # Can still reach here from the credential-login branch.
        _rate_limited_until = time.monotonic() + RATE_LIMIT_COOLDOWN_SECONDS
        _last_auth_error = GarminRateLimitError(original_error=err)
        print(
            f"Rate limited by Garmin (HTTP 429). Backing off for "
            f"{RATE_LIMIT_COOLDOWN_SECONDS}s: {err}",
            file=sys.stderr,
        )
        return None

    except Exception as err:
        print(f"Unexpected error during login: {err}", file=sys.stderr)
        import traceback

        traceback.print_exc(file=sys.stderr)
        # A 429 can also surface as a plain HTTP error from deeper in garth.
        if "429" in str(err) or "Too Many Requests" in str(err):
            _rate_limited_until = time.monotonic() + RATE_LIMIT_COOLDOWN_SECONDS
            _last_auth_error = GarminRateLimitError(original_error=err)
        else:
            _last_auth_error = GarminAPIError(
                f"Could not authenticate with Garmin Connect: {err}", original_error=err
            )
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
