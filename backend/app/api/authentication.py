from fastapi import HTTPException, Request

from app.core.config import Settings
from app.integrations.supabase_auth import (
    MAX_TOKEN_LENGTH, AuthenticatedIdentity, AuthUnavailable, InvalidAccessToken, verify_access_token,
)


def _bearer_token(request: Request) -> str:
    values = request.headers.getlist("authorization")
    if len(values) != 1 or len(values[0]) > MAX_TOKEN_LENGTH + len("Bearer "):
        raise InvalidAccessToken("Invalid Authorization header.")
    scheme, _, token = values[0].partition(" ")
    token = token.lstrip(" ")
    if scheme.lower() != "bearer" or not token:
        raise InvalidAccessToken("Invalid Authorization header.")
    return token


async def require_authenticated_identity(request: Request) -> AuthenticatedIdentity:
    """Authenticate the bearer for this request. Application authorization is separate."""
    try:
        token = _bearer_token(request)
        settings = getattr(request.app.state, "settings", None)
        if not isinstance(settings, Settings):
            raise AuthUnavailable("Authentication settings are unavailable.")
        return await verify_access_token(settings, token)
    except InvalidAccessToken:
        raise HTTPException(401, "Invalid or missing bearer credentials.", headers={"WWW-Authenticate": "Bearer"}) from None
    except AuthUnavailable:
        raise HTTPException(503, "Authentication service unavailable.") from None
