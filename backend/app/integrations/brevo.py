import re
from dataclasses import dataclass, field
from time import perf_counter
from typing import Literal
from unicodedata import category

import httpx

from app.core.config import Settings

ENDPOINT = "https://api.brevo.com/v3/smtp/email"
TIMEOUT = httpx.Timeout(connect=5, read=15, write=5, pool=5)
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_MAILBOX = re.compile(rf"({_ATOM}(?:\.{_ATOM})*)@({_LABEL}(?:\.{_LABEL})+)")
_UNSAFE_CATEGORIES = {"Cc", "Cf", "Cs", "Zl", "Zp"}


class BrevoValidationError(ValueError):
    """The email was blocked locally before any provider request."""


@dataclass(frozen=True)
class BrevoResult:
    outcome: Literal["accepted", "rejected", "uncertain"]
    status_code: int | None
    latency_seconds: float
    detail: str
    message_id: str | None = None


@dataclass(frozen=True)
class PreparedEmail:
    key: str = field(repr=False)
    sender: str = field(repr=False)
    recipient: str = field(repr=False)
    payload: dict = field(repr=False)


def _mailbox(value: str | None, field: str) -> str:
    match = _MAILBOX.fullmatch(value) if value and len(value) <= 254 else None
    if match is None or len(match[1]) > 64:
        raise BrevoValidationError(f"{field} must be one valid bare email address.")
    return f"{match[1]}@{match[2].lower()}"


def _text(value: str | None, field: str, *, multiline: bool = False) -> str:
    allowed = "\r\n\t" if multiline else ""
    if not value or not value.strip() or any(
        category(char) in _UNSAFE_CATEGORIES and char not in allowed for char in value
    ):
        raise BrevoValidationError(f"{field} must contain valid plain text.")
    return value


def _json_object(response: httpx.Response) -> dict[str, object]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _rejection_reason(response: httpx.Response) -> str:
    status = response.status_code
    if status in (400, 401, 403, 422):
        data = _json_object(response)
        code, raw_message = data.get("code"), data.get("message")
        message = raw_message.lower() if isinstance(raw_message, str) else ""
        if status in (401, 403) and "ip address" in message and any(
            phrase in message for phrase in ("unrecognized", "unauthorized", "not authorized", "not whitelisted")
        ):
            return "Brevo rejected the source IP. Review the account's Authorized IPs."
        if status in (401, 403) and "access denied for resource" in message:
            return "Brevo denied access. Check the key's Transactional Email permissions."
        if isinstance(code, str) and code.lower().startswith(("sender_", "invalid_sender")):
            return "Brevo rejected the configured sender. Check its verification and authorization."
        if "sender" in message and any(
            phrase in message for phrase in (
                "invalid", "not valid", "unverified", "not verified", "unauthorized",
                "not authorized", "not allowed", "not active", "not found",
            )
        ):
            return "Brevo rejected the configured sender. Check its verification and authorization."
        if status == 401:
            return "Brevo did not authorize the request. Check the API credentials and Authorized IPs."
        if status == 403:
            return "Brevo denied the request. Check the key's Transactional Email permissions."
        return "Brevo rejected the transactional email request as invalid."
    if status == 429:
        return "Brevo rate-limited the request."
    return "Brevo explicitly rejected the request."


def prepare_transactional_email(
    settings: Settings,
    *,
    recipient: str,
    subject: str,
    content: str,
) -> PreparedEmail:
    if not settings.brevo_email_enabled:
        raise BrevoValidationError("Brevo email sending is disabled.")
    secret = settings.brevo_api_key
    key = secret.get_secret_value() if secret is not None else ""
    if not key or any(not 33 <= ord(char) <= 126 for char in key):
        raise BrevoValidationError("Configure a valid CLIENTLAUNCH_BREVO_API_KEY.")
    sender = _mailbox(settings.brevo_sender_email, "Configured sender")
    name = _text(settings.brevo_sender_name, "Configured sender name")
    allowed_recipient = _mailbox(settings.brevo_test_recipient, "Configured test recipient")
    destination = _mailbox(recipient, "Recipient")
    if destination != allowed_recipient:
        raise BrevoValidationError("Recipient is outside the configured test allowlist.")
    payload = {
        "sender": {"email": sender, "name": name},
        "to": [{"email": destination}],
        "subject": _text(subject, "Subject"),
        "textContent": _text(content, "Message", multiline=True),
    }
    return PreparedEmail(key, sender, destination, payload)


def valid_message_id(value: str | None) -> bool:
    return bool(value and len(value) <= 256 and value.startswith("<") and value.endswith(">")
                and _MAILBOX.fullmatch(value[1:-1]))


def dispatch_transactional_email(prepared: PreparedEmail, *, transport: httpx.BaseTransport | None = None) -> BrevoResult:
    key, sender, destination = prepared.key, prepared.sender, prepared.recipient

    started = perf_counter()
    try:
        # HTTPX's standard transport performs zero connection retries by default.
        with httpx.Client(
            timeout=TIMEOUT, verify=True, follow_redirects=False, trust_env=False,
            transport=transport,
        ) as client:
            response = client.post(ENDPOINT, headers={"api-key": key, "accept": "application/json"}, json=prepared.payload)
    except httpx.TimeoutException:
        return BrevoResult("uncertain", None, perf_counter() - started, "The Brevo request timed out.")
    except httpx.RequestError:
        return BrevoResult("uncertain", None, perf_counter() - started, "A connection or transport error occurred.")

    latency = perf_counter() - started
    status = response.status_code
    if status == 201:
        message_id = _json_object(response).get("messageId")
        if (
            isinstance(message_id, str) and valid_message_id(message_id)
            and key not in message_id
            and all(address.lower() not in message_id.lower() for address in (sender, destination))
        ):
            return BrevoResult("accepted", status, latency, "Brevo accepted the email.", message_id)
        return BrevoResult("uncertain", status, latency, "Brevo returned no valid, safe message ID.")
    if 400 <= status < 500 and status not in (408, 409):
        return BrevoResult("rejected", status, latency, _rejection_reason(response))
    if status >= 500:
        return BrevoResult("uncertain", status, latency, "Brevo returned a server error.")
    if 300 <= status < 400:
        return BrevoResult("uncertain", status, latency, "Brevo returned a redirect.")
    return BrevoResult("uncertain", status, latency, "Brevo returned an unexpected status.")


def send_transactional_email(
    settings: Settings, *, recipient: str, subject: str, content: str, transport: httpx.BaseTransport | None = None,
) -> BrevoResult:
    return dispatch_transactional_email(prepare_transactional_email(
        settings, recipient=recipient, subject=subject, content=content,
    ), transport=transport)
