"""Preview or link the manually created Nexora demo manager on the development project."""

import argparse
import asyncio
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import httpx
from dotenv import dotenv_values
from sqlalchemy import URL, create_engine, insert, or_, select, text
from sqlalchemy.pool import NullPool
from supabase import AsyncClientOptions, AuthApiError, acreate_client
from supabase_auth.types import User

from app.core.config import Settings
from app.db.base import BUSINESS_SCHEMA
from app.db.models import Organization, Profile
from app.integrations.database import DATABASE_CONNECT_OPTIONS, DatabaseConfigurationError
from app.integrations.supabase import supabase_api_key
from app.integrations.supabase_auth import AUTH_AUDIENCE, AuthenticatedIdentity, auth_configuration
from backend.migrations.scope import VERSION_TABLE
from backend.scripts.nexora_dataset import NEXORA
from backend.scripts.seed_nexora import (
    MIGRATOR, OPERATOR_COMPATIBLE_REVISIONS, ROOT_ENV, SeedError, development_url, verify_tls,
)


class ManagerError(ValueError):
    """A sanitized operator-facing failure."""


@dataclass(frozen=True)
class ProvisionedManager:
    organization_id: UUID
    profile_id: UUID | None
    inserted: bool = False


def target_config(target: str) -> dict[str, str | None]:
    if not re.fullmatch(r"[a-z0-9]{20}", target):
        raise ManagerError("Supply the verified development project reference with --target.")
    if any(name.upper().startswith("PG") for name in os.environ):
        raise ManagerError("Run without PG-prefixed environment settings for the database connection.")
    config = dotenv_values(ROOT_ENV, interpolate=False)
    origin = f"https://{target}.supabase.co"
    if config.get("CLIENTLAUNCH_SUPABASE_URL") not in (origin, f"{origin}/"):
        raise ManagerError("The root project URL does not match the verified development project.")
    return config


def non_nil_uuid(value: str) -> UUID:
    try:
        identifier = UUID(value)
    except (ValueError, AttributeError):
        raise ManagerError("Supply a valid, non-nil UUID.") from None
    if not identifier.int or str(identifier) != value.lower():
        raise ManagerError("Supply a valid, non-nil UUID.")
    return identifier


def manager_name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > 120 or not name.isprintable():
        raise ManagerError("Supply a printable manager display name of 1 to 120 characters.")
    return name


def verified_manager_identity(user: User, intended: UUID) -> AuthenticatedIdentity:
    if (
        user.id != str(intended) or not intended.int or user.role != AUTH_AUDIENCE or user.aud != AUTH_AUDIENCE
        or "is_anonymous" not in user.model_fields_set or user.is_anonymous or user.is_sso_user
        or not user.email or not user.email.strip() or user.email_confirmed_at is None or user.deleted_at is not None
    ):
        raise ManagerError("Auth did not return the intended confirmed, non-anonymous email account.")
    if user.banned_until:
        try:
            banned_until = datetime.fromisoformat(user.banned_until)
            if banned_until.utcoffset() is None or banned_until > datetime.now(UTC):
                raise ValueError
        except ValueError:
            raise ManagerError("The intended Auth account has an active or unusable ban status.") from None
    return AuthenticatedIdentity(auth_user_id=intended)


async def lookup_manager_identity(settings: Settings, intended: UUID) -> AuthenticatedIdentity:
    config = auth_configuration(settings)
    key = supabase_api_key(settings, admin=True)
    try:
        async with asyncio.timeout(config.timeout), httpx.AsyncClient(
            timeout=config.timeout, verify=True, trust_env=False, follow_redirects=False,
        ) as http:
            client = await acreate_client(
                config.origin, key,
                options=AsyncClientOptions(httpx_client=http, auto_refresh_token=False, persist_session=False),
            )
            user = (await client.auth.admin.get_user_by_id(str(intended))).user
    except AuthApiError as error:
        if error.status == 404 and error.code == "user_not_found":
            raise ManagerError("The intended Auth user does not exist in this project.") from None
        raise ManagerError("The read-only Auth Admin lookup failed.") from None
    except Exception:
        raise ManagerError("The read-only Auth Admin lookup failed.") from None
    return verified_manager_identity(user, intended)


def provision_profile(
    url: URL, identity: AuthenticatedIdentity, display_name: str, *, apply: bool,
) -> ProvisionedManager:
    subject = identity.auth_user_id
    if not isinstance(subject, UUID) or not subject.int:
        raise ManagerError("Supply a verified, non-nil Auth identity.")
    display_name = manager_name(display_name)
    engine = create_engine(url, connect_args=DATABASE_CONNECT_OPTIONS.copy(), poolclass=NullPool, hide_parameters=True)
    try:
        with engine.begin() as connection:
            isolation = "READ COMMITTED" if apply else "REPEATABLE READ, READ ONLY"
            connection.exec_driver_sql(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
            connection.exec_driver_sql("SET LOCAL search_path TO pg_catalog")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '10s'")
            connection.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
            verify_tls(connection)
            database_identity = connection.execute(text(
                "SELECT current_database(), session_user, current_user, "
                "(SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = :schema)"
            ), {"schema": BUSINESS_SCHEMA}).one()
            if database_identity != (url.database, MIGRATOR, MIGRATOR, MIGRATOR):
                raise ManagerError("Database identity, migration role, or business schema owner did not match.")
            if apply:
                # Block competing profile inserts and changes to the organization while allowing reads.
                connection.exec_driver_sql(
                    "LOCK TABLE clientlaunch.organizations, clientlaunch.profiles IN SHARE ROW EXCLUSIVE MODE"
                )
            versions = connection.exec_driver_sql(
                f"SELECT version_num FROM {BUSINESS_SCHEMA}.{VERSION_TABLE}"
            ).scalars().all()
            if len(versions) != 1 or versions[0] not in OPERATOR_COMPATIBLE_REVISIONS:
                raise ManagerError("Expected exactly one reviewed compatible database revision.")

            org = NEXORA.organization
            organization_id = connection.scalar(select(Organization.id).where(
                Organization.slug == org.slug, Organization.name == org.name,
                Organization.time_zone == org.time_zone, Organization.is_active.is_(True),
            ))
            if organization_id is None:
                raise ManagerError("The expected active Nexora Technologies organization is unavailable.")

            profiles = connection.execute(select(
                Profile.id, Profile.organization_id, Profile.auth_user_id, Profile.display_name,
                Profile.role, Profile.is_active,
            ).where(or_(Profile.auth_user_id == subject, Profile.organization_id == organization_id)).limit(2)).all()
            if profiles:
                expected = (organization_id, subject, display_name, "manager", True)
                if len(profiles) == 1 and profiles[0][1:] == expected:
                    return ProvisionedManager(organization_id, profiles[0][0])
                raise ManagerError("An existing profile conflicts with the intended Nexora manager.")
            if not apply:
                return ProvisionedManager(organization_id, None)
            profile_id = connection.execute(insert(Profile).values(
                organization_id=organization_id, auth_user_id=subject, display_name=display_name,
                role="manager", is_active=True,
            ).returning(Profile.id)).scalar_one()
        return ProvisionedManager(organization_id, profile_id, inserted=True)
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--target")
    parser.add_argument("--auth-user-id")
    parser.add_argument("--display-name")
    parser.add_argument("--apply", action="store_true", help="Authorize insertion of this one manager profile.")
    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        args, extra = parser.parse_known_args(argv)
        if extra or args.target is None or args.auth_user_id is None or args.display_name is None:
            raise ManagerError("Supply --target, --auth-user-id, and --display-name. See --help.")
        subject = non_nil_uuid(args.auth_user_id)
        display_name = manager_name(args.display_name)
        config = target_config(args.target)
        url = development_url(args.target)
        settings = Settings(
            _env_file=None, supabase_url=config.get("CLIENTLAUNCH_SUPABASE_URL"),
            supabase_publishable_key=config.get("CLIENTLAUNCH_SUPABASE_PUBLISHABLE_KEY"),
            supabase_secret_key=config.get("CLIENTLAUNCH_SUPABASE_SECRET_KEY"),
            supabase_auth_timeout_seconds=config.get("CLIENTLAUNCH_SUPABASE_AUTH_TIMEOUT_SECONDS") or 5,
        )
        identity = asyncio.run(lookup_manager_identity(settings, subject))
        result = provision_profile(url, identity, display_name, apply=args.apply)
    except argparse.ArgumentError:
        print("Manager provisioning stopped. Invalid arguments. See --help.")
        return 1
    except (ManagerError, DatabaseConfigurationError, SeedError) as error:
        print(f"Manager provisioning stopped. {error}")
        return 1
    except Exception:
        print("Manager provisioning failed. Review the verified target with a read-only preview before another apply.")
        return 1
    finally:
        logging.disable(previous_level)
    if result.profile_id is None:
        print(f"Read-only preview: one active manager profile would be inserted. Organization UUID: {result.organization_id}.")
    else:
        outcome = "Manager profile committed." if result.inserted else "Identical manager profile already exists."
        print(f"{outcome} Profile UUID: {result.profile_id}. Organization UUID: {result.organization_id}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
