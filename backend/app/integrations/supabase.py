import re
from urllib.parse import urlsplit

from supabase import Client, ClientOptions, create_client

from app.core.config import Settings

_PROJECT_ORIGIN = re.compile(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.supabase\.co/?")


class SupabaseConfigurationError(ValueError):
    """The Supabase settings are missing or invalid."""


def supabase_api_key(settings: Settings, *, admin: bool = False) -> str:
    key = settings.supabase_secret_key if admin else settings.supabase_publishable_key
    variable = "CLIENTLAUNCH_SUPABASE_SECRET_KEY" if admin else "CLIENTLAUNCH_SUPABASE_PUBLISHABLE_KEY"
    prefix = "sb_secret_" if admin else "sb_publishable_"
    key_value = key.get_secret_value().strip() if key is not None else ""
    if not re.fullmatch(rf"{prefix}[A-Za-z0-9_-]+", key_value):
        raise SupabaseConfigurationError(f"Set {variable} to the matching project API key in the root .env.")
    return key_value


def supabase_project_origin(settings: Settings) -> str:
    origin = (settings.supabase_url or "").strip()
    if not _PROJECT_ORIGIN.fullmatch(origin):
        raise SupabaseConfigurationError("Configure the Supabase HTTPS project origin.")
    return origin.rstrip("/")


def create_supabase_client(settings: Settings, *, admin: bool = False) -> Client:
    url = (settings.supabase_url or "").strip()
    try:
        parts = urlsplit(url)
        valid_url = (
            parts.scheme == "https"
            and parts.hostname
            and parts.username is None
            and parts.path in ("", "/")
            and not parts.query
            and not parts.fragment
        )
    except ValueError:
        valid_url = False
    if not valid_url:
        raise SupabaseConfigurationError("Set CLIENTLAUNCH_SUPABASE_URL to the HTTPS project URL.")

    return create_client(
        url,
        supabase_api_key(settings, admin=admin),
        options=ClientOptions(auto_refresh_token=False, persist_session=False, storage_client_timeout=8),
    )
