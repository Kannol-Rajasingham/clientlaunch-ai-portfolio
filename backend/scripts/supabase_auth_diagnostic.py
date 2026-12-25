"""Opt in to checking a genuine Supabase Auth access token on the development project."""

import argparse
import asyncio
import logging
import re
import secrets
from time import perf_counter
from uuid import UUID, uuid4

import httpx
from supabase import AsyncClientOptions, AuthApiError, acreate_client

from app.core.config import Settings
from app.integrations.supabase import supabase_api_key
from app.integrations.supabase_auth import AUTH_ALGORITHM, InvalidAccessToken, auth_configuration, verify_access_token


class DiagnosticFailure(Exception):
    """The diagnostic could not confirm one of its required conditions."""


async def check_auth(settings: Settings, project_ref: str) -> None:
    config = auth_configuration(settings)
    if config.origin != f"https://{project_ref}.supabase.co":
        raise DiagnosticFailure("The configured Supabase project does not match the confirmed project reference.")
    admin_key = supabase_api_key(settings, admin=True)
    marker = f"clientlaunch-auth-diag-{uuid4().hex}"
    email = f"{marker}@example.com"
    password = "aA1!" + secrets.token_urlsafe(32)
    print(f"Synthetic Auth user marker: {marker}")

    options = {"timeout": config.timeout, "verify": True, "follow_redirects": False, "trust_env": False}
    async with httpx.AsyncClient(**options) as admin_http, httpx.AsyncClient(**options) as public_http:
        admin = await acreate_client(
            config.origin, admin_key,
            options=AsyncClientOptions(httpx_client=admin_http, auto_refresh_token=False, persist_session=False),
        )
        public = await acreate_client(
            config.origin, config.publishable_key.get_secret_value(),
            options=AsyncClientOptions(httpx_client=public_http, auto_refresh_token=False, persist_session=False),
        )

        try:
            async with asyncio.timeout(config.timeout):
                created = (await admin.auth.admin.create_user({
                    "email": email, "password": password, "email_confirm": True,
                })).user
            if created is None or created.email != email:
                raise ValueError("Unconfirmed synthetic identity.")
            user_id = UUID(created.id)
            if not user_id.int:
                raise ValueError("Invalid synthetic identity.")
        except Exception:
            raise DiagnosticFailure("User creation is unconfirmed. Check the printed marker in the confirmed project.") from None
        print("Temporary Auth user creation confirmed.")

        stage = "Password sign-in"
        try:
            started = perf_counter()
            async with asyncio.timeout(config.timeout):
                result = await public.auth.sign_in_with_password({"email": email, "password": password})
            session = result.session
            if (session is None or result.user is None or result.user.id != str(user_id)
                    or session.user.id != str(user_id) or not session.access_token):
                raise DiagnosticFailure("Password sign-in returned an unexpected session.")
            print(f"Publishable-key password sign-in passed in {perf_counter() - started:.3f}s.")

            stage = "Genuine-token verification"
            started = perf_counter()
            identity = await verify_access_token(settings, session.access_token)
            if identity.auth_user_id != user_id:
                raise DiagnosticFailure("The verified user does not match the temporary user.")
            print(f"Remote verification, {AUTH_ALGORITHM}, and UUID match passed in {perf_counter() - started:.3f}s.")

            stage = "Tampered-token verification"
            prefix, signature = session.access_token.rsplit(".", 1)
            first = "B" if signature[0] == "A" else "A"
            started = perf_counter()
            try:
                await verify_access_token(settings, f"{prefix}.{first}{signature[1:]}")
            except InvalidAccessToken:
                print(f"Tampered token rejected in {perf_counter() - started:.3f}s.")
            else:
                raise DiagnosticFailure("The tampered token was unexpectedly accepted.")
        except Exception as error:
            print(f"{stage} failed ({type(error).__name__}).")
            raise
        finally:
            try:
                async with asyncio.timeout(config.timeout):
                    await admin.auth.admin.delete_user(str(user_id))
            except Exception:
                raise DiagnosticFailure("Cleanup failed. Check the printed marker in the confirmed project.") from None
            print("Cleanup passed. Supabase accepted deletion of this run's temporary user.")

            try:
                async with asyncio.timeout(config.timeout):
                    await admin.auth.admin.get_user_by_id(str(user_id))
            except Exception as error:
                if not (isinstance(error, AuthApiError) and error.status == 404 and error.code == "user_not_found"):
                    raise DiagnosticFailure("Cleanup verification unavailable. Check the printed marker in the confirmed project.") from None
            else:
                raise DiagnosticFailure("Cleanup verification failed. Check the printed marker in the confirmed project.")
            print("Cleanup verified. The read-only lookup returned HTTP 404 (user_not_found) for this run's user.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-ref", required=True, help="Reference of the dedicated Supabase development project.")
    parser.add_argument("--confirm-create-temporary-user", action="store_true", help="Confirm the authorized Auth user lifecycle.")
    args = parser.parse_args()
    if not args.confirm_create_temporary_user or not re.fullmatch(r"[a-z0-9]{20}", args.project_ref):
        parser.error("Use a valid development project reference and explicitly confirm temporary user creation.")

    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(check_auth(Settings(), args.project_ref))
    except DiagnosticFailure as error:
        print(f"Auth diagnostic failed. {error}")
        return 1
    except Exception:
        print("Auth diagnostic failed. Check the configured keys, network, and last reported step.")
        return 1
    finally:
        logging.disable(previous_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
