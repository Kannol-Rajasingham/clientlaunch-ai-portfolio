import json
import sys
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.integrations import brevo
from backend.scripts import brevo_diagnostic as diagnostic

RECIPIENT = "test.inbox@example.com"
SENDER = "dev.sender@example.org"
KEY = "fake-brevo-key"
MESSAGE_ID = "<202612011234.789@relay.example.net>"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        brevo_email_enabled=True,
        brevo_api_key=SecretStr(KEY),
        brevo_sender_email=SENDER,
        brevo_sender_name="Synthetic Team",
        brevo_test_recipient=RECIPIENT,
    )


def send(settings: Settings, handler: Mock, **updates) -> brevo.BrevoResult:
    message = {"recipient": RECIPIENT, "subject": "Synthetic subject", "content": "Line one\nLine two"}
    return brevo.send_transactional_email(settings, transport=httpx.MockTransport(handler), **(message | updates))


def test_optional_settings_and_private_fields(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    for field in (
        "BREVO_EMAIL_ENABLED", "BREVO_API_KEY", "BREVO_SENDER_EMAIL",
        "BREVO_SENDER_NAME", "BREVO_TEST_RECIPIENT",
    ):
        monkeypatch.delenv(f"CLIENTLAUNCH_{field}", raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.brevo_email_enabled is False
    assert defaults.brevo_api_key is defaults.brevo_sender_email is defaults.brevo_sender_name is None
    assert defaults.brevo_test_recipient is None
    for value in (KEY, SENDER, RECIPIENT, "Synthetic Team"):
        assert value not in repr(settings)
        assert value not in settings.model_dump_json()


@pytest.mark.parametrize(
    ("overrides", "message", "error"),
    [
        ({"brevo_email_enabled": False}, {}, "disabled"),
        ({"brevo_api_key": None}, {}, "API_KEY"),
        ({"brevo_api_key": SecretStr("fake\r\nheader")}, {}, "API_KEY"),
        ({"brevo_sender_email": "Team <dev@example.org>"}, {}, "Configured sender"),
        ({"brevo_sender_email": None}, {}, "Configured sender"),
        ({"brevo_sender_name": "Team\r\nBcc: fake@example.com"}, {}, "Configured sender name"),
        ({"brevo_sender_name": None}, {}, "Configured sender name"),
        ({"brevo_test_recipient": None}, {}, "Configured test recipient"),
        ({}, {"recipient": "somebody@example.com"}, "allowlist"),
        ({}, {"recipient": "test.inbox+alias@example.com"}, "allowlist"),
        ({}, {"recipient": "Test.Inbox@example.com"}, "allowlist"),
        ({}, {"recipient": f"{RECIPIENT},evil@example.com"}, "bare email"),
        ({}, {"recipient": f"{RECIPIENT}\n"}, "bare email"),
        ({}, {"recipient": "invalid..local@example.com"}, "bare email"),
        ({}, {"recipient": "local@-example.com"}, "bare email"),
        ({}, {"subject": ""}, "Subject"),
        ({}, {"subject": "Hello\r\nBcc: fake@example.com"}, "Subject"),
        ({}, {"subject": "Hello\u2028Bcc: fake@example.com"}, "Subject"),
        ({}, {"content": "  \r\n  "}, "Message"),
        ({}, {"content": "\x00secret"}, "Message"),
    ],
)
def test_invalid_sends_are_blocked_before_network(
    overrides: dict, message: dict, error: str, settings: Settings
) -> None:
    handler = Mock()
    with pytest.raises(brevo.BrevoValidationError, match=error) as failure:
        send(settings.model_copy(update=overrides), handler, **message)
    handler.assert_not_called()
    assert KEY not in str(failure.value)
    assert RECIPIENT not in str(failure.value)


def test_one_plain_text_request_uses_exact_endpoint_and_parses_response(settings: Settings) -> None:
    handler = Mock(return_value=httpx.Response(201, json={"messageId": MESSAGE_ID}))
    result = send(settings, handler, recipient="test.inbox@EXAMPLE.COM")
    handler.assert_called_once()
    request = handler.call_args.args[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.brevo.com/v3/smtp/email"
    assert request.headers["api-key"] == KEY
    assert request.headers["accept"] == request.headers["content-type"] == "application/json"
    assert request.extensions["timeout"] == {"connect": 5, "read": 15, "write": 5, "pool": 5}
    assert json.loads(request.content) == {
        "sender": {"email": SENDER, "name": "Synthetic Team"},
        "to": [{"email": RECIPIENT}],
        "subject": "Synthetic subject",
        "textContent": "Line one\nLine two",
    }
    assert result.outcome == "accepted"
    assert result.message_id == MESSAGE_ID
    assert result.status_code == 201
    assert result.latency_seconds >= 0
    assert KEY not in repr(result)


@pytest.mark.parametrize(
    ("status", "body", "outcome", "detail"),
    [
        (401, {"message": KEY}, "rejected", "credentials"),
        (401, {"message": f"Unrecognized IP address (192.0.2.1); key: {KEY}"}, "rejected", "source IP"),
        (401, {"message": f"Access denied for resource: {KEY}"}, "rejected", "permissions"),
        (403, {"message": KEY}, "rejected", "permissions"),
        (400, {"code": "invalid_parameter", "message": f"Sender {SENDER} is not verified"}, "rejected", "sender"),
        (403, {"code": "sender_not_authorized", "message": KEY}, "rejected", "sender"),
        (422, {"message": f"Invalid payload for {RECIPIENT}"}, "rejected", "invalid"),
        (429, {"message": KEY}, "rejected", "rate-limited"),
        (500, {"message": KEY}, "uncertain", "server error"),
        (503, {"message": KEY}, "uncertain", "server error"),
        (408, {"message": KEY}, "uncertain", "unexpected"),
        (409, {"message": KEY}, "uncertain", "unexpected"),
        (200, {"messageId": MESSAGE_ID}, "uncertain", "unexpected"),
        (201, [], "uncertain", "safe message ID"),
        (201, {}, "uncertain", "safe message ID"),
        (201, {"messageId": 42}, "uncertain", "safe message ID"),
        (201, {"messageId": f"<{RECIPIENT}>"}, "uncertain", "safe message ID"),
        (201, {"messageId": f"<{KEY}@relay.example.net>"}, "uncertain", "safe message ID"),
        (201, {"messageId": "<id@relay.example.net>\n"}, "uncertain", "safe message ID"),
    ],
)
def test_responses_are_classified_without_raw_provider_details(
    status: int, body: object, outcome: str, detail: str, settings: Settings
) -> None:
    handler = Mock(return_value=httpx.Response(status, json=body))
    result = send(settings, handler)
    handler.assert_called_once()
    assert result.status_code == status
    assert result.outcome == outcome
    assert detail in result.detail
    assert result.message_id is None
    assert all(value not in repr(result) for value in (KEY, SENDER, RECIPIENT, "192.0.2.1"))


def test_non_json_acceptance_is_uncertain(settings: Settings) -> None:
    handler = Mock(return_value=httpx.Response(201, text=f"not JSON: {KEY}"))
    result = send(settings, handler)
    assert result.outcome == "uncertain"
    assert result.status_code == 201
    assert KEY not in repr(result)
    handler.assert_called_once()


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError, httpx.RemoteProtocolError])
def test_transport_failure_is_uncertain_and_never_retried(settings: Settings, error: type[Exception]) -> None:
    handler = Mock(side_effect=error(f"{KEY} {RECIPIENT}"))
    result = send(settings, handler)
    handler.assert_called_once()
    assert result.outcome == "uncertain"
    assert result.status_code is None
    assert KEY not in repr(result)
    assert RECIPIENT not in repr(result)


def test_redirect_never_forwards_api_key(settings: Settings) -> None:
    handler = Mock(return_value=httpx.Response(307, headers={"location": "https://other.example.net/"}))
    result = send(settings, handler)
    handler.assert_called_once()
    assert str(handler.call_args.args[0].url) == brevo.ENDPOINT
    assert result.outcome == "uncertain"
    assert result.status_code == 307


@pytest.mark.parametrize("args", [[], ["--confirm-live-send", "--recipient", "other@example.com"]])
def test_cli_requires_confirmation_and_rejects_recipient_overrides(
    monkeypatch: pytest.MonkeyPatch, args: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    load = Mock()
    monkeypatch.setattr(diagnostic, "Settings", load)
    monkeypatch.setattr(sys, "argv", ["brevo_diagnostic", *args])
    with pytest.raises(SystemExit) as result:
        diagnostic.main()
    assert result.value.code == 2
    assert "other@example.com" not in capsys.readouterr().err
    load.assert_not_called()


@pytest.mark.parametrize("outcome", ["accepted", "uncertain"])
def test_cli_override_is_local_and_output_is_safe(
    settings: Settings, outcome: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original = settings.model_copy(update={"brevo_email_enabled": False})
    accepted = outcome == "accepted"
    operation = Mock(return_value=brevo.BrevoResult(
        outcome, 201 if accepted else None, 0.5, "Safe result.", MESSAGE_ID if accepted else None
    ))
    monkeypatch.setattr(diagnostic, "Settings", Mock(return_value=original))
    monkeypatch.setattr(diagnostic, "send_transactional_email", operation)
    monkeypatch.setattr(sys, "argv", ["brevo_diagnostic", "--confirm-live-send"])
    assert diagnostic.main() == (0 if accepted else 1)
    operation.assert_called_once()
    assert original.brevo_email_enabled is False
    assert operation.call_args.args[0].brevo_email_enabled is True
    assert operation.call_args.kwargs["recipient"] == RECIPIENT
    assert operation.call_args.kwargs["subject"] == "[ClientLaunch AI] M1.6.6 Email Diagnostic"
    output = capsys.readouterr().out
    assert all(value not in output for value in (KEY, RECIPIENT, SENDER))
    assert ("verify receipt" in output) is accepted
