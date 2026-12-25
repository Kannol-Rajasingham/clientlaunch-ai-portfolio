"""Send one explicitly authorized synthetic email through Brevo."""

import argparse
import logging

from app.core.config import Settings
from app.integrations.brevo import BrevoValidationError, send_transactional_email

SUBJECT = "[ClientLaunch AI] M1.6.6 Email Diagnostic"
CONTENT = (
    "Development test only.\n\n"
    "This is a synthetic kickoff note for the Harbor Forecast Pilot. "
    "The fictional kickoff agenda is to review milestones, roles, and next steps. "
    "No action is required."
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--confirm-live-send", action="store_true",
        help="Authorize one synthetic email to the configured recipient on the Brevo Free tier.",
    )
    args, unknown = parser.parse_known_args()
    if unknown:
        parser.error("Unexpected arguments. The recipient comes from the root .env.")
    if not args.confirm_live_send:
        parser.error("Explicit confirmation is required. Verify the Free tier and configured test recipient first.")

    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        settings = Settings().model_copy(update={"brevo_email_enabled": True})
        result = send_transactional_email(
            settings, recipient=settings.brevo_test_recipient or "", subject=SUBJECT, content=CONTENT
        )
    except BrevoValidationError as error:
        print(f"Local validation blocked the send. {error}")
        return 1
    except Exception:
        print("The diagnostic could not establish an outcome. Check configuration and Brevo activity before resending.")
        return 1
    finally:
        logging.disable(previous_level)

    status = result.status_code if result.status_code is not None else "no HTTP response"
    print(f"One send attempt | HTTP {status} | request latency {result.latency_seconds:.3f} s")
    print(f"{result.outcome.capitalize()}. {result.detail}")
    if result.outcome == "accepted":
        print(f"Provider message ID: {result.message_id}")
        print("Please verify receipt in the configured test inbox and confirm it separately.")
        return 0
    if result.outcome == "uncertain":
        print("Check Brevo activity and the test inbox before considering another send.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
