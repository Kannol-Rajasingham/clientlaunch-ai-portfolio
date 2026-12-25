"""Exact email decisions, one durable claim per slot and audited reconciliation."""

from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, insert, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.communication import onboarding_report, render_email
from app.contract_analysis.schemas import ExplicitConfirmation
from app.core.config import Settings
from app.db.authorization import ManagerContext, resolve_manager_context
from app.db.clarification_records import communication_audit
from app.db.communication_records import (
    Decision, DeliveryState, EmailDelivery, EmailDraft, deliveries, delivery_record, draft_by_id, email_source, latest_draft, scope,
)
from app.db.communication_tables import email_deliveries
from app.db.contract_records import ContractError, authorize, contract_transaction, initiation
from app.db.models import Initiation, Profile
from app.db.project_tables import approvals
from app.integrations.brevo import (
    BrevoResult, BrevoValidationError, PreparedEmail, _mailbox, dispatch_transactional_email, prepare_transactional_email,
    valid_message_id,
)
from app.integrations.supabase_auth import AuthenticatedIdentity

DISPATCH_RECONCILIATION_GRACE = timedelta(seconds=60)


class EmailDecision(BaseModel):
    approval_id: UUID
    draft_id: UUID
    decision: Decision
    delivery: EmailDelivery | None


class Reconciliation(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    delivery_id: UUID
    expected_status: DeliveryState
    outcome: Literal["uncertain", "provider_accepted", "delivered", "failed"]
    evidence: Literal["execution_stopped", "provider_activity", "recipient_confirmation"]
    provider_message_id: str | None = Field(default=None, max_length=256)
    confirm: ExplicitConfirmation


def _exact_current(session: Session, row: Initiation, draft: EmailDraft) -> None:
    latest = latest_draft(session, row, draft.slot_key)
    if latest is None or latest.id != draft.id:
        raise ContractError("email_draft_changed")
    source = email_source(session, row, draft.contract_revision_id, draft.purpose, draft.clarification_id)
    if source.contact[1] != draft.recipient or (source.project.id if source.project else None) != draft.project_id:
        raise ContractError("email_draft_changed")
    report = onboarding_report(source.project, source.contract, draft.selection) if source.project else None
    version = draft.selection.format_version
    expected = render_email(draft.purpose, source.contact[0], draft.selection, report=report, contract=source.contract,
                            question=source.question.question if source.question else None,
                            organization_name=source.organization_name if version == 2 else None, format_version=version)
    if (draft.subject, draft.body) != (expected.subject, expected.body):
        raise ContractError("email_draft_changed")


def _allowed(settings: Settings, draft: EmailDraft) -> None:
    try:
        if _mailbox(settings.brevo_test_recipient, "Configured test recipient") != draft.recipient:
            raise BrevoValidationError("Recipient is outside the test allowlist.")
    except BrevoValidationError:
        raise ContractError("email_recipient_blocked") from None


def _update_intent(session: Session, row: Initiation, identity: UUID, **values) -> None:
    session.execute(scope(update(email_deliveries), deliveries, row)
                    .where(deliveries.id == identity).values(**values, updated_at=func.clock_timestamp()))


def _intent(session: Session, row: Initiation, draft: EmailDraft):
    value = delivery_record(session, row, draft.slot_key)
    if value is None or value["draft_id"] != draft.id:
        raise ContractError("email_not_approved")
    return value


def decide_email(engine: Engine, settings: Settings, manager: ManagerContext, identity: UUID, draft_id: UUID,
                 decision: Decision) -> EmailDecision:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity, lock=True)
        authorize(session, manager)
        draft = draft_by_id(session, row, draft_id)
        prior = session.execute(scope(select(approvals.c.id, approvals.c.decision), approvals.c, row)
                                .where(approvals.c.email_draft_id == draft_id)).one_or_none()
        saved = delivery_record(session, row, draft.slot_key)
        if prior is not None:
            if prior.decision != decision:
                raise ContractError("email_draft_changed")
            delivery = EmailDelivery.model_validate(saved) if saved and saved["draft_id"] == draft.id else None
            return EmailDecision(approval_id=prior.id, draft_id=draft_id, decision=decision, delivery=delivery)
        _exact_current(session, row, draft)
        if saved is not None and saved["status"] != "pending":
            raise ContractError("email_already_claimed")
        approval_id = uuid4()
        if decision == "approve":
            _allowed(settings, draft)
        session.execute(insert(approvals).values(
            id=approval_id, organization_id=row.organization_id, initiation_id=row.id,
            email_draft_id=draft_id, actor_id=manager.profile_id, decision=decision,
        ))
        communication_audit(session, row, manager.profile_id, "email_approved" if decision == "approve" else "email_skipped",
                            "email_draft", draft_id, approval_id=str(approval_id), purpose=draft.purpose)
        if decision == "skip":
            return EmailDecision(approval_id=approval_id, draft_id=draft_id, decision=decision, delivery=None)
        if saved is None:
            session.execute(insert(email_deliveries).values(
                id=uuid4(), organization_id=row.organization_id, initiation_id=row.id, draft_id=draft.id,
                approval_id=approval_id, slot_key=draft.slot_key,
            ))
        else:
            _update_intent(session, row, saved["id"], draft_id=draft.id, approval_id=approval_id)
            communication_audit(session, row, manager.profile_id, "email_intent_rebound", "email_delivery", saved["id"],
                                previous_draft_id=str(saved["draft_id"]), previous_approval_id=str(saved["approval_id"]),
                                draft_id=str(draft.id), approval_id=str(approval_id))
        return EmailDecision(approval_id=approval_id, draft_id=draft_id, decision=decision,
                             delivery=EmailDelivery.model_validate(_intent(session, row, draft)))


def _authorize_approver(session: Session, row: Initiation, draft: EmailDraft, approval_id: UUID) -> None:
    actor = session.execute(select(Profile.auth_user_id, Profile.id).join(
        approvals, (approvals.c.organization_id == Profile.organization_id) & (approvals.c.actor_id == Profile.id),
    ).where(approvals.c.organization_id == row.organization_id, approvals.c.initiation_id == row.id,
            approvals.c.id == approval_id, approvals.c.email_draft_id == draft.id,
            approvals.c.decision == "approve")).one_or_none()
    active = resolve_manager_context(session, AuthenticatedIdentity(actor.auth_user_id)) if actor and actor.auth_user_id else None
    if active is None or (active.profile_id, active.organization_id) != (actor.id, row.organization_id):
        raise ContractError("application_access_denied")


def _claim(engine: Engine, settings: Settings, manager: ManagerContext, identity: UUID, draft_id: UUID
           ) -> tuple[EmailDelivery, UUID | None, PreparedEmail | None]:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity, lock=True)
        authorize(session, manager)
        draft = draft_by_id(session, row, draft_id)
        saved = _intent(session, row, draft)
        if saved["status"] != "pending":
            return EmailDelivery.model_validate(saved), None, None
        _exact_current(session, row, draft)
        _authorize_approver(session, row, draft, saved["approval_id"])
        try:
            prepared = prepare_transactional_email(settings, recipient=draft.recipient, subject=draft.subject, content=draft.body)
        except BrevoValidationError:
            communication_audit(session, row, manager.profile_id, "email_dispatch_blocked", "email_delivery", saved["id"],
                                result="failed", draft_id=str(draft.id), error_code="email_configuration")
        else:
            token = uuid4()
            _update_intent(session, row, saved["id"], dispatch_token=token, status="dispatching",
                           dispatch_claimed_at=func.clock_timestamp())
            communication_audit(session, row, manager.profile_id, "email_dispatch_claimed", "email_delivery", saved["id"],
                                draft_id=str(draft.id), approval_id=str(saved["approval_id"]))
            return EmailDelivery.model_validate(_intent(session, row, draft)), token, prepared
    raise ContractError("email_configuration")


def _finish(engine: Engine, manager: ManagerContext, identity: UUID, draft_id: UUID, token: UUID,
            result: BrevoResult) -> EmailDelivery:
    with contract_transaction(engine) as session:
        # Only this internal worker has the matching token. Record the already attempted side effect
        # even if the initiating manager signed out or lost authority while the HTTP call was in flight.
        row = initiation(session, manager, identity, lock=True)
        draft = draft_by_id(session, row, draft_id)
        saved = _intent(session, row, draft)
        if saved["dispatch_token"] != token:
            raise ContractError("email_delivery_changed")
        status: DeliveryState = {"accepted": "provider_accepted", "rejected": "failed", "uncertain": "uncertain"}[result.outcome]
        if status == "provider_accepted" and not valid_message_id(result.message_id):
            status = "uncertain"
        if saved["status"] == "dispatching" or (saved["status"] == "uncertain" and status == "provider_accepted"
                                                  and saved["provider_message_id"] is None):
            values: dict = {"status": status, "last_error_code": {
                "provider_accepted": None, "failed": "provider_rejected", "uncertain": "provider_outcome_uncertain",
            }[status]}
            if status == "provider_accepted":
                values.update(provider_message_id=result.message_id, accepted_at=func.clock_timestamp())
            _update_intent(session, row, saved["id"], **values)
            communication_audit(session, row, None, "email_provider_outcome", "email_delivery", saved["id"],
                                result="success" if status == "provider_accepted" else "failed",
                                draft_id=str(draft.id), status=status,
                                **({"http_status": result.status_code} if result.status_code is not None else {}))
        elif (saved["status"] != status or
              (status == "provider_accepted" and saved["provider_message_id"] != result.message_id)):
            communication_audit(session, row, None, "email_late_outcome", "email_delivery", saved["id"],
                                result="failed", draft_id=str(draft.id), status=status, saved_status=saved["status"])
        return EmailDelivery.model_validate(_intent(session, row, draft))


def send_email(engine: Engine, settings: Settings, manager: ManagerContext, identity: UUID, draft_id: UUID) -> EmailDelivery:
    saved, token, prepared = _claim(engine, settings, manager, identity, draft_id)
    if token is None or prepared is None:
        return saved
    try:
        result = dispatch_transactional_email(prepared)
    except Exception:
        result = BrevoResult("uncertain", None, 0.0, "Email dispatch outcome is unknown.")
    return _finish(engine, manager, identity, draft_id, token, result)


def reconcile_email(engine: Engine, manager: ManagerContext, identity: UUID, draft_id: UUID,
                    command: Reconciliation) -> EmailDelivery:
    with contract_transaction(engine) as session:
        authorize(session, manager)
        row = initiation(session, manager, identity, lock=True)
        authorize(session, manager)
        draft = draft_by_id(session, row, draft_id)
        saved = _intent(session, row, draft)
        if saved["id"] != command.delivery_id or saved["status"] != command.expected_status:
            raise ContractError("email_delivery_changed")
        now = session.scalar(select(func.clock_timestamp()))
        current, outcome = saved["status"], command.outcome
        message_id = command.provider_message_id
        existing_id = saved["provider_message_id"]
        if message_id is not None and (not valid_message_id(message_id)
                                        or draft.recipient.lower() in message_id.lower()
                                        or (existing_id is not None and message_id != existing_id)):
            raise ContractError("email_reconciliation_invalid")
        if outcome == "uncertain":
            allowed = (current == "dispatching" and command.evidence == "execution_stopped" and message_id is None
                       and now >= saved["dispatch_claimed_at"] + DISPATCH_RECONCILIATION_GRACE)
        elif outcome == "failed":
            allowed = (current in {"uncertain", "provider_accepted"} and command.evidence == "provider_activity"
                       and (message_id is None or existing_id == message_id))
        else:
            allowed = (current in {"uncertain", "provider_accepted"} and bool(existing_id or message_id)
                       and (command.evidence == "provider_activity" or
                            (outcome == "delivered" and command.evidence == "recipient_confirmation"))
                       and (outcome != "provider_accepted" or current == "uncertain"))
        if not allowed:
            raise ContractError("email_reconciliation_invalid")

        values: dict = {"status": outcome, "last_error_code": {
            "provider_accepted": None, "delivered": None, "failed": "provider_failure_confirmed",
            "uncertain": "dispatch_unconfirmed",
        }[outcome]}
        if not existing_id and message_id is not None:
            values.update(provider_message_id=message_id, accepted_at=now)
        if outcome == "delivered":
            values["delivered_at"] = now
        _update_intent(session, row, saved["id"], **values)
        communication_audit(session, row, manager.profile_id, "email_delivery_reconciled", "email_delivery", saved["id"],
                            draft_id=str(draft_id), previous_status=current, status=outcome, evidence=command.evidence)
        return EmailDelivery.model_validate(_intent(session, row, draft))
