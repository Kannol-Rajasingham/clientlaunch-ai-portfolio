"""Check live Supabase sign-in and the in-process FastAPI manager route."""

import argparse
import asyncio
import logging
import sys
from getpass import GetPassWarning, getpass
from time import perf_counter
from uuid import UUID
from warnings import catch_warnings, simplefilter

import httpx
from supabase import AsyncClientOptions, acreate_client

from app.api.auth import ManagerProfile
from app.core.config import Settings
from app.integrations.database import DatabaseConfigurationError, business_database_url
from app.integrations.supabase_auth import auth_configuration
from backend.scripts.nexora_dataset import NEXORA
from backend.scripts.provision_manager import ManagerError, manager_name, non_nil_uuid, target_config

ME_PATH = "/api/v1/auth/me"


def prompt_login() -> tuple[str, str]:
    if not sys.stdin.isatty():
        raise ManagerError("Run this command in an interactive terminal to enter the password securely.")
    email = input("Manager login email: ").strip()
    with catch_warnings():
        simplefilter("error", GetPassWarning)
        try:
            password = getpass("Manager password (hidden): ")
        except GetPassWarning:
            raise ManagerError("This terminal cannot safely hide password entry.") from None
    if not email or not password:
        raise ManagerError("Enter both the login email and password.")
    return email, password


async def sign_in(settings: Settings, subject: UUID, email: str, password: str) -> str:
    config = auth_configuration(settings)
    started = perf_counter()
    try:
        async with asyncio.timeout(config.timeout), httpx.AsyncClient(
            timeout=config.timeout, verify=True, trust_env=False, follow_redirects=False,
        ) as http:
            client = await acreate_client(
                config.origin, config.publishable_key.get_secret_value(),
                options=AsyncClientOptions(httpx_client=http, auto_refresh_token=False, persist_session=False),
            )
            result = await client.auth.sign_in_with_password({"email": email, "password": password})
    except Exception:
        raise ManagerError("Publishable-key password sign-in failed.") from None
    session = result.session
    if (
        session is None or result.user is None or result.user.id != str(subject)
        or session.user.id != str(subject) or not session.access_token
    ):
        raise ManagerError("Password sign-in did not return a session for the intended Auth UUID.")
    print(f"Publishable-key sign-in passed in {perf_counter() - started:.3f}s.")
    return session.access_token


def verify_response(response: httpx.Response, status: int, expected: ManagerProfile | None = None) -> None:
    if response.status_code != status:
        raise ManagerError(f"Expected HTTP {status}, received HTTP {response.status_code}.")
    if status == 200:
        if expected is None or response.headers.get("cache-control") != "no-store":
            raise ManagerError("The manager response did not include the expected no-store policy.")
        try:
            matches = response.json() == expected.model_dump(mode="json")
        except (ValueError, RecursionError):
            matches = False
        if not matches:
            raise ManagerError("The manager response did not match the expected profile and organization.")
    elif status == 401 and response.headers.get("www-authenticate") != "Bearer":
        raise ManagerError("The HTTP 401 response did not include the bearer challenge.")
    elif status == 403:
        try:
            denied = response.json() == {"detail": "Application access denied."}
        except (ValueError, RecursionError):
            denied = False
        if not denied:
            raise ManagerError("The HTTP 403 response did not match the application access denial.")


def tamper_token(token: str) -> str:
    parts = token.rsplit(".", 1)
    if len(parts) != 2 or not parts[1]:
        raise ManagerError("Password sign-in did not return a compact access token.")
    prefix, signature = parts
    first = "B" if signature[0] == "A" else "A"
    return f"{prefix}.{first}{signature[1:]}"


async def timed_get(
    http: httpx.AsyncClient, path: str, label: str, bearer: str | None = None, *,
    params: dict[str, int] | None = None,
) -> httpx.Response:
    started = perf_counter()
    headers = {"Authorization": f"Bearer {bearer}"} if bearer is not None else {}
    async with asyncio.timeout(25):
        response = await http.get(path, headers=headers, params=params)
    print(f"{label}: HTTP {response.status_code} in {perf_counter() - started:.3f}s.")
    return response


async def check_route(settings: Settings, token: str, expected: ManagerProfile | None) -> None:
    from app.main import create_app

    tampered = tamper_token(token)
    app = create_app(settings)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://in-process", trust_env=False,
    ) as http:
        cases = (
            ("Unauthenticated request", 401, None),
            ("Genuine bearer", 403 if expected is None else 200, token),
            ("Tampered bearer", 401, tampered),
        )
        for label, status, bearer in cases:
            verify_response(await timed_get(http, ME_PATH, label, bearer), status, expected)


async def verify_manager(
    settings: Settings, subject: UUID, expected: ManagerProfile | None, email: str, password: str,
) -> None:
    token = await sign_in(settings, subject, email, password)
    print("FastAPI target: in-process ASGI application with its normal Auth and runtime database dependencies.")
    await check_route(settings, token, expected)


def verified_runtime_settings(target: str) -> Settings:
    config = target_config(target)
    settings = Settings(
        _env_file=None, supabase_url=config.get("CLIENTLAUNCH_SUPABASE_URL"),
        supabase_publishable_key=config.get("CLIENTLAUNCH_SUPABASE_PUBLISHABLE_KEY"),
        supabase_auth_timeout_seconds=config.get("CLIENTLAUNCH_SUPABASE_AUTH_TIMEOUT_SECONDS") or 5,
        runtime_database_url=config.get("CLIENTLAUNCH_RUNTIME_DATABASE_URL"),
        supabase_secret_key=None, migration_database_url=None, database_url=None,
    )
    auth_configuration(settings)
    runtime_url = business_database_url(settings, purpose="runtime")
    if runtime_url.username != f"clientlaunch_runtime.{target}":
        raise ManagerError("The runtime login does not match the verified development project.")
    return settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--target")
    parser.add_argument("--auth-user-id")
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--expect-unlinked", action="store_true", help="Expect HTTP 403 for the genuine bearer.")
    parser.add_argument("--profile-id")
    parser.add_argument("--organization-id")
    parser.add_argument("--display-name")
    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        args, extra = parser.parse_known_args(argv)
        if extra or not args.confirm_live or args.target is None or args.auth_user_id is None:
            raise ManagerError("Live verification requires --target, --auth-user-id, and --confirm-live. See --help.")
        subject = non_nil_uuid(args.auth_user_id)
        profile = (args.profile_id, args.organization_id, args.display_name)
        if args.expect_unlinked:
            if any(value is not None for value in profile):
                raise ManagerError("Use either --expect-unlinked or the three expected profile fields.")
            expected = None
        else:
            profile_id, organization_id, display_name = profile
            if profile_id is None or organization_id is None or display_name is None:
                raise ManagerError("Supply --profile-id, --organization-id, and --display-name for the linked manager.")
            expected = ManagerProfile(
                profile_id=non_nil_uuid(profile_id), organization_id=non_nil_uuid(organization_id),
                display_name=manager_name(display_name), organization_name=NEXORA.organization.name, role="manager",
            )
        settings = verified_runtime_settings(args.target)
        asyncio.run(verify_manager(settings, subject, expected, *prompt_login()))
    except argparse.ArgumentError:
        print("Manager verification stopped. Invalid arguments. See --help.")
        return 1
    except (ManagerError, DatabaseConfigurationError) as error:
        print(f"Manager verification stopped. {error}")
        return 1
    except (EOFError, KeyboardInterrupt):
        print("Manager verification cancelled.")
        return 1
    except Exception:
        print("Manager verification failed. Check the local Auth and runtime configuration.")
        return 1
    finally:
        logging.disable(previous_level)
    print("Manager verification passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
