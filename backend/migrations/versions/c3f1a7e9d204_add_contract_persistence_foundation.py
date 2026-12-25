"""Add the contract persistence database foundation.

Revision ID: c3f1a7e9d204
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "c3f1a7e9d204"
down_revision: str = "e4b7d9a2c6f0"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.create_table(
        "initiations",
        sa.Column("id", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("client_id", sa.Uuid(), nullable=False),
        sa.Column("sow_version_id", sa.Uuid(), nullable=False),
        sa.Column("sow_kind", sa.Text(), nullable=False, server_default=sa.text("'sow'")),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("thread_id", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("workflow_status", sa.Text(), nullable=False, server_default=sa.text("'draft'")),
        sa.Column("stage", sa.Text(), nullable=False, server_default=sa.text("'contract'")),
        sa.Column("pending_action", sa.Text(), nullable=True),
        sa.Column("requested_start", sa.Date(), nullable=True),
        sa.Column("requested_deadline", sa.Date(), nullable=True),
        sa.Column("advance_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("repair_rounds", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("advance_id", sa.Uuid(), nullable=True),
        sa.Column("advance_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_initiations")),
        sa.UniqueConstraint("organization_id", "id", name=op.f("uq_initiations_organization_id_id")),
        sa.UniqueConstraint("organization_id", "id", "client_id", name=op.f("uq_initiations_organization_id_id_client_id")),
        sa.UniqueConstraint("thread_id", name=op.f("uq_initiations_thread_id")),
        sa.ForeignKeyConstraint(
            ("organization_id",), ("clientlaunch.organizations.id",),
            name=op.f("fk_initiations_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("organization_id", "client_id"), ("clientlaunch.clients.organization_id", "clientlaunch.clients.id"),
            name=op.f("fk_initiations_organization_id_client_id_clients"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("organization_id", "created_by"), ("clientlaunch.profiles.organization_id", "clientlaunch.profiles.id"),
            name=op.f("fk_initiations_organization_id_created_by_profiles"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("organization_id", "sow_version_id", "sow_kind"),
            ("clientlaunch.document_versions.organization_id", "clientlaunch.document_versions.id",
             "clientlaunch.document_versions.kind"),
            name="fk_initiations_sow_version", ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.CheckConstraint("sow_kind = 'sow'", name=op.f("ck_initiations_sow_kind")),
        sa.CheckConstraint(
            "requested_start IS NULL OR requested_deadline IS NULL OR requested_start <= requested_deadline",
            name=op.f("ck_initiations_requested_dates_ordered"),
        ),
        sa.CheckConstraint("advance_attempts >= 0", name=op.f("ck_initiations_advance_attempts_nonnegative")),
        sa.CheckConstraint("repair_rounds BETWEEN 0 AND 2", name=op.f("ck_initiations_repair_rounds_range")),
        sa.CheckConstraint(
            "workflow_status IN ('draft', 'ready', 'running', 'waiting', 'failed', 'rejected', 'cancelled', 'completed')",
            name=op.f("ck_initiations_workflow_status_valid"),
        ),
        sa.CheckConstraint(
            "stage IN ('contract', 'clarification', 'planning', 'staffing', 'validation', "
            "'proposal_review', 'project_commit', 'communication', 'done')",
            name=op.f("ck_initiations_stage_valid"),
        ),
        sa.CheckConstraint(
            "pending_action IN ('contract_review', 'clarification', 'proposal_review', 'email_review')",
            name=op.f("ck_initiations_pending_action_valid"),
        ),
        sa.CheckConstraint("(workflow_status = 'waiting') = (pending_action IS NOT NULL)",
                           name=op.f("ck_initiations_pending_action_required")),
        sa.CheckConstraint("pending_action <> 'contract_review' OR stage = 'contract'",
                           name=op.f("ck_initiations_contract_review_stage")),
        sa.CheckConstraint(
            "(workflow_status = 'running' AND advance_id IS NOT NULL AND advance_started_at IS NOT NULL) OR "
            "(workflow_status <> 'running' AND advance_id IS NULL AND advance_started_at IS NULL)",
            name=op.f("ck_initiations_advance_claim_consistent"),
        ),
        schema="clientlaunch",
    )
    op.create_index("uq_initiations_single_running", "initiations", ["workflow_status"], unique=True,
                    postgresql_where=sa.text("workflow_status = 'running'"), schema="clientlaunch")
    op.create_index("ix_initiations_status_updated", "initiations",
                    ["organization_id", "workflow_status", sa.text("updated_at DESC"), "id"], schema="clientlaunch")
    op.create_index(op.f("ix_initiations_organization_id_client_id_created_at"), "initiations",
                    ["organization_id", "client_id", "created_at"], schema="clientlaunch")

    op.create_table(
        "contract_revisions",
        sa.Column("id", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("initiation_id", sa.Uuid(), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("schema_version", sa.SmallInteger(), nullable=False),
        sa.Column("facts", postgresql.JSONB(), nullable=False),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contract_revisions")),
        sa.UniqueConstraint("organization_id", "initiation_id", "id",
                            name=op.f("uq_contract_revisions_organization_id_initiation_id_id")),
        sa.UniqueConstraint("organization_id", "initiation_id", "revision_no",
                            name=op.f("uq_contract_revisions_organization_id_initiation_id_revision_no")),
        sa.ForeignKeyConstraint(
            ("organization_id",), ("clientlaunch.organizations.id",),
            name=op.f("fk_contract_revisions_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("organization_id", "initiation_id"),
            ("clientlaunch.initiations.organization_id", "clientlaunch.initiations.id"),
            name=op.f("fk_contract_revisions_organization_id_initiation_id_initiations"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("organization_id", "created_by"), ("clientlaunch.profiles.organization_id", "clientlaunch.profiles.id"),
            name=op.f("fk_contract_revisions_organization_id_created_by_profiles"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.CheckConstraint("revision_no > 0 AND schema_version > 0",
                           name=op.f("ck_contract_revisions_positive_versions")),
        sa.CheckConstraint("jsonb_typeof(facts) = 'object' AND jsonb_typeof(evidence) = 'object'",
                           name=op.f("ck_contract_revisions_payload_objects")),
        sa.CheckConstraint("source IN ('extraction', 'clarification', 'manager_edit')",
                           name=op.f("ck_contract_revisions_source_valid")),
        sa.CheckConstraint("(source = 'extraction') = (created_by IS NULL)",
                           name=op.f("ck_contract_revisions_source_creator_consistent")),
        schema="clientlaunch",
    )

    op.create_table(
        "audit_events",
        sa.Column("id", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("initiation_id", sa.Uuid(), nullable=True),
        sa.Column("actor_kind", sa.Text(), nullable=False),
        sa.Column("actor_profile_id", sa.Uuid(), nullable=True),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("object_type", sa.Text(), nullable=True),
        sa.Column("object_id", sa.Uuid(), nullable=True),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_events")),
        sa.ForeignKeyConstraint(
            ("organization_id",), ("clientlaunch.organizations.id",),
            name=op.f("fk_audit_events_organization_id_organizations"), ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("organization_id", "initiation_id"),
            ("clientlaunch.initiations.organization_id", "clientlaunch.initiations.id"),
            name=op.f("fk_audit_events_organization_id_initiation_id_initiations"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ("organization_id", "actor_profile_id"),
            ("clientlaunch.profiles.organization_id", "clientlaunch.profiles.id"),
            name=op.f("fk_audit_events_organization_id_actor_profile_id_profiles"),
            ondelete="RESTRICT", onupdate="RESTRICT",
        ),
        sa.CheckConstraint("actor_kind IN ('manager', 'system')", name=op.f("ck_audit_events_actor_kind_valid")),
        sa.CheckConstraint("(actor_kind = 'manager') = (actor_profile_id IS NOT NULL)",
                           name=op.f("ck_audit_events_actor_profile_consistent")),
        sa.CheckConstraint("(object_type IS NULL) = (object_id IS NULL)", name=op.f("ck_audit_events_object_fields_paired")),
        sa.CheckConstraint("event_type ~ '[^[:space:]]' AND result ~ '[^[:space:]]'",
                           name=op.f("ck_audit_events_event_result_nonblank")),
        sa.CheckConstraint("object_type IS NULL OR object_type ~ '[^[:space:]]'",
                           name=op.f("ck_audit_events_object_type_nonblank")),
        sa.CheckConstraint("jsonb_typeof(details) = 'object'", name=op.f("ck_audit_events_details_object")),
        schema="clientlaunch",
    )
    op.create_index(op.f("ix_audit_events_organization_id_initiation_id_created_at_id"), "audit_events",
                    ["organization_id", "initiation_id", "created_at", "id"], schema="clientlaunch")
    op.create_index(op.f("ix_audit_events_organization_id_created_at_id"), "audit_events",
                    ["organization_id", "created_at", "id"], schema="clientlaunch")

    op.execute(
        "GRANT SELECT ON TABLE clientlaunch.initiations, clientlaunch.contract_revisions, clientlaunch.audit_events "
        "TO clientlaunch_runtime"
    )


def downgrade() -> None:
    op.drop_table("audit_events", schema="clientlaunch")
    op.drop_table("contract_revisions", schema="clientlaunch")
    op.drop_table("initiations", schema="clientlaunch")
