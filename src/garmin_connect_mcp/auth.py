"""Authentication and configuration for Garmin Connect API."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ENV_FILE = Path.home() / ".garminconnect.env"
LOCAL_ENV_FILE = Path(".env")

# garminconnect's own Garmin.login() treats a tokenstore string longer than this
# as inline OAuth token data rather than a directory path. We use the same
# threshold so GARMINTOKENS_BASE64 can be set to either a file path (local/Docker,
# where the filesystem persists) or the token data itself (e.g. a Railway env var,
# where it doesn't) - useful for accounts with MFA that can't re-authenticate headlessly.
INLINE_TOKEN_DATA_THRESHOLD = 512


class GarminConfig(BaseSettings):
    """Garmin Connect API configuration from environment variables."""

    garmin_email: str = ""
    garmin_password: str = ""
    garmintokens: str = str(Path.home() / ".garminconnect")
    garmintokens_base64: str = str(Path.home() / ".garminconnect_base64")

    model_config = SettingsConfigDict(env_file_encoding="utf-8", case_sensitive=False)


def get_env_file_path() -> Path:
    """Get the path where interactive setup should write credentials."""
    local_env = Path.cwd() / LOCAL_ENV_FILE
    if local_env.exists():
        return local_env
    return DEFAULT_ENV_FILE


def load_config() -> GarminConfig:
    """Load configuration from environment variables and env files."""
    settings_kwargs = {"_env_file": (str(DEFAULT_ENV_FILE), str(LOCAL_ENV_FILE))}
    return GarminConfig(**settings_kwargs)


def validate_credentials(config: GarminConfig) -> bool:
    """Check if credentials are properly configured."""
    if not config.garmin_email or config.garmin_email == "your_email@example.com":
        return False
    if not config.garmin_password or config.garmin_password == "your_password":
        return False
    return True


def get_token_store() -> str:
    """Get the token storage directory path."""
    config = load_config()
    token_dir = Path(config.garmintokens)
    token_dir.mkdir(parents=True, exist_ok=True)
    return str(token_dir)


def get_token_base64_path() -> str:
    """Get the base64 token file path (or the token data itself, see is_inline_token_data)."""
    config = load_config()
    return config.garmintokens_base64


def is_inline_token_data(value: str) -> bool:
    """Whether a GARMINTOKENS_BASE64 value is inline token data rather than a file path."""
    return len(value) > INLINE_TOKEN_DATA_THRESHOLD
