"""Scoped clarification, immutable email drafts and durable delivery intent."""

from sqlalchemy import CheckConstraint, Column, DateTime, Index, Integer, Table, Text, UniqueConstraint, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB

from app.db.base import Base
from app.db.project_tables import created, fk, identity, required_uuid


clarifications = Table(
    "clarifications", Base.metadata,
    identity(), required_uuid("organization_id"), required_uuid("initiation_id"),
    required_uuid("contract_revision_id"), Column("answer_revision_id", Uuid), Column("supersedes_id", Uuid),
    Column("issue_key", Text, nullable=False), Column("question", JSONB, nullable=False),
    Column("state", Text, nullable=False, server_default=text("'open'")),
    Column("response", Text), Column("response_source", Text), Column("recorded_by", Uuid),
    Column("recorded_at", DateTime(timezone=True)), created(),
    UniqueConstraint("organization_id", "initiation_id", "id"),
    UniqueConstraint("organization_id", "initiation_id", "id", "contract_revision_id",
                     name="uq_clarifications_exact_source"),
    UniqueConstraint("organization_id", "initiation_id", "contract_revision_id", "issue_key",
                     name="uq_clarifications_revision_question"),
    fk("organization_id initiation_id", "initiations", "organization_id id"),
    fk("organization_id initiation_id contract_revision_id", "contract_revisions", "organization_id initiation_id id",
       name="fk_clarifications_question_revision"),
    fk("organization_id initiation_id answer_revision_id", "contract_revisions", "organization_id initiation_id id",
       name="fk_clarifications_answer_revision"),
    fk("organization_id initiation_id supersedes_id", "clarifications", "organization_id initiation_id id",
       name="fk_clarifications_previous"),
    fk("organization_id recorded_by", "profiles", "organization_id id"),
    CheckConstraint("id <> supersedes_id AND contract_revision_id <> answer_revision_id", name="references"),
    CheckConstraint("issue_key ~ '^[a-f0-9]{64}$' AND jsonb_typeof(question) = 'object'", name="question"),
    CheckConstraint(
        "(state = 'answered' AND response IS NOT NULL AND response ~ '[^[:space:]]' AND length(response) <= 600 "
        "AND response_source IS NOT NULL AND response_source IN ('manager_input','recorded_client_reply') "
        "AND recorded_by IS NOT NULL AND recorded_at >= created_at AND recorded_at IS NOT NULL "
        "AND answer_revision_id IS NOT NULL) OR "
        "(state IN ('open','cancelled') AND response IS NULL AND response_source IS NULL AND recorded_by IS NULL "
        "AND recorded_at IS NULL AND answer_revision_id IS NULL)", name="answer",
    ),
    Index("uq_clarifications_superseded", "organization_id", "initiation_id", "supersedes_id", unique=True,
          postgresql_where=text("supersedes_id IS NOT NULL")),
    Index("ix_clarifications_history", "organization_id", "initiation_id", "created_at", "id"),
)

email_drafts = Table(
    "email_drafts", Base.metadata,
    identity(), required_uuid("organization_id"), required_uuid("initiation_id"),
    required_uuid("contract_revision_id"), Column("clarification_id", Uuid), Column("project_id", Uuid),
    required_uuid("created_by"), Column("purpose", Text, nullable=False), Column("slot_key", Text, nullable=False),
    Column("revision_no", Integer, nullable=False), Column("recipient", Text, nullable=False),
    Column("subject", Text, nullable=False), Column("body", Text, nullable=False),
    Column("selection", JSONB, nullable=False), created(),
    UniqueConstraint("organization_id", "initiation_id", "id"),
    UniqueConstraint("organization_id", "initiation_id", "id", "slot_key", name="uq_email_drafts_exact_slot"),
    UniqueConstraint("organization_id", "initiation_id", "slot_key", "revision_no", name="uq_email_drafts_slot_revision"),
    fk("organization_id initiation_id", "initiations", "organization_id id"),
    fk("organization_id initiation_id contract_revision_id", "contract_revisions", "organization_id initiation_id id",
       name="fk_email_drafts_contract"),
    fk("organization_id initiation_id clarification_id contract_revision_id", "clarifications",
       "organization_id initiation_id id contract_revision_id",
       name="fk_email_drafts_clarification"),
    fk("organization_id initiation_id project_id", "projects", "organization_id initiation_id id",
       name="fk_email_drafts_project"),
    fk("organization_id created_by", "profiles", "organization_id id"),
    CheckConstraint(
        "(purpose = 'clarification' AND clarification_id IS NOT NULL AND project_id IS NULL "
        "AND slot_key = 'clarification:' || clarification_id::text) OR "
        "(purpose IN ('project_confirmation','kickoff') AND clarification_id IS NULL AND project_id IS NOT NULL "
        "AND slot_key = purpose)", name="purpose",
    ),
    CheckConstraint(
        "revision_no > 0 AND recipient ~ '[^[:space:]]' AND length(recipient) <= 254 "
        "AND subject ~ '[^[:space:]]' AND length(subject) <= 240 "
        "AND body ~ '[^[:space:]]' AND length(body) <= 8000 AND jsonb_typeof(selection) = 'object'", name="content",
    ),
)

email_deliveries = Table(
    "email_deliveries", Base.metadata,
    identity(), required_uuid("organization_id"), required_uuid("initiation_id"),
    required_uuid("draft_id"), required_uuid("approval_id"), Column("slot_key", Text, nullable=False),
    Column("approval_decision", Text, nullable=False, server_default=text("'approve'")),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("dispatch_claimed_at", DateTime(timezone=True)), Column("dispatch_token", Uuid),
    Column("provider_message_id", Text), Column("accepted_at", DateTime(timezone=True)),
    Column("delivered_at", DateTime(timezone=True)), Column("last_error_code", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=text("now()")), created(),
    UniqueConstraint("organization_id", "initiation_id", "slot_key"),
    UniqueConstraint("dispatch_token"),
    fk("organization_id initiation_id draft_id slot_key", "email_drafts", "organization_id initiation_id id slot_key",
       name="fk_email_deliveries_exact_draft"),
    fk("organization_id initiation_id approval_id draft_id approval_decision", "approvals",
       "organization_id initiation_id id email_draft_id decision", name="fk_email_deliveries_exact_approval"),
    CheckConstraint("approval_decision = 'approve'", name="approved"),
    CheckConstraint("status IN ('pending','dispatching','provider_accepted','delivered','failed','uncertain')", name="status"),
    CheckConstraint(
        "(status = 'pending' AND dispatch_claimed_at IS NULL AND dispatch_token IS NULL) OR "
        "(status <> 'pending' AND dispatch_claimed_at IS NOT NULL AND dispatch_token IS NOT NULL "
        "AND dispatch_claimed_at >= created_at)", name="claim",
    ),
    CheckConstraint(
        "(provider_message_id IS NULL) = (accepted_at IS NULL) AND "
        "(accepted_at IS NULL OR (status NOT IN ('pending','dispatching') AND accepted_at >= dispatch_claimed_at)) AND "
        "(status NOT IN ('provider_accepted','delivered') OR accepted_at IS NOT NULL) AND "
        "(status = 'delivered') = (delivered_at IS NOT NULL) AND delivered_at >= accepted_at",
        name="provider_outcome",
    ),
    Index("uq_email_deliveries_provider_id", "provider_message_id", unique=True,
          postgresql_where=text("provider_message_id IS NOT NULL")),
    Index("ix_email_deliveries_history", "organization_id", "status", "updated_at", "id"),
)
