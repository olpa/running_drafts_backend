from datetime import date
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppEnvironment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_prefix="",
        extra="forbid",
        populate_by_name=True,
    )

    app_env: AppEnvironment = Field(validation_alias="APP_ENV")
    database_path: Path = Field(validation_alias="DATABASE_PATH")
    database_busy_timeout_ms: int = Field(
        default=5_000,
        gt=0,
        validation_alias="DATABASE_BUSY_TIMEOUT_MS",
    )


class Settings(DatabaseSettings):
    allowed_origins: list[str] = Field(validation_alias="ALLOWED_ORIGINS")
    test_control_bootstrap_credential: SecretStr | None = Field(
        default=None,
        validation_alias="TEST_CONTROL_BOOTSTRAP_CREDENTIAL",
    )
    test_control_derivation_key: SecretStr | None = Field(
        default=None,
        validation_alias="TEST_CONTROL_DERIVATION_KEY",
    )
    public_editor_url: str | None = Field(default=None, validation_alias="PUBLIC_EDITOR_URL")
    google_client_id: str | None = Field(default=None, validation_alias="GOOGLE_CLIENT_ID")
    google_client_secret: SecretStr | None = Field(
        default=None,
        validation_alias="GOOGLE_CLIENT_SECRET",
    )
    google_redirect_uri: str | None = Field(default=None, validation_alias="GOOGLE_REDIRECT_URI")
    apple_client_id: str | None = Field(default=None, validation_alias="APPLE_CLIENT_ID")
    apple_client_secret: SecretStr | None = Field(
        default=None, validation_alias="APPLE_CLIENT_SECRET"
    )
    apple_redirect_uri: str | None = Field(default=None, validation_alias="APPLE_REDIRECT_URI")
    terms_date: date | None = Field(default=None, validation_alias="TERMS_DATE")
    stripe_secret_key: SecretStr | None = Field(default=None, validation_alias="STRIPE_SECRET_KEY")
    stripe_webhook_secret: SecretStr | None = Field(
        default=None, validation_alias="STRIPE_WEBHOOK_SECRET"
    )
    stripe_pro_price_id: str | None = Field(default=None, validation_alias="STRIPE_PRO_PRICE_ID")
    stripe_portal_configuration_id: str | None = Field(
        default=None, validation_alias="STRIPE_PORTAL_CONFIGURATION_ID"
    )
    paid_terms_version: str | None = Field(default=None, validation_alias="PAID_TERMS_VERSION")
    session_cookie_secure: bool = Field(default=True, validation_alias="SESSION_COOKIE_SECURE")
    server_host: str = Field(default="0.0.0.0", validation_alias="SERVER_HOST")
    server_port: int = Field(default=8000, ge=1, le=65_535, validation_alias="SERVER_PORT")
    database_min_free_bytes: int = Field(ge=0, validation_alias="DATABASE_MIN_FREE_BYTES")
    download_staging_directory: Path = Field(validation_alias="DOWNLOAD_STAGING_DIRECTORY")
    staging_min_free_bytes: int = Field(ge=0, validation_alias="STAGING_MIN_FREE_BYTES")
    max_transport_frame_bytes: int = Field(
        ge=0,
        validation_alias="MAX_TRANSPORT_FRAME_BYTES",
    )
    max_staged_download_files: int = Field(
        ge=0,
        validation_alias="MAX_STAGED_DOWNLOAD_FILES",
    )
    max_playback_response_bytes: int = Field(
        gt=0,
        validation_alias="MAX_PLAYBACK_RESPONSE_BYTES",
    )
    max_account_concurrent_playback_responses: int = Field(
        gt=0,
        validation_alias="MAX_ACCOUNT_CONCURRENT_PLAYBACK_RESPONSES",
    )
    max_process_concurrent_playback_responses: int = Field(
        gt=0,
        validation_alias="MAX_PROCESS_CONCURRENT_PLAYBACK_RESPONSES",
    )
    account_requests_per_minute: int = Field(ge=0, validation_alias="ACCOUNT_REQUESTS_PER_MINUTE")
    account_request_burst: int = Field(ge=0, validation_alias="ACCOUNT_REQUEST_BURST")
    process_requests_per_minute: int = Field(ge=0, validation_alias="PROCESS_REQUESTS_PER_MINUTE")
    process_request_burst: int = Field(ge=0, validation_alias="PROCESS_REQUEST_BURST")
    max_account_concurrent_frame_uploads: int = Field(
        ge=0,
        validation_alias="MAX_ACCOUNT_CONCURRENT_FRAME_UPLOADS",
    )
    max_process_concurrent_frame_uploads: int = Field(
        ge=0,
        validation_alias="MAX_PROCESS_CONCURRENT_FRAME_UPLOADS",
    )

    @field_validator("allowed_origins")
    @classmethod
    def validate_allowed_origins(cls, origins: list[str]) -> list[str]:
        if not origins:
            raise ValueError("at least one allowed origin is required")
        if "*" in origins:
            raise ValueError("wildcard CORS origins are forbidden")
        for origin in origins:
            parsed = urlsplit(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("CORS origins must be exact HTTP(S) origins")
        return origins

    @field_validator(
        "stripe_secret_key",
        "stripe_webhook_secret",
        "stripe_pro_price_id",
        "stripe_portal_configuration_id",
        "paid_terms_version",
        "public_editor_url",
        "google_client_id",
        "google_client_secret",
        "google_redirect_uri",
        "apple_client_id",
        "apple_client_secret",
        "apple_redirect_uri",
        "terms_date",
        "test_control_bootstrap_credential",
        "test_control_derivation_key",
        mode="before",
    )
    @classmethod
    def empty_optional_configuration_is_absent(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("terms_date", mode="before")
    @classmethod
    def validate_terms_date(cls, value: object) -> object:
        if value is None or type(value) is date:
            return value
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
        raise ValueError("TERMS_DATE must use YYYY-MM-DD")

    @field_validator("public_editor_url", "google_redirect_uri")
    @classmethod
    def validate_absolute_https_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.fragment:
            raise ValueError("must be an absolute HTTP(S) URL without a fragment")
        return value.rstrip("/")

    @field_validator("apple_redirect_uri")
    @classmethod
    def validate_apple_redirect_uri(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        hostname = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or "." not in hostname
            or hostname.rsplit(".", 1)[-1].isdigit()
            or parsed.username is not None
            or parsed.fragment
            or parsed.query
        ):
            raise ValueError("APPLE_REDIRECT_URI must be an HTTPS callback on a domain name")
        return value

    @field_validator("download_staging_directory")
    @classmethod
    def validate_staging_path(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("DOWNLOAD_STAGING_DIRECTORY must be an absolute path")
        return value

    @model_validator(mode="after")
    def validate_authentication(self) -> Settings:
        configured = (
            self.google_client_id is not None,
            self.google_client_secret is not None
            and bool(self.google_client_secret.get_secret_value()),
        )
        if any(configured) and not all(configured):
            raise ValueError("Google OIDC configuration is incomplete")
        apple_configured = (
            self.apple_client_id is not None,
            self.apple_client_secret is not None
            and bool(self.apple_client_secret.get_secret_value()),
            self.apple_redirect_uri is not None,
        )
        if any(apple_configured) and not all(apple_configured):
            raise ValueError("Apple OIDC configuration is incomplete")
        if self.public_editor_url is None:
            raise ValueError("PUBLIC_EDITOR_URL is required")
        if self.public_editor_url not in self.allowed_origins:
            raise ValueError("PUBLIC_EDITOR_URL must be one of ALLOWED_ORIGINS")
        editor_url = urlsplit(self.public_editor_url)
        if editor_url.path not in {"", "/"} or editor_url.query:
            raise ValueError("PUBLIC_EDITOR_URL must be an origin without a path or query")
        if self.app_env is AppEnvironment.PRODUCTION and not self.session_cookie_secure:
            raise ValueError("SESSION_COOKIE_SECURE cannot be disabled in production")
        if self.app_env is AppEnvironment.PRODUCTION and editor_url.scheme != "https":
            raise ValueError("PUBLIC_EDITOR_URL must use HTTPS in production")
        if (
            self.app_env is AppEnvironment.PRODUCTION
            and self.google_redirect_uri is not None
            and urlsplit(self.google_redirect_uri).scheme != "https"
        ):
            raise ValueError("GOOGLE_REDIRECT_URI must use HTTPS in production")
        return self

    @model_validator(mode="after")
    def validate_billing(self) -> Settings:
        configured = (
            self.stripe_secret_key,
            self.stripe_webhook_secret,
            self.stripe_pro_price_id,
            self.stripe_portal_configuration_id,
            self.paid_terms_version,
        )
        if any(configured) and not all(configured):
            raise ValueError("Stripe billing configuration is incomplete")
        return self

    @property
    def billing_enabled(self) -> bool:
        return self.stripe_secret_key is not None

    @property
    def test_control_enabled(self) -> bool:
        return (
            self.test_control_bootstrap_credential is not None
            and self.test_control_derivation_key is not None
        )

    @property
    def expose_api_documentation(self) -> bool:
        return self.app_env is not AppEnvironment.PRODUCTION
