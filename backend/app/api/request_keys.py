import re
from uuid import UUID

from starlette.datastructures import Headers

_UUID_V4 = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}")


def idempotency_key(headers: Headers) -> UUID | None:
    keys = headers.getlist("idempotency-key")
    return UUID(keys[0]) if len(keys) == 1 and _UUID_V4.fullmatch(keys[0]) else None
