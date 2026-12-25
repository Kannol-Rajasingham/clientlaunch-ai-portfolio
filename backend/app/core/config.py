import re
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, StringConstraints, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.integrations.local_embeddings import DEFAULT_MODEL_DIR

_ORIGIN = re.compile(r"https?://(?:[a-z0-9.-]+|\[[0-9a-f:]+\])(?::[0-9]{1,5})?")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CLIENTLAUNCH_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
        validate_by_name=True,
    )

    app_name: str = "ClientLaunch AI"
    cors_allowed_origins: tuple[str, ...] = (
        "http://127.0.0.1:5173",
        "http://localhost:5173",
    )
    gemini_api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    generation_provider: Literal["gemini", "groq"] = "groq"
    groq_api_key: SecretStr | None = Field(default=None, validation_alias="GROQ_API_KEY", exclude=True, repr=False)
    groq_token_budget: int = Field(default=7500, ge=2048, le=8000)
    gemini_model: str = "gemini-3.1-flash-lite"
    contract_analysis_model: str = "gemini-3.8-flash"
    planning_model: str | None = None
    allocation_model: str | None = None
    communication_model: str | None = None
    contract_analysis_timeout_seconds: int = Field(default=90, ge=1, le=90)
    gemini_embedding_model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = (
        "gemini-embedding-2"
    )
    gemini_embedding_dimensions: int = Field(default=768, ge=1, le=3072)
    bge_model_dir: Path = DEFAULT_MODEL_DIR
    supabase_url: str | None = Field(default=None, exclude=True, repr=False)
    supabase_publishable_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    supabase_secret_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    supabase_auth_timeout_seconds: float | str = 5.0
    database_url: SecretStr | None = Field(default=None, exclude=True, repr=False)
    migration_database_url: SecretStr | None = Field(default=None, exclude=True, repr=False)
    runtime_database_url: SecretStr | None = Field(default=None, exclude=True, repr=False)
    langsmith_api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    langsmith_tracing: bool = False
    langsmith_project: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = (
        "clientlaunch-demo"
    )
    brevo_api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    brevo_sender_email: str | None = Field(default=None, exclude=True, repr=False)
    brevo_sender_name: str | None = Field(default=None, exclude=True, repr=False)
    brevo_test_recipient: str | None = Field(default=None, exclude=True, repr=False)
    brevo_email_enabled: bool = False

    @field_validator("cors_allowed_origins")
    @classmethod
    def require_explicit_origins(cls, origins: tuple[str, ...]) -> tuple[str, ...]:
        for origin in origins:
            if "*" in origin:
                raise ValueError("CORS origins must be explicitly listed")
            if not _ORIGIN.fullmatch(origin):
                raise ValueError("CORS origins must be exact browser origins without paths or credentials")
            try:
                url = urlsplit(origin)
                host = url.hostname or ""
                port = url.port
                if ":" in host or re.fullmatch(r"[0-9.]+", host):
                    if str(ip_address(host)) != host:
                        raise ValueError
                elif (
                    len(host) > 253
                    or host.rsplit(".", 1)[-1].isdigit()
                    or not all(_DNS_LABEL.fullmatch(label) for label in host.split("."))
                ):
                    raise ValueError
                authority = f"[{host}]" if ":" in host else host
                default_port = 443 if url.scheme == "https" else 80
                if port is not None and port != default_port:
                    authority += f":{port}"
                if port == 0 or url.netloc != authority:
                    raise ValueError
            except ValueError:
                raise ValueError("CORS origins must use a valid canonical host and port") from None
            if url.scheme == "http" and host not in _LOOPBACK_HOSTS:
                raise ValueError("CORS origins outside local loopback must use HTTPS")
        return origins
