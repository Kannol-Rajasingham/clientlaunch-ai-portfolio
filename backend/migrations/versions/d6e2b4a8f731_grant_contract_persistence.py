"""Grant only the columns required for initiation and extraction writes."""

from alembic import op

revision: str = "d6e2b4a8f731"
down_revision: str = "c3f1a7e9d204"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_INITIATION_INSERT = "id, organization_id, client_id, sow_version_id, created_by, requested_start, requested_deadline"
_INITIATION_UPDATE = (
    "workflow_status, pending_action, advance_attempts, advance_id, advance_started_at, last_error_code, updated_at"
)
_REVISION_INSERT = "id, organization_id, initiation_id, revision_no, schema_version, source, facts, evidence"
_AUDIT_INSERT = (
    "organization_id, initiation_id, actor_kind, actor_profile_id, event_type, object_type, object_id, result, details"
)


def upgrade() -> None:
    op.execute(f"GRANT INSERT ({_INITIATION_INSERT}), UPDATE ({_INITIATION_UPDATE}) "
               "ON TABLE clientlaunch.initiations TO clientlaunch_runtime")
    op.execute(f"GRANT INSERT ({_REVISION_INSERT}) ON TABLE clientlaunch.contract_revisions TO clientlaunch_runtime")
    op.execute(f"GRANT INSERT ({_AUDIT_INSERT}) ON TABLE clientlaunch.audit_events TO clientlaunch_runtime")


def downgrade() -> None:
    op.execute(f"REVOKE INSERT ({_AUDIT_INSERT}) ON TABLE clientlaunch.audit_events FROM clientlaunch_runtime")
    op.execute(f"REVOKE INSERT ({_REVISION_INSERT}) ON TABLE clientlaunch.contract_revisions FROM clientlaunch_runtime")
    op.execute(f"REVOKE INSERT ({_INITIATION_INSERT}), UPDATE ({_INITIATION_UPDATE}) "
               "ON TABLE clientlaunch.initiations FROM clientlaunch_runtime")
