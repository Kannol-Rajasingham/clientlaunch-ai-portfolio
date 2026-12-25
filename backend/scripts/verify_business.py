"""Verify the hosted Nexora directory through the in-process FastAPI app."""

import argparse
import asyncio
import json
import logging
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx

from app.api.auth import ManagerProfile
from app.core.config import Settings
from app.integrations.database import DatabaseConfigurationError
from backend.scripts.nexora_dataset import NEXORA
from backend.scripts.provision_manager import ManagerError, non_nil_uuid
from backend.scripts.verify_manager import (
    ME_PATH, prompt_login, sign_in, tamper_token, timed_get, verified_runtime_settings, verify_response,
)

API = "/api/v1"
NEXORA_ID = uuid5(NAMESPACE_URL, f"clientlaunch-ai/seed/{NEXORA.organization.slug}")


def expected_directory() -> dict[str, list[dict]]:
    return {
        "clients": [
            {"id": str(uuid5(NEXORA_ID, f"clients/{row.code}")), "code": row.code, "name": row.name,
             "contact_name": row.contact_name, "contact_email": row.contact_email,
             "contact_verified_at": None, "is_active": True}
            for row in NEXORA.clients
        ],
        "employees": [
            {"id": str(uuid5(NEXORA_ID, f"employees/{row.code}")), "code": row.code,
             "display_name": row.name, "weekly_capacity_minutes": row.weekly_minutes, "is_active": True}
            for row in NEXORA.employees
        ],
        "skills": [
            {"id": str(uuid5(NEXORA_ID, f"skills/{slug}")), "slug": slug, "name": name}
            for slug, name in NEXORA.skills
        ],
    }


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True)


def business_body(response: httpx.Response, label: str) -> dict:
    if response.status_code != 200 or response.headers.get("cache-control") != "no-store":
        raise ManagerError(f"{label} did not return HTTP 200 with Cache-Control: no-store.")
    body = response.json()
    if not isinstance(body, dict):
        raise ManagerError(f"{label} did not return a JSON object.")
    return body


async def check_directory(http: httpx.AsyncClient, token: str, manager: ManagerProfile) -> None:
    verify_response(await timed_get(http, ME_PATH, "Manager context", token), 200, manager)
    expected = expected_directory()
    for resource, rows in expected.items():
        path = f"{API}/{resource}"
        full = business_body(await timed_get(http, path, f"{resource} list", token, params={"limit": 100}), resource)
        items = full.get("items")
        if (
            not isinstance(items, list)
            or sorted(map(canonical, items)) != sorted(map(canonical, rows))
            or canonical(full) != canonical({"items": items, "limit": 100, "offset": 0, "has_more": False})
        ):
            raise ManagerError(f"The {resource} list did not match the seeded records and page contract.")
        if resource == "employees" and sum(row["weekly_capacity_minutes"] for row in items) != 40_200:
            raise ManagerError("Total weekly capacity did not match 40,200 minutes.")
        for offset in (0, 2, len(items) - 1):
            label = f"{resource} page at offset {offset}"
            page = business_body(
                await timed_get(http, path, label, token, params={"limit": 2, "offset": offset}), label,
            )
            if canonical(page) != canonical({
                "items": items[offset:offset + 2], "limit": 2, "offset": offset,
                "has_more": offset + 2 < len(items),
            }):
                raise ManagerError(f"{label} did not match the expected slice and metadata.")

    client = expected["clients"][0]
    skills = {row["slug"]: row for row in expected["skills"]}
    employee = {
        **expected["employees"][0], "skills": [skills[slug] for slug in sorted(NEXORA.employees[0].skills)],
    }
    paths = [f"{API}/{resource}" for resource in expected]
    for resource, row in (("clients", client), ("employees", employee)):
        path = f"{API}/{resource}/{row['id']}"
        paths.append(path)
        label = f"{resource} detail"
        actual = business_body(await timed_get(http, path, label, token), label)
        if canonical(actual) != canonical(row):
            raise ManagerError(f"{label} did not match the expected seeded record.")
        missing_id = uuid5(NEXORA_ID, f"diagnostic/missing/{resource}")
        missing = await timed_get(http, f"{API}/{resource}/{missing_id}", f"Missing {resource} record", token)
        if missing.status_code != 404 or missing.json() != {"detail": "Resource not found."}:
            raise ManagerError(f"Missing {resource} did not return the expected HTTP 404.")

    tampered = tamper_token(token)
    for path in paths:
        # Use route labels only, including for detail requests.
        resource_and_id = path.removeprefix(f"{API}/").split("/")
        label = f"{resource_and_id[0]} {'detail' if len(resource_and_id) == 2 else 'list'}"
        verify_response(await timed_get(http, path, f"{label} without credentials"), 401)
        verify_response(await timed_get(http, path, f"{label} with tampered bearer", tampered), 401)


async def run(settings: Settings, subject: UUID, manager: ManagerProfile) -> None:
    from app.main import create_app

    app = create_app(settings)
    print("FastAPI target: in-process ASGI application with its normal Auth and runtime database dependencies.")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://in-process", trust_env=False,
    ) as http:
        health = await timed_get(http, f"{API}/health", "Public health")
        if health.status_code != 200 or health.json() != {"app_name": settings.app_name, "status": "healthy"}:
            raise ManagerError("Public health did not return the expected HTTP 200 response.")
        token = await sign_in(settings, subject, *prompt_login())
        await check_directory(http, token, manager)
    print("Business verification passed: 5 clients, 20 employees, 40,200 weekly minutes, and 25 skills.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--target")
    parser.add_argument("--auth-user-id")
    parser.add_argument("--profile-id")
    parser.add_argument("--confirm-live", action="store_true")
    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        args, extra = parser.parse_known_args(argv)
        if extra or not args.confirm_live or not all((args.target, args.auth_user_id, args.profile_id)):
            raise ManagerError("Supply --target, --auth-user-id, --profile-id, and --confirm-live. See --help.")
        subject = non_nil_uuid(args.auth_user_id)
        manager = ManagerProfile(
            profile_id=non_nil_uuid(args.profile_id), organization_id=NEXORA_ID,
            display_name="Alex Morgan", organization_name=NEXORA.organization.name, role="manager",
        )
        settings = verified_runtime_settings(args.target)
        asyncio.run(run(settings, subject, manager))
    except (argparse.ArgumentError, ManagerError, DatabaseConfigurationError) as error:
        message = "Invalid arguments. See --help." if isinstance(error, argparse.ArgumentError) else str(error)
        print(f"Business verification stopped. {message}")
        return 1
    except (EOFError, KeyboardInterrupt):
        print("Business verification cancelled.")
        return 1
    except Exception:
        print("Business verification failed. Review the last reported check and local configuration.")
        return 1
    finally:
        logging.disable(previous_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
